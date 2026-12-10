import base64
from contextlib import closing
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

from bookworm_artwork import BOOK_ONLY_ART_DIRECTION, plan_scene
from bookworm_feed import FeedJobs
from bookworm_library import STYLE, eligible, import_book, select_designs
from bookworm_owner import main as owner_main, setup, sheet
from bookworm_planner import SCORES
from bookworm_wiki import import_wiki, relationship_cues, wiki_candidates

TEXT = ("Mira wore an amber pin.", "The visitor unmasked herself as Ada.", "Mira opened the shutters.")


def epub(path):
    with ZipFile(path, "w") as z:
        z.writestr("META-INF/container.xml", '<container><rootfile full-path="O/book.opf"/></container>')
        manifest = "".join(f'<item id="c{i}" href="{i}.xhtml"/>' for i in range(3))
        refs = "".join(f'<itemref idref="c{i}"/>' for i in range(3))
        z.writestr("O/book.opf", f"<package><manifest>{manifest}</manifest><spine>{refs}</spine></package>")
        for i, text in enumerate(TEXT):
            z.writestr(f"O/{i}.xhtml", f"<html><head><title>Skip</title></head><body>{text}</body></html>")
    return sha256(path.read_bytes()).hexdigest()[:32]


def facts(text):
    return [{"entity":"Mira","kind":"alias" if text==TEXT[1] else "appearance","quote":text}]


class LibraryTest(unittest.TestCase):
    def test_relationship_staging_requires_visible_cast_and_read_stage(self):
        with TemporaryDirectory() as tmp:
            vault = Path(tmp)
            source = vault / "local.epub"
            book = epub(source)
            meeting = "Mira and Ada moved to opposite sides of the bridge."
            reveal = "Ada returned to the bridge and asked Mira to stay."
            action = "Mira passed Ada the lantern at the gate."
            (vault / "Chapter.md").write_text(f"{meeting} ^meeting\n\n{reveal} ^reveal\n", encoding="utf-8")
            (vault / "Relationships.md").write_text(
                "# Relationships\n\n## Mira and Ada\n\n"
                "### First meeting\n\n[[Chapter#^meeting]]\n\n**For illustration.** Keep their stances guarded.\n\n"
                "### Brief truce\n\n[[Chapter#^reveal]]\n\n**For this scene.** Use relaxed eye contact.\n",
                encoding="utf-8")
            manifest = vault / "cards.json"
            manifest.write_text(json.dumps({"epub": source.name, "epub_sha256": sha256(source.read_bytes()).hexdigest(),
                "scenes": [], "relationships": {"note": "Relationships.md", "groups": [
                    {"heading": "Mira and Ada", "cast": [["Mira"], ["Ada Stone", "Ada"]]},
                ]}}), encoding="utf-8")
            jobs = FeedJobs(vault / "isolated.sqlite")
            self.assertEqual(import_wiki(jobs, vault, manifest)["relationships"], 1)
            earlier = dict(book=book, id="a" * 32, pages=[dict(spine=0, start=0, end=80, text=meeting)])
            pages = [dict(spine=1, start=0, end=80, text=action), dict(spine=2, start=0, end=80, text=reveal)]
            meal = dict(book=book, id="b" * 32, pages=pages)
            jobs.submit(earlier)
            jobs.submit(meal)
            candidate = dict(start=1, focus=1, end=1, cast=["Mira", "Ada"], action="passed",
                             props=["lantern"], place="gate")
            with patch("bookworm_artwork.ask_model",
                       side_effect=lambda request: {"events": [candidate] if action in request["prompt"] else []}):
                brief = plan_scene(meal, "", "synthetic-model", jobs)
            record = jobs.scene_plan(meal["id"])
            self.assertEqual(record["relationship_cues"][0]["stage"], "First meeting")
            self.assertEqual(record["relationship_cues"][0]["evidence"], {
                "Chapter#^meeting": [dict(spine=0, start=0, end=80)]})
            self.assertIn("Relationship stages for the visible cast: First meeting. Keep their stances guarded.", brief)
            self.assertNotIn("Brief truce", brief)
            self.assertNotIn("Use relaxed eye contact", brief)
            self.assertNotIn(meeting, brief)
            choice = record["choice"]
            self.assertEqual(relationship_cues(jobs, meal, dict(choice, cast=["Mira", "Someone else"])), [])
            self.assertEqual(relationship_cues(jobs, dict(meal, book="9" * 32), choice), [])
            self.assertEqual(relationship_cues(jobs, dict(meal, id="c" * 32), choice), [])
            later = relationship_cues(jobs, meal, dict(choice, spans=pages[1:]))
            self.assertEqual([cue["stage"] for cue in later], ["Brief truce"])
            after = dict(book=book, id="d" * 32, pages=[dict(spine=3, start=0, end=80, text=action)])
            jobs.submit(after)
            self.assertEqual([cue["stage"] for cue in relationship_cues(jobs, after, dict(choice, spans=after["pages"]))],
                             ["First meeting"])

    def test_owner_sheet_request_uses_book_descriptions_without_subject_name(self):
        with TemporaryDirectory() as tmp:
            jobs = FeedJobs(Path(tmp) / "isolated.sqlite")
            args = SimpleNamespace(book="b" * 32, entity="Mira Stone", wiki_scene=None,
                                   spine=0, end=100, png=None, choices="Mira wears a plain coat.", location=False)
            descriptions = [dict(spine=0, end=30, kind="appearance", quote="Mira Stone wore an amber pin.")]
            png = BytesIO()
            Image.new("L", (20, 40)).save(png, "PNG")
            response = {"data": [{"b64_json": base64.b64encode(png.getvalue()).decode("ascii")}]}
            with closing(jobs.connect()) as db, patch.dict(os.environ, {"OPENAI_API_KEY": "local-test-placeholder"}), \
                 patch("bookworm_owner.facts_for", return_value=descriptions), \
                 patch("bookworm_owner.post_json", return_value=response) as send:
                with db:
                    setup(db)
                    db.execute("INSERT INTO preferences VALUES('reference_allowance','1')")
                self.assertFalse(sheet(db, args)["approved"])
            send.assert_called_once()
            request = send.call_args.args[1]
            self.assertIn(BOOK_ONLY_ART_DIRECTION, request["prompt"])
            self.assertIn("figure 1 wore an amber pin", request["prompt"])
            self.assertIn("figure 1 wears a plain coat", request["prompt"])
            self.assertIn("Keep supporting features proportionate.", request["prompt"])
            self.assertNotIn("Mira", request["prompt"])
            self.assertEqual(len(request["images"]), 1)

    def test_wiki_scene_and_approved_sheet_require_read_citations(self):
        with TemporaryDirectory() as tmp:
            vault = Path(tmp)
            source = vault / "local.epub"
            epub(source)
            digest = sha256(source.read_bytes()).hexdigest()
            opening = "The keeper stood beside a wind-up lantern on the road."
            landing = "Mira caught the light and lifted it toward the gate."
            (vault / "Chapter.md").write_text(f"{opening} ^first\n\n{landing} ^second\n", encoding="utf-8")
            (vault / "Scenes.md").write_text("[[Chapter#^first]] and [[Chapter#^second]]", encoding="utf-8")
            manifest = vault / "cards.json"
            manifest.write_text(json.dumps({"epub": source.name, "epub_sha256": digest, "scenes": [{
                "id": "raise-the-lantern", "note": "Scenes.md", "required": ["Chapter#^first", "Chapter#^second"],
                "cast": ["Mira"], "action": "Mira lifts the lantern", "props": ["lantern"],
                "place": "gate", "role": "Bookworm leans out to see the light.",
                "scores": dict.fromkeys(SCORES, 4),
            }]}), encoding="utf-8")
            jobs = FeedJobs(vault / "isolated.sqlite")
            edition = "b" * 32
            pages = [dict(spine=4, start=0, end=80, text=opening),
                     dict(spine=4, start=80, end=160, text=landing)]
            meal = dict(book=edition, id="a" * 32, pages=pages)

            import_wiki(jobs, vault, manifest)
            self.assertEqual(wiki_candidates(jobs, meal), [])
            import_wiki(jobs, vault, manifest, reader_edition=edition)
            self.assertEqual(wiki_candidates(jobs, dict(meal, pages=pages[:1])), [])
            self.assertEqual(wiki_candidates(jobs, dict(meal, pages=[pages[0], dict(pages[1], start=81)])), [])
            split = [dict(pages[0], end=35, text="The keeper stood beside a"),
                     dict(pages[0], start=35, text="wind-up lantern on the road."), pages[1]]
            self.assertEqual(len(wiki_candidates(jobs, dict(meal, pages=split))[0]["evidence"]["Chapter#^first"]), 2)

            jobs.submit(meal)
            draft = vault / "fixture.png"
            Image.new("L", (20, 40)).save(draft)
            args = SimpleNamespace(book=edition, entity="Mira", wiki_scene="raise-the-lantern",
                                   spine=None, end=None, png=draft, choices="Fixture coat")
            with closing(jobs.connect()) as db:
                with db:
                    setup(db)
                self.assertEqual(sheet(db, args), {"revision": 1, "approved": False})
                self.assertEqual(select_designs(jobs, edition, ["Mira"], [], feed=meal, spans=pages), [])
                with db:
                    db.execute("UPDATE designs SET approved=1 WHERE book=?", (edition,))
                self.assertEqual(select_designs(jobs, edition, ["Mira"], [], feed=meal, spans=pages), [])
            approve = ["bookworm_owner.py", "--db", str(jobs.database), "approve", edition, "Mira", "1"]
            with patch.object(sys, "argv", approve), patch("sys.stderr", new_callable=StringIO) as error:
                with self.assertRaises(SystemExit):
                    owner_main()
                self.assertIn("--book-only-reviewed", error.getvalue())
            with patch.object(sys, "argv", approve + ["--book-only-reviewed"]), patch("sys.stdout", new_callable=StringIO):
                owner_main()
            self.assertEqual(select_designs(jobs, edition, ["Mira"], [], feed=meal, spans=pages[:1]), [])
            model_event = dict(start=1, focus=1, end=1, cast=["keeper"], action="stood", props=["lantern"], place="road")

            def compare(request):
                if "comparisons" in request["format"]["properties"]:
                    return {"comparisons": [
                        dict(id=1, significance=2, support=5, clarity=4, reason="The keeper is waiting."),
                        dict(id=2, significance=5, support=5, clarity=5, reason="Raising the lantern is the payoff."),
                    ]}
                return {"events": [model_event] if opening in request["prompt"] else []}

            with patch("bookworm_artwork.ask_model", side_effect=compare):
                plan_scene(meal, "", "synthetic-model", jobs)
            record = jobs.scene_plan(meal["id"])
            self.assertEqual(record["choice"]["wiki_scene"], "raise-the-lantern")
            self.assertEqual([event["significance"] for event in record["shortlist"]], [5, 2])
            self.assertEqual(record["choice"]["evidence"], {
                "Chapter#^first": [dict(spine=4, start=0, end=80)],
                "Chapter#^second": [dict(spine=4, start=80, end=160)],
            })
            self.assertEqual(record["references"], [{"entity": "Mira", "revision": 1, "choices": "Fixture coat"}])
            self.assertEqual(jobs.scene_sheets(meal["id"], edition), [(record["references"][0], draft.read_bytes())])
            later = dict(book=edition, id="c" * 32, pages=[dict(spine=5, start=0, end=30, text=TEXT[2])])
            jobs.submit(later)
            self.assertEqual(select_designs(jobs, edition, ["Mira"], [], feed=later, spans=later["pages"]),
                             record["references"])
            with closing(jobs.connect()) as db, db:
                db.execute("UPDATE designs SET book_only_reviewed=0 WHERE book=?", (edition,))
            self.assertEqual(jobs.scene_sheets(meal["id"], edition), [])

    def test_legacy_design_approval_requires_book_only_review(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.sqlite"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("""CREATE TABLE designs (
                    book TEXT, entity TEXT, revision INTEGER, style TEXT, evidence TEXT,
                    choices TEXT, png BLOB, approved INTEGER DEFAULT 0,
                    PRIMARY KEY(book, entity, revision))""")
                db.execute("INSERT INTO designs VALUES(?,?,?,?,?,?,?,1)", ("book", "Mira", 1, STYLE, "[]", '"coat"', b"png"))
            jobs = FeedJobs(path)
            with closing(jobs.connect()) as db:
                self.assertEqual(db.execute("SELECT approved, book_only_reviewed, png FROM designs").fetchone(), (1, 0, b"png"))

    def test_edition_resume_gaps_and_sheet_revisions(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp)/"local.epub"
            book = epub(file)
            jobs = FeedJobs(Path(tmp)/"queue.sqlite")
            with self.assertRaisesRegex(ValueError, "Edition mismatch"):
                import_book(jobs,file,"0"*32,facts)
            def interrupt(text):
                if text == TEXT[1]: raise RuntimeError("power off")
                return facts(text)
            with self.assertRaises(RuntimeError):
                import_book(jobs,file,book,interrupt)
            resumed = []
            def remaining(text):
                resumed.append(text)
                return facts(text)
            self.assertEqual(import_book(jobs,file,book,remaining),book)
            self.assertEqual(resumed,list(TEXT[1:]))
            a = dict(book=book,id="a"*32,pages=[dict(spine=0,start=0,end=0xffffffff,text=TEXT[0])])
            c = dict(book=book,id="c"*32,pages=[dict(spine=2,start=0,end=0xffffffff,text=TEXT[2])])
            jobs.submit(a)
            jobs.submit(c)
            unlocked = eligible(jobs,c,c["pages"])
            self.assertEqual([f["quote"] for f in unlocked],[TEXT[0],TEXT[2]])
            hidden = dict(facts(TEXT[1])[0],spine=1,start=0,end=len(TEXT[1]))
            with closing(jobs.connect()) as db, db:
                for revision, evidence in [(1,unlocked[:1]),(2,[hidden])]:
                    db.execute("INSERT INTO designs VALUES(?,?,?,?,?,?,?,1,1)",(book,"Mira",revision,STYLE,
                               json.dumps(evidence),json.dumps("Original collar"),bytes([revision])))
            refs = select_designs(jobs,book,["Mira"],unlocked)
            self.assertEqual([r["revision"] for r in refs],[1])
            self.assertEqual(select_designs(jobs,"d"*32,["Mira"],unlocked),[])
            self.assertEqual(select_designs(jobs,book,["Ada"],unlocked),[])
            # A truncated excerpt or a mismatch must never unlock the whole range.
            mismatch=dict(a,pages=[dict(a["pages"][0],text="Mira wore a blue coat.")])
            self.assertEqual(eligible(jobs,mismatch,mismatch["pages"]),[])
            import_book(jobs,file,book,lambda _:self.fail("already indexed"))
            self.assertEqual(select_designs(jobs,book,["Mira"],unlocked),refs)
