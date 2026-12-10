from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from bookworm_feed import FeedJobs, run_layered_artwork_renderer, work
from bookworm_layered import InvalidLayeredOverlay, compose_manifest, feed_digest, local_plan
from bookworm_library import STYLE


FEED = {
    "id": "1" * 32,
    "book": "2" * 32,
    "pages": [{"spine": 0, "start": 0, "end": 80, "text": "Private source words stay in the planner."}],
}
AREA = {"name": "Wall above the table", "bounds": "upper half", "keep_opaque": "table and cup"}


def write_layers(path, digest):
    background = Image.new("RGB", (480, 800), (80, 80, 80))
    ImageDraw.Draw(background).rectangle((0, 0, 479, 399), fill=(0, 255, 0))
    background.save(path.parent / "background.png")
    cup = Image.new("RGB", (120, 100), (0, 255, 0))
    ImageDraw.Draw(cup).rectangle((25, 10, 90, 90), fill="white", outline="black", width=4)
    cup.save(path.parent / "cup.png")
    path.write_text(json.dumps({
        "feed_sha256": digest,
        "background": "background.png",
        "clear_areas": [{**AREA, "box": [0, 0, 480, 400], "seed": [20, 20], "key": "green"}],
        "foreground": [{"file": "cup.png", "position": [200, 350], "width": 65, "key": "green"}],
        "protected_points": [[50, 480], [225, 370]],
    }), encoding="utf-8")


class LayeredBookwormTest(unittest.TestCase):
    def test_layered_worker_does_not_adopt_earlier_pending_meals(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs = FeedJobs(Path(folder) / "feeds.sqlite3")
            jobs.submit(FEED)
            jobs.submit(FEED, layered=True)
            fresh = dict(FEED, id="3" * 32, book="4" * 32)
            jobs.submit(fresh, layered=True)
            self.assertEqual(jobs.pending(layered_only=True), [fresh["id"]])
            self.assertFalse(jobs.is_layered_feed(FEED["id"]))

    def test_rejected_composite_is_held_instead_of_cooking_indefinitely(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs = FeedJobs(Path(folder) / "feeds.sqlite3")
            jobs.submit(FEED, layered=True)
            stopped = threading.Event()
            def fail(*_):
                stopped.set()
                raise InvalidLayeredOverlay("Opening is too small")

            work(jobs, fail, stopped, wake=threading.Event())
            self.assertEqual(jobs.artwork_status(FEED["id"])[:3], (204, None, "invalid_overlay"))
            self.assertEqual(jobs.pending(layered_only=True), [])

    def test_local_planner_rejects_an_unsupported_layout_before_rendering(self):
        choice = {"cast": ["Ada"], "action": "Ada lifts a cup.", "props": ["cup"], "place": "",
                  "evidence": "Ada lifts a cup.", "spans": FEED["pages"]}
        unsupported = {"background": "Snowy garden.", "foreground": "figure 1 raises a cup.", "clear_areas": [AREA]}
        revised = dict(unsupported, background="Plain wall.", foreground="An empty room.",
                       clear_areas=[{"name": "Books", "bounds": "top", "keep_opaque": "Books"}])
        replies = iter([{"source_sentence": 1, "action": "raise a cup", "setting": ""},
                        unsupported, {"valid": False, "layout_quote": "Snowy garden",
                                      "reason": "The garden is unsupported."},
                        revised, {"valid": True, "reason": ""}])
        requests = []

        def response(request, **_kwargs):
            self.assertEqual(request.full_url, "http://127.0.0.1:11434/api/chat")
            requests.append(json.loads(request.data)["messages"])
            reply = json.dumps(next(replies))
            return BytesIO(json.dumps({"message": {"content": reply}}).encode())

        with tempfile.TemporaryDirectory() as folder, \
             patch("bookworm_planner.plan", return_value={"shortlist": [choice]}), \
             patch("bookworm_layered.build_opener", return_value=Mock(open=response)):
            jobs = FeedJobs(Path(folder) / "feeds.sqlite3")
            jobs.submit(FEED, layered=True)
            with closing(jobs.connect()) as db, db:
                db.execute("INSERT INTO bookworm_reference_attempts VALUES (?,?,?,?,?,?,?,'ready',?,?)",
                           (FEED["book"], "ada lovelace", STYLE, "evidence", 1, 0, 80, "{}", b"approved"))
            layout, sheets = local_plan(jobs, FEED)
            with closing(jobs.connect()) as db:
                reviews = [json.loads(row[0]) for row in db.execute(
                    "SELECT detail FROM review_history WHERE job=? AND action='layered_layout_review' ORDER BY rowid",
                    (FEED["id"],))]
        self.assertEqual(layout["background"], "Plain wall.")
        self.assertEqual(layout["foreground"], "Show figure 1 performing this action: raise a cup.")
        self.assertEqual(layout["clear_areas"][0]["bounds"], "The full width of the upper third")
        self.assertEqual(sheets, [b"approved"])
        self.assertEqual([review["attempt"] for review in reviews], [1, 2])
        self.assertEqual(reviews[0]["review"]["reason"], "The garden is unsupported.")
        self.assertEqual(reviews[0]["source_sentence"], 1)
        self.assertTrue(reviews[1]["review"]["valid"])
        self.assertNotIn(choice["evidence"], requests[1][-1]["content"])
        revision = json.loads(requests[3][-1]["content"])
        self.assertEqual(revision["disputed_phrase"], "Snowy garden")
        self.assertEqual(revision["review_reason"], "The garden is unsupported.")
        self.assertNotIn("previous_layout", revision)

    def test_cached_first_name_requires_same_edition_and_unique_identity(self):
        from bookworm_references import CharacterReferences

        with tempfile.TemporaryDirectory() as folder:
            jobs = FeedJobs(Path(folder) / "feeds.sqlite3")
            references = CharacterReferences(jobs, "model", "model", None)
            book = FEED["book"]
            records = [(book, "ada lovelace"), ("other-edition", "ada byron")]
            with closing(jobs.connect()) as db, db:
                db.executemany("INSERT INTO bookworm_reference_attempts VALUES (?,?,?,?,?,?,?,'ready',?,?)",
                               [(edition, name, STYLE, "evidence", 1, 0, 80, "{}", b"approved")
                                for edition, name in records])

            self.assertIsNone(references.cached(book, "Ada", (0, 80)))
            self.assertIsNone(references.cached(book, "Ada", (0, 79), allow_first_name=True))
            self.assertIsNone(references.cached("missing-edition", "Ada", (0, 80), allow_first_name=True))
            self.assertEqual(references.cached(book, "Ada", (0, 80), allow_first_name=True), (b"approved", "{}"))
            with closing(jobs.connect()) as db, db:
                db.execute("INSERT INTO bookworm_reference_attempts VALUES (?,?,?,?,?,?,?,'held',?,NULL)",
                           (book, "ada byron", STYLE, "later", 1, 1, 20, "{}"))
            self.assertIsNone(references.cached(book, "Ada", (0, 80), allow_first_name=True))
            self.assertEqual(references.cached(book, "Ada Lovelace", (0, 80), allow_first_name=True),
                             (b"approved", "{}"))

    def test_clears_only_the_planned_background_and_preserves_pale_foreground(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "layers.json"
            write_layers(manifest, feed_digest(FEED))
            with Image.open(BytesIO(compose_manifest(manifest, FEED))) as overlay:
                self.assertEqual((overlay.mode, overlay.size), ("LA", (480, 800)))
                self.assertEqual(overlay.getpixel((45, 150))[1], 0)
                self.assertEqual(overlay.getpixel((225, 370)), (255, 255))
                self.assertEqual(overlay.getpixel((50, 480)), (80, 255))
            with self.assertRaisesRegex(ValueError, "do not match"):
                compose_manifest(manifest, dict(FEED, book="3" * 32))
            with self.assertRaisesRegex(ValueError, "changed the planned"):
                compose_manifest(manifest, FEED, clear_names=["Different area"])

    def test_verified_layer_output_is_reused_without_another_provider_request(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs = FeedJobs(Path(folder) / "feeds.sqlite3")
            jobs.submit(FEED)
            layout = {"background": "Plain wall.", "foreground": "A cup.", "clear_areas": [AREA]}

            def provider(argv, **_kwargs):
                request = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
                self.assertEqual(request["layer_plan"], layout)
                self.assertNotIn(FEED["pages"][0]["text"], json.dumps(request))
                write_layers(Path(argv[3]), request["feed_sha256"])

            with patch("bookworm_layered.local_plan", return_value=(layout, [])) as planner, \
                 patch("bookworm_feed.subprocess.run", side_effect=provider) as run:
                first = run_layered_artwork_renderer(jobs, "provider", FEED, "local-test")
                second = run_layered_artwork_renderer(jobs, "provider", FEED, "local-test")
            self.assertEqual(first, second)
            planner.assert_called_once()
            run.assert_called_once()
