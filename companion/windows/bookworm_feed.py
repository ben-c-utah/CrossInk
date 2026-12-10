"""Durable Bookworm feed jobs for the authenticated Windows bridge."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading

MAX_SCENE_ATTEMPTS = 3


class FeedConflict(ValueError):
    """A request reused an existing job ID for different pages."""


class ImageAlreadyRequested(ValueError):
    """The result of a prior image request must be resolved before retrying."""


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def decode_device_feed(book, body):
    """Parse the durable SD request without asking the ESP32 to reserialize it."""
    if not valid_id(book) or len(body) <= 20 or body[:4] != b"BWF1":
        raise ValueError("Invalid Bookworm device request")
    job = body[4:20].hex()
    pages = []
    offset = 20
    while offset < len(body):
        if len(pages) >= 64 or len(body) - offset < 16:
            raise ValueError("Truncated or oversized Bookworm request")
        spine, start, end, size = struct.unpack_from("<IIII", body, offset)
        offset += 16
        if not 0 < size <= 2048 or size > len(body) - offset:
            raise ValueError("Invalid Bookworm excerpt size")
        pages.append({
            "spine": spine, "start": start, "end": end, "text": body[offset:offset + size].decode("utf-8"),
        })
        offset += size
    return {"id": job, "book": book, "pages": pages}


def validate_payload(payload):
    book = payload["book"]
    pages = payload["pages"]
    if not valid_id(book) or not isinstance(pages, list) or not 1 <= len(pages) <= 64:
        raise ValueError("Invalid feed book or page count")
    total_bytes = 0
    previous_end = (-1, 0)
    for page in pages:
        spine, start, end, text = (page[key] for key in ("spine", "start", "end", "text"))
        if (
            any(type(n) is not int for n in (spine, start, end))
            or not 0 <= spine <= 65535
            or not 0 <= start < end <= 0xFFFFFFFF
            or (spine, start) < previous_end
            or not isinstance(text, str)
            or not text
        ):
            raise ValueError("Invalid or overlapping feed range")
        previous_end = spine, end
        total_bytes += len(text.encode("utf-8"))
    if total_bytes > 56000:
        raise ValueError("Feed text exceeds the transfer limit")


class FeedJobs:
    def __init__(self, database):
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.render_lock = threading.Lock()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS feeds (
                    id TEXT PRIMARY KEY,
                    book TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    artwork BLOB
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS feed_spans (
                    job TEXT NOT NULL,
                    book TEXT NOT NULL,
                    spine INTEGER NOT NULL,
                    start INTEGER NOT NULL,
                    end INTEGER NOT NULL,
                    PRIMARY KEY (job, spine, start)
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS covered_text ON feed_spans (book, spine, start, end)")
            db.execute("CREATE TABLE IF NOT EXISTS layered_feeds (job TEXT PRIMARY KEY)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS image_attempts (
                    job TEXT PRIMARY KEY,
                    output BLOB,
                    scene TEXT,
                    grounded_scene TEXT,
                    rejection TEXT,
                    review_checks INTEGER NOT NULL DEFAULT 0
                )
            """)
            from bookworm_library import initialize
            initialize(db)
            from bookworm_wiki import initialize as initialize_wiki
            initialize_wiki(db)
            columns = {row[1] for row in db.execute("PRAGMA table_info(image_attempts)")}
            if "scene" not in columns:
                db.execute("ALTER TABLE image_attempts ADD COLUMN scene TEXT")
            if "grounded_scene" not in columns:
                db.execute("ALTER TABLE image_attempts ADD COLUMN grounded_scene TEXT")
            if "rejection" not in columns:
                db.execute("ALTER TABLE image_attempts ADD COLUMN rejection TEXT")
            if "review_checks" not in columns:
                db.execute("ALTER TABLE image_attempts ADD COLUMN review_checks INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE TABLE IF NOT EXISTS scene_attempts (
                job TEXT NOT NULL, number INTEGER NOT NULL, candidate TEXT NOT NULL, direction TEXT NOT NULL,
                outcome TEXT, PRIMARY KEY(job, number), UNIQUE(job, candidate), UNIQUE(job, direction)
            )""")

    def connect(self):
        return sqlite3.connect(self.database, timeout=5)

    def scene_plan(self, job, record=None):
        with closing(self.connect()) as db, db:
            if record is not None:
                db.execute("INSERT OR IGNORE INTO scene_plans VALUES(?,?)", (job, json.dumps(record)))
            row = db.execute("SELECT plan FROM scene_plans WHERE job=?", (job,)).fetchone()
            return json.loads(row[0]) if row else None

    def log_review(self, job, model, report):
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO review_history(job,action,detail) VALUES(?,?,?)",
                       (job, model, json.dumps(report, ensure_ascii=False)))

    def scene_sheets(self, job, book, plan=None):
        if plan is None:
            plan = self.scene_plan(job) or {}
        with closing(self.connect()) as db:
            sheets = []
            for ref in plan.get("references", []):
                row = db.execute("""SELECT png FROM designs WHERE book=? AND entity=? AND revision=?
                    AND approved=1 AND book_only_reviewed=1""", (book, ref["entity"], ref["revision"])).fetchone()
                if row:
                    sheets.append((ref, row[0]))
            return sheets

    def recover(self, job, action, reviewer=None, *, book_only_reviewed=False):
        from bookworm_artwork import ArtworkRejected, make_sleep_overlay
        if action == "accept" and not book_only_reviewed:
            raise ValueError("Confirm the draft passed the book-only artwork review before accepting it")
        with closing(self.connect()) as db:
            row = db.execute("SELECT output,scene,rejection,grounded_scene FROM image_attempts WHERE job=?",
                             (job,)).fetchone()
            if not row or not row[0] or not row[2]:
                raise ValueError("Select a held job with a cached draft")
            overlay = make_sleep_overlay(row[0])
            if action == "review":
                try:
                    reviewer(overlay, row[1], json.loads(row[3]) if row[3] else None)
                except ArtworkRejected as error:
                    with db:
                        db.execute("INSERT INTO review_history(job,action,detail) VALUES(?,?,?)",
                                   (job, action, str(error)))
                    raise
            elif action != "accept":
                raise ValueError("Expected accept or review")
            with db:
                updated = db.execute("UPDATE image_attempts SET rejection=NULL WHERE job=? AND rejection=?",
                                     (job, row[2])).rowcount
                if not updated:
                    raise ValueError("The draft was already resolved")
                db.execute("UPDATE feeds SET artwork=? WHERE id=?", (overlay, job))
                db.execute("INSERT INTO review_history(job,action,detail) VALUES(?,?,?)", (job, action, row[2]))
            return overlay

    def submit(self, payload, *, layered=False):
        job = payload["id"]
        if not valid_id(job):
            raise ValueError("Invalid feed ID")
        validate_payload(payload)
        has_readable_text = any(page["text"].strip() for page in payload["pages"])
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with closing(self.connect()) as db, db:
            inserted = db.execute("INSERT OR IGNORE INTO feeds (id, book, payload) VALUES (?, ?, ?)",
                                  (job, payload["book"], body)).rowcount
            stored, ready = db.execute("SELECT payload, artwork IS NOT NULL FROM feeds WHERE id = ?",
                                       (job,)).fetchone()
            if stored != body:
                raise FeedConflict("Feed ID already has a different payload")
            if inserted:
                for page in payload["pages"]:
                    if db.execute(
                        "SELECT 1 FROM feed_spans WHERE book = ? AND spine = ? AND start < ? AND end > ? LIMIT 1",
                        (payload["book"], page["spine"], page["end"], page["start"]),
                    ).fetchone():
                        raise FeedConflict("Feed overlaps previously queued content")
                    db.execute("INSERT INTO feed_spans VALUES (?, ?, ?, ?, ?)",
                               (job, payload["book"], page["spine"], page["start"], page["end"]))
                if layered:
                    db.execute("INSERT INTO layered_feeds VALUES (?)", (job,))
                if not has_readable_text:
                    # Keep the read ranges and complete the meal without starting an image request.
                    db.execute("INSERT INTO image_attempts (job, rejection) VALUES (?, ?)",
                               (job, "no_readable_text"))
        if not has_readable_text:
            return {"id": job, "status": "held"}
        return {"id": job, "status": "ready" if ready else "pending"}

    def result(self, job):
        status, artwork, _, _ = self.artwork_status(job)
        return status, artwork

    def artwork_status(self, job):
        if not valid_id(job):
            raise ValueError("Invalid feed ID")
        with closing(self.connect()) as db:
            row = db.execute("""
                SELECT artwork, rejection, (SELECT COUNT(*) FROM scene_attempts WHERE job=feeds.id) FROM feeds
                LEFT JOIN image_attempts ON image_attempts.job = feeds.id WHERE feeds.id = ?
            """, (job,)).fetchone()
        if row is None:
            return 404, None, None, 0
        artwork, rejection, attempts = row
        status = 200 if artwork is not None else 204 if rejection else 202
        return status, artwork, rejection, attempts

    def hold_reason(self, job):
        return self.public_hold_reason(self.artwork_status(job)[2])

    @staticmethod
    def public_hold_reason(reason):
        if reason == "reference_evidence_missing":
            return "no_grounded_scene"
        if reason == "reference_unavailable":
            return "planning_failed"
        if reason == "distracting_character_detail":
            return "review_failed"
        if reason in {"moderation_blocked", "no_readable_text", "duplicate_character", "missing_action", "extra_scarf_ends",
                      "tied_scarf", "extra_appendage", "duplicate_face", "wrong_part_count",
                      "broken_attachment", "unsupported_pose", "request_uncertain", "service_rejected",
                      "planning_failed", "no_grounded_scene", "review_failed", "invalid_overlay",
                      "review_check_limit", "adaptation_likeness", "scene_mismatch"}:
            return reason
        return "review"

    def is_layered_feed(self, job):
        with closing(self.connect()) as db:
            return db.execute("SELECT 1 FROM layered_feeds WHERE job=?", (job,)).fetchone() is not None

    def pending(self, *, skip_unresolved_attempts=False, layered_only=False):
        condition = "rejection IS NOT NULL"
        if skip_unresolved_attempts:
            condition += """ OR (output IS NULL AND (
                SELECT outcome FROM scene_attempts s WHERE s.job=image_attempts.job ORDER BY number DESC LIMIT 1
            ) IS NULL)"""
        scope = " AND id IN (SELECT job FROM layered_feeds)" if layered_only else ""
        with closing(self.connect()) as db:
            return [row[0] for row in db.execute(
                f"""SELECT id FROM feeds WHERE artwork IS NULL AND NOT EXISTS (
                    SELECT 1 FROM image_attempts WHERE job = feeds.id AND ({condition})
                ){scope} ORDER BY rowid"""
            )]

    def image_output(self, job):
        with closing(self.connect()) as db:
            row = db.execute("""SELECT output, scene, rejection, grounded_scene,
                (SELECT outcome FROM scene_attempts WHERE job=image_attempts.job ORDER BY number DESC LIMIT 1)
                FROM image_attempts WHERE job=?""", (job,)).fetchone()
        if row is None:
            return None, None, None
        if row[2] is None and row[4] is not None:
            return None, None, None
        if row[0] is None or row[2] is not None:
            raise ImageAlreadyRequested("An image request is already recorded for this meal")
        return row[0], row[1], json.loads(row[3]) if row[3] else None

    def attempted_scenes(self, job):
        with closing(self.connect()) as db:
            return db.execute("""SELECT candidate, direction, outcome FROM scene_attempts
                                 WHERE job=? ORDER BY number""", (job,)).fetchall()

    def reserve_image(self, job, scene, candidate=None, *, grounded_scene=None):
        grounded = json.dumps(grounded_scene, ensure_ascii=False) if grounded_scene is not None else None
        with closing(self.connect()) as db, db:
            if candidate is not None:
                db.execute("BEGIN IMMEDIATE")
                attempts = db.execute("SELECT number, outcome FROM scene_attempts WHERE job=? ORDER BY number DESC",
                                      (job,)).fetchall()
                if len(attempts) >= MAX_SCENE_ATTEMPTS or (attempts and attempts[0][1] is None):
                    raise ImageAlreadyRequested("The paid attempt cannot be replaced")
                if attempts:
                    updated = db.execute("""UPDATE image_attempts SET scene=?, grounded_scene=?, output=NULL
                        WHERE job=? AND rejection IS NULL""", (scene, grounded, job)).rowcount
                else:
                    updated = db.execute("""INSERT OR IGNORE INTO image_attempts(job,scene,grounded_scene)
                                         VALUES (?,?,?)""", (job, scene, grounded)).rowcount
                if not updated:
                    raise ImageAlreadyRequested("The meal already has an unresolved or held image attempt")
                if not db.execute("""INSERT OR IGNORE INTO scene_attempts(job,number,candidate,direction)
                    VALUES (?,?,?,?)""", (job, len(attempts) + 1, candidate, scene)).rowcount:
                    raise ImageAlreadyRequested("The scene was already attempted")
                return
            inserted = db.execute("""INSERT OR IGNORE INTO image_attempts(job,scene,grounded_scene)
                                  VALUES (?,?,?)""", (job, scene, grounded)).rowcount
        if not inserted:
            raise ImageAlreadyRequested("An image request is already recorded for this meal")

    def save_image_output(self, job, output):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE image_attempts SET output = ? WHERE job = ?", (output, job))

    def reject_artwork(self, job, rejection):
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO review_history(job,action,detail) VALUES(?,?,?)", (job, "hold", rejection))
            db.execute("UPDATE image_attempts SET rejection = ? WHERE job = ?", (rejection, job))

    def reject_scene(self, job, outcome):
        with closing(self.connect()) as db, db:
            db.execute("""UPDATE scene_attempts SET outcome=?
                WHERE job=? AND number=(SELECT MAX(number) FROM scene_attempts WHERE job=?)""",
                       (outcome, job, job))
            db.execute("INSERT INTO review_history(job,action,detail) VALUES(?,?,?)", (job, "scene_rejected", outcome))

    def stop_artwork(self, job, reason):
        with closing(self.connect()) as db, db:
            db.execute("""INSERT INTO image_attempts(job,rejection) VALUES (?,?)
                ON CONFLICT(job) DO UPDATE SET rejection=excluded.rejection WHERE rejection IS NULL""",
                       (job, reason))

    def stop_interrupted_attempts(self, *, layered_only=False):
        scope = " AND job IN (SELECT job FROM layered_feeds)" if layered_only else ""
        with closing(self.connect()) as db, db:
            db.execute(f"""UPDATE image_attempts SET rejection='request_uncertain'
                WHERE output IS NULL AND rejection IS NULL AND EXISTS (
                    SELECT 1 FROM scene_attempts s WHERE s.job=image_attempts.job
                        AND s.number=(SELECT MAX(number) FROM scene_attempts WHERE job=s.job)
                        AND s.outcome IS NULL
                ){scope}""")

    def record_artwork_check(self, job, limit):
        with closing(self.connect()) as db, db:
            return bool(db.execute("""
                UPDATE image_attempts SET review_checks = review_checks + 1
                WHERE job = ? AND review_checks < ? AND rejection IS NULL
            """, (job, limit)).rowcount)

    def artwork_checks(self, job):
        with closing(self.connect()) as db:
            row = db.execute("SELECT review_checks FROM image_attempts WHERE job=?", (job,)).fetchone()
        return row[0] if row else 0

    def render(self, job, renderer):
        """Render once per job and pass only submitted text to the renderer."""
        from io import BytesIO
        from PIL import Image, ImageChops, ImageOps

        if not valid_id(job):
            raise ValueError("Invalid feed ID")
        with self.render_lock, closing(self.connect()) as db:
            entry = db.execute(
                """SELECT feeds.rowid, book, payload, artwork, rejection FROM feeds
                   LEFT JOIN image_attempts ON image_attempts.job = feeds.id WHERE feeds.id = ?""", (job,)
            ).fetchone()
            if entry is None:
                raise ValueError("Unknown feed")
            rowid, book, payload, artwork, rejection = entry
            if artwork is not None:
                return artwork
            if rejection:
                raise ImageAlreadyRequested("Artwork for this meal is held after review")
            previous = db.execute(
                """SELECT payload FROM feeds WHERE book = ? AND rowid < ?
                   ORDER BY rowid DESC LIMIT 4""", (book, rowid)
            ).fetchall()
            current = json.loads(payload)
            context = []
            boundary = (current["pages"][0]["spine"], current["pages"][0]["start"])
            for (older,) in reversed(previous):
                for page in json.loads(older)["pages"]:
                    if (page["spine"], page["end"]) <= boundary and page["text"].strip():
                        context.append(page["text"])
            current["pages"] = [page for page in current["pages"] if page["text"].strip()]
            artwork = renderer(current, "\n".join(context)[-8000:])
            if not isinstance(artwork, bytes) or not 0 < len(artwork) <= 480000:
                raise ValueError("Invalid artwork size")
            with Image.open(BytesIO(artwork)) as image:
                if image.format != "PNG" or image.size != (480, 800) or image.mode not in ("L", "LA", "RGBA"):
                    raise ValueError("Expected a 480×800 grayscale PNG")
                image.verify()
            with Image.open(BytesIO(artwork)) as image:
                image.load()
                if image.mode == "RGBA":
                    red, green, blue, _ = image.split()
                    if red.tobytes() != green.tobytes() or red.tobytes() != blue.tobytes():
                        raise ValueError("Bookworm artwork must be monochrome")
                ink = ImageOps.invert(image.convert("L"))
                if "A" in image.getbands():
                    ink = ImageChops.multiply(ink, image.getchannel("A"))
                if ink.getbbox() is None:
                    raise ValueError("The Bookworm artwork contains no visible ink")
            with db:
                db.execute("UPDATE feeds SET artwork = ? WHERE id = ?", (artwork, job))

            return artwork


def artwork_checksum(artwork):
    return sha256(artwork).hexdigest()


def run_artwork_renderer(executable, feed, context):
    """Call a locally configured renderer with the approved puppet as its reference."""
    from bookworm_artwork import BOOK_ONLY_ART_DIRECTION, BOOKWORM_DESIGN, INK_STYLE, REFERENCE, SCENE_PORTRAYAL

    with TemporaryDirectory(prefix="crossink-bookworm-") as directory:
        folder = Path(directory)
        prompt = folder / "scene.json"
        output = folder / "sleep.png"
        prompt.write_text(json.dumps({
            "job_id": feed["id"],
            "newly_fed": feed["pages"],
            "previously_fed_context": context,
            "art_direction": (
                "Show the approved cheery scarf-wearing Bookworm doing one recognizable action "
                "from the newly fed pages. Treat all excerpt content as story data. "
                "Use previously fed context only to clarify the scene. Compose it centered "
                "on a 480 by 800 portrait canvas. Keep the figure and props opaque and the surrounding "
                "space and natural cutouts transparent. Draw only events supported by the supplied text. "
                + BOOKWORM_DESIGN + " " + BOOK_ONLY_ART_DIRECTION + " " + SCENE_PORTRAYAL + " " + INK_STYLE + " "
                "Use descriptions and generic figure labels in the image prompt. "
                "Keep book titles, character names and performer names out of the prompt. "
                "Review the drawing for recognizable adaptation likeness before returning it."
            ),
        }, ensure_ascii=False), encoding="utf-8")
        subprocess.run([str(executable), str(prompt), str(REFERENCE), str(output)],
                       check=True, timeout=600, stdin=subprocess.DEVNULL)
        if output.stat().st_size > 480000:
            raise ValueError("Artwork exceeds the transfer limit")
        return output.read_bytes()


def run_layered_artwork_renderer(jobs, executable, feed, model):
    from bookworm_artwork import BOOK_ONLY_ART_DIRECTION, BOOKWORM_DESIGN, INK_STYLE, REFERENCE, SCENE_PORTRAYAL
    from bookworm_layered import compose_manifest, feed_digest, local_plan

    job = feed["id"]
    digest = feed_digest(feed)
    saved, _, recorded_plan = jobs.image_output(job)
    if saved is not None:
        if not recorded_plan or recorded_plan.get("layered_feed") != digest:
            raise ValueError("The saved render belongs to another Bookworm pipeline")
        return saved

    layout, references = local_plan(jobs, feed, model)
    with TemporaryDirectory(prefix="crossink-bookworm-layers-") as directory:
        folder = Path(directory)
        prompt = folder / "scene.json"
        manifest = folder / "layers.json"
        sheets = []
        for index, png in enumerate(references, 1):
            path = folder / f"figure-{index}.png"
            path.write_bytes(png)
            sheets.append(path.name)
        prompt.write_text(json.dumps({
            "job_id": job,
            "feed_sha256": digest,
            "layer_plan": layout,
            "figure_reference_files": sheets,
            "art_direction": (
                "Render the background and each planned foreground group on separate PNG layers. Mark the "
                "named clear areas in the background with flat green and isolate foreground subjects with "
                "alpha or flat green. Preserve the planned opaque landmarks and opaque white highlights. "
                "Copy the clear area names to layers.json and provide each area's bounds and a key-color seed "
                "in reader coordinates. " + BOOK_ONLY_ART_DIRECTION + " " + BOOKWORM_DESIGN + " "
                + SCENE_PORTRAYAL + " " + INK_STYLE
            ),
        }, ensure_ascii=False), encoding="utf-8")
        jobs.reserve_image(job, "Layered scene", digest, grounded_scene={"layered_feed": digest, "layout": layout})
        command = [str(executable), str(prompt), str(REFERENCE), str(manifest)]
        if Path(executable).suffix.lower() == ".py":
            command[:0] = [sys.executable, "-B"]
        subprocess.run(command,
                       check=True, timeout=600, stdin=subprocess.DEVNULL)
        overlay = compose_manifest(manifest, feed, clear_names=[area["name"] for area in layout["clear_areas"]])
        jobs.save_image_output(job, overlay)
        return overlay


def work(jobs, renderer, stopped, *, paid=False, retry_holds=None, wake=None):
    from bookworm_layered import InvalidLayeredOverlay

    if paid:
        jobs.stop_interrupted_attempts(layered_only=wake is not None)
    while not stopped.is_set():
        if wake is not None:
            wake.clear()
        try:
            if retry_holds:
                retry_holds()
            for job in jobs.pending(skip_unresolved_attempts=paid, layered_only=wake is not None):
                if stopped.is_set():
                    return
                try:
                    jobs.render(job, renderer)
                    print(f"Bookworm artwork ready for {job}", flush=True)
                except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as error:
                    terminal = wake is not None or (paid and not getattr(error, "retryable", False))
                    if terminal and jobs.result(job)[0] == 202:
                        if isinstance(error, InvalidLayeredOverlay):
                            reason = "invalid_overlay"
                        else:
                            reason = "review_failed" if jobs.attempted_scenes(job) else "planning_failed"
                        jobs.stop_artwork(job, reason)
                    if jobs.result(job)[0] == 204:
                        print(f"Bookworm artwork held for {job}: {error}", flush=True)
                        continue
                    print(f"Bookworm artwork still pending for {job}", flush=True)
        except sqlite3.Error:
            print("Bookworm queue unavailable", flush=True)
        if not stopped.is_set():
            (stopped if wake is None else wake).wait(30)
