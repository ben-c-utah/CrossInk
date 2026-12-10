from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from bookworm_artwork import AdventureRenderer, ArtworkRejected
from bookworm_feed import FeedJobs
from bookworm_library import STYLE, VERSION, register_source
from bookworm_owner import setup
from bookworm_planner import scene_brief
from bookworm_reference_evidence import CharacterEvidence
from bookworm_references import CharacterReferences, ReferenceUnavailable, questionnaire_profile
from bookworm_wiki import import_wiki


def write_epub(path, sections):
    with ZipFile(path, "w") as archive:
        archive.writestr("META-INF/container.xml", '<container><rootfile full-path="book.opf"/></container>')
        manifest = "".join(f'<item id="c{i}" href="{i}.xhtml"/>' for i in range(len(sections)))
        spine = "".join(f'<itemref idref="c{i}"/>' for i in range(len(sections)))
        archive.writestr("book.opf", f"<package><manifest>{manifest}</manifest><spine>{spine}</spine></package>")
        for i, section in enumerate(sections):
            archive.writestr(f"{i}.xhtml", f"<html><body>{section}</body></html>")


def page(spine, text):
    return {"spine": spine, "start": 0, "end": len(text), "text": text}


def choice(entity, source):
    return dict(cast=[entity], props=[], place="", action=f"{entity} turns at the gate",
                spans=[{key: source[key] for key in ("spine", "start", "end")}])


class ReferenceRecoveryTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.jobs = FeedJobs(self.folder / "isolated.sqlite")
        with closing(self.jobs.connect()) as db, db:
            setup(db)
            db.execute("INSERT INTO preferences VALUES('reference_allowance','5')")

    def submit(self, book, pages, job="1"):
        feed = {"book": book, "id": job * 32, "pages": pages}
        self.jobs.submit(feed)
        return feed

    def test_other_characters_appearance_does_not_skip_rescan(self):
        path = self.folder / "fixture.epub"
        action = "Mira watched the professor narrow his eyes before she caught the rope."
        earlier = "Mira wore a bronze pin beside the collar of her green coat."
        write_epub(path, [f"<p>{earlier}</p>", f"<p>{action}</p><p>Mira later dyed her hair silver.</p>"])
        book = register_source(self.jobs, path)
        source = page(1, action)
        feed = self.submit(book, [source])
        workflow = CharacterReferences(self.jobs, "fixture", "fixture", "placeholder")

        def profile(entity, names, excerpts, model, scene_excerpts, *, appearance_ids):
            self.assertEqual(entity, "Mira")
            self.assertTrue(any("bronze pin" in excerpt for excerpt in excerpts))
            self.assertFalse(any("bronze pin" in excerpt for excerpt in scene_excerpts))
            self.assertFalse(any("dyed" in excerpt for excerpt in excerpts))
            return {"direction": "A young pupil with a bronze clasp", "excerpts": excerpts}

        with patch("bookworm_references.questionnaire_profile", side_effect=profile) as gather, \
             patch("bookworm_references.draw_sheet", return_value=b"reference png") as draw, \
             patch("bookworm_references.review_sheet", return_value=True):
            sheets, mapping, _ = workflow.resolve(feed, choice("Mira", source))
            self.assertEqual(sheets[0], b"reference png")
            self.assertIn("Figure 1", mapping[0])
            self.assertEqual(len(sheets), 4)
            self.assertEqual(workflow.resolve(feed, choice("Mira", source))[0], sheets)
        gather.assert_called_once()
        self.assertIn("bronze clasp", draw.call_args.args[0])
        draw.assert_called_once()

    def test_wiki_aliases_recover_only_citations_with_read_source(self):
        path = self.folder / "fixture.epub"
        first = "Mira Vale wore a close dark coat with a copper clasp at its collar."
        future = "Mira Vale arrived at the tower wearing a wide silver crown."
        action = "Mira turned sharply and caught the rope."
        write_epub(path, [f"<p>{first}</p>", f"<p>{action}</p><p>{future}</p>"])
        digest = sha256(path.read_bytes()).hexdigest()
        cast = self.folder / "Cast"
        cast.mkdir()
        (self.folder / "Aliases.md").write_text("[[Cast/Mira Vale|Mira Vale]]", encoding="utf-8")
        (cast / "Mira Vale.md").write_text(
            "# Mira Vale\n\n## Appearance\n\n[[Chapter#^first]] [[Chapter#^future]]\n", encoding="utf-8"
        )
        (self.folder / "Chapter.md").write_text(f"{first} ^first\n{future} ^future\n", encoding="utf-8")
        manifest = self.folder / "manifest.json"
        manifest.write_text(json.dumps({"epub": path.name, "epub_sha256": digest,
                                        "cast_index": "Aliases.md", "scenes": []}), encoding="utf-8")
        edition = "f" * 32
        import_wiki(self.jobs, self.folder, manifest, edition)
        source = page(4, action)
        feed = self.submit(edition, [source])
        evidence = CharacterEvidence(self.jobs, feed, (4, source["end"]))
        entity, aliases = evidence.resolve("Mira")
        self.assertEqual(entity, "Mira Vale")
        evidence.rescan()
        excerpts, appearance_ids = evidence.excerpts(entity, aliases, [])
        self.assertIn(first.rstrip(".").lower(), excerpts)
        self.assertEqual(appearance_ids, {excerpts.index(first.rstrip(".").lower()) + 1})
        self.assertFalse(any("silver crown" in excerpt for excerpt in excerpts))

    def test_profile_records_each_question_and_separates_uncited_choices(self):
        report = {"identity": {"text": "human school pupil", "source": 1},
                  "choices": ["undecorated cuffs"], "answers": [
                      {"question": 3, "text": "looks for her friend", "source": 1},
                      {"question": 4, "text": "recovers quickly", "source": 2}
                  ]}
        physical = {"appearance": [{"text": "plain coat", "source": 1, "proof": "wore a coat"},
                                   {"text": "silver hair", "source": 2, "proof": "silver hair"}]}
        with patch("bookworm_artwork.ask_model", side_effect=[report, physical]) as ask:
            profile = questionnaire_profile("Mira", ["Mira"], ["The pupil Mira wore a coat and searched the room."], "fixture")
        self.assertEqual(len(json.loads(ask.call_args_list[0].args[0]["prompt"])["questionnaire"]), 16)
        self.assertEqual(len(profile["answers"]), 16)
        self.assertEqual(profile["answers"][2]["source"], 1)
        self.assertEqual(profile["answers"][3]["source"], 0)
        self.assertNotIn("silver hair", profile["direction"])

    def test_profile_recovers_appearance_omitted_by_questionnaire(self):
        report = {"identity": {"text": "human pupil", "source": 1}, "appearance": [], "answers": []}
        physical = {"appearance": [{"text": "bronze clasp", "source": 1, "proof": "bronze pin"}]}
        with patch("bookworm_artwork.ask_model", side_effect=[report, physical]) as ask:
            result = questionnaire_profile("Mira", ["Mira"], ["The pupil Mira wore a bronze pin."], "fixture")
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(result["appearance"], [{"text": "bronze clasp", "source": 1}])

    def test_partial_profile_recovers_distinctive_traits_and_filters_notes(self):
        excerpt = "Mira wore round spectacles and had a star-shaped scar. A dirt smudge covered her nose."
        report = {"identity": {"text": "human child", "source": 1},
                  "appearance": [{"text": "round eyewear", "source": 1}],
                  "choices": ["Plain cuffs", "plain cuffs.", "What catches their attention first?",
                              "{text: source, 1}"],
                  "expression": {"text": "Mira, 1", "source": 1}}
        physical = {"appearance": [{"text": "round eyewear", "source": 1, "proof": "round spectacles"},
                                   {"text": "silver hair", "source": 1, "proof": "silver hair"},
                                   {"text": "brown eyes", "source": 1, "proof": "round spectacles"},
                                   {"text": "smudged nose", "source": 1, "proof": "dirt smudge covered her nose"}]}
        focused = {"appearance": [{"text": "star scar", "source": 1, "proof": "star-shaped scar"}]}
        with patch("bookworm_artwork.ask_model", side_effect=[report, physical, focused]) as ask:
            result = questionnaire_profile("Mira", ["Mira"], [excerpt], "fixture")
        self.assertEqual(json.loads(ask.call_args.args[0]["prompt"])["details"], ["scar"])
        self.assertEqual([fact["text"] for fact in result["appearance"]], ["star scar", "round eyewear"])
        self.assertEqual(result["choices"], ["Plain cuffs"])
        self.assertIsNone(result["cue"])

    def test_role_fallback_records_the_exact_named_excerpt(self):
        report = {"identity": {"text": "unknown", "source": 0}, "appearance": []}
        roles = {"figures": [dict(number=1, species="human", appearance="school pupil", evidence_id=1)]}
        first = "Mira opened the gate."
        second = "The pupil Mira joined the other students."
        with patch("bookworm_artwork.ask_model", side_effect=[report, report, roles]):
            result = questionnaire_profile("Mira", ["Mira"], [first, second], "fixture")
        self.assertEqual(result["identity"], {"text": "human, school pupil", "source": 2})

    def test_role_fallback_uses_fed_scene_with_recovered_appearance(self):
        appearance = {"text": "bronze clasp", "source": 1}
        report = {"identity": {"text": "unknown", "source": 0}}
        physical = {"appearance": [{**appearance, "proof": "bronze pin"}]}
        roles = {"figures": [dict(number=1, species="human", appearance="school pupil", evidence_id=1)]}
        earlier = "Mira wore a bronze pin."
        scene = "The pupil Mira joined the other students."
        with patch("bookworm_artwork.ask_model", side_effect=[report, physical, roles]):
            result = questionnaire_profile("Mira", ["Mira"], [earlier], "fixture", [scene])
        self.assertEqual(result["appearance"], [appearance])
        self.assertEqual(result["identity"], {"text": "human, school pupil", "source": 2})
        self.assertEqual(result["excerpts"], [earlier, scene.removesuffix(".")])

    def test_joining_short_descriptions_does_not_export_a_copied_phrase(self):
        from bookworm_artwork import word_runs

        report = {"identity": {"text": "young school pupil", "source": 1}}
        physical = {"appearance": [{"text": "with round glasses", "source": 1, "proof": "round glasses"},
                                   {"text": "untidy hair", "source": 1, "proof": "messy hair"}]}
        excerpt = "Mira was a young school pupil with round glasses and messy hair."
        with patch("bookworm_artwork.ask_model", side_effect=[report, physical]):
            result = questionnaire_profile("Mira", ["Mira"], [excerpt], "fixture")
        self.assertIn("with round glasses", result["direction"])
        self.assertFalse(word_runs(result["direction"], 5) & word_runs(excerpt, 5))

    def run_renderer(self, feed, choices, profile):
        first = choices[0]
        self.jobs.scene_plan(feed["id"], {"choice": first, "brief": scene_brief(first), "shortlist": choices})
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test-placeholder"}):
            renderer = AdventureRenderer(self.jobs, require_references=True)
        profile_response = profile if profile is not None else lambda *args, **kwargs: None
        with patch("bookworm_artwork.outbound_direction", return_value="Figure 1 turns at a gate."), \
             patch("bookworm_references.questionnaire_profile", side_effect=profile_response), \
             patch("bookworm_references.draw_sheet", return_value=b"new png"), \
             patch("bookworm_references.review_sheet", return_value=True):
            with patch.object(renderer, "request_image", return_value=b"draft") as request, \
                 patch.object(renderer, "review_output", return_value=b"art"):
                if profile is None:
                    with self.assertRaisesRegex(ArtworkRejected, "reference_evidence_missing"):
                        renderer(feed, "")
                    request.assert_not_called()
                else:
                    self.assertEqual(renderer(feed, ""), b"art")
                    request.assert_called_once()
                    self.assertEqual(request.call_args.args[3][0], b"new png")
                    self.assertIn("identity reference for Figure 1", request.call_args.args[2])
        return renderer

    def test_scene_generation_moves_to_next_ranked_cast(self):
        pages = [page(1, "Mira turned sharply at the gate."), page(2, "Talia the pupil bolted from the yard.")]
        feed = self.submit("f" * 32, pages)
        def profile(entity, names, excerpts, model, scene_excerpts, *, appearance_ids):
            return {"direction": "human school pupil", "excerpts": excerpts} if entity == "Talia" else None
        self.run_renderer(feed, [choice("Mira", pages[0]), choice("Talia", pages[1])], profile)
        with closing(self.jobs.connect()) as db:
            logged = db.execute("SELECT detail FROM review_history WHERE job=?", (feed["id"],)).fetchone()[0]
        self.assertIn("missing_evidence", logged)

    def test_scene_preparation_binds_only_visible_individuals(self):
        source = page(1, "Mira caught the flag for the Ravens while shouting Tara's name.")
        feed = self.submit("f" * 32, [source])
        event = dict(choice("Mira", source), passage=1, evidence=source["text"], cast=["Mira", "Ravens", "Tara"])
        self.jobs.scene_plan(feed["id"], {"choice": event, "brief": scene_brief(event)})
        with patch.dict("os.environ", {"OPENAI_API_KEY": "placeholder"}):
            renderer = AdventureRenderer(self.jobs, require_references=True)
        roles = {"1": "visible individual", "2": "group or place", "3": "only mentioned", "missing": []}
        with patch("bookworm_artwork.ask_model", return_value=roles), \
             patch.object(renderer, "prepare_scene", return_value=("figure 1", [], {})) as prepare, \
             patch.object(renderer, "request_image", return_value=b"draft"), \
             patch.object(renderer, "review_output", return_value=b"art"):
            renderer(feed, "")
        plan, brief = prepare.call_args.args[2:]
        self.assertEqual(plan["choice"]["cast"], ["Mira"])
        self.assertIn("Visible cast: Mira.", brief)

    def test_missing_evidence_hold_reopens_only_for_relevant_changes(self):
        source = page(1, "Mira turned sharply at the gate.")
        feed = self.submit("f" * 32, [source])
        renderer = self.run_renderer(feed, [choice("Mira", source)], None)
        self.assertEqual(self.jobs.artwork_status(feed["id"])[0], 204)
        renderer.references.retry_changed_holds()
        self.assertNotIn(feed["id"], self.jobs.pending())
        self.submit(feed["book"], [page(2, "Mira put on a visiting teacher's cap.")], job="2")
        renderer.references.retry_changed_holds()
        self.assertNotIn(feed["id"], self.jobs.pending())
        self.submit(feed["book"], [page(0, "The young pupil Mira wore a bronze pin.")], job="3")
        renderer.references.retry_changed_holds()
        self.assertIn(feed["id"], self.jobs.pending())

    def test_uncertain_reference_request_cannot_be_repeated(self):
        workflow = CharacterReferences(self.jobs, "fixture", "fixture", "placeholder")
        profile = {"direction": "human school pupil", "excerpts": ["Mira was a pupil."]}
        with patch("bookworm_references.draw_sheet", side_effect=TimeoutError) as draw:
            for _ in range(2):
                with self.assertRaisesRegex(ReferenceUnavailable, "uncertain_request"):
                    workflow.produce("f" * 32, "Mira", (1, 40), profile, ())
        draw.assert_called_once()

    def test_approved_reference_is_reused_without_profile_or_image_request(self):
        book = "f" * 32
        text = "Mira wore a bronze pin."
        source = page(0, text)
        feed = self.submit(book, [source])
        fact = dict(entity="Mira", kind="appearance", quote=text, spine=0, start=0, end=len(text))
        with closing(self.jobs.connect()) as db, db:
            db.execute("INSERT INTO chapters VALUES(?,?,?,?,?)", (book, 0, VERSION, text, json.dumps([fact])))
            db.execute("INSERT INTO designs VALUES(?,?,?,?,?,?,?,?,?)",
                       (book, "Mira", 1, STYLE, json.dumps([fact]), json.dumps("Bronze pin"), b"approved png", 1, 1))
        workflow = CharacterReferences(self.jobs, "fixture", "fixture", "placeholder")
        with patch("bookworm_references.questionnaire_profile") as profile, patch("bookworm_references.draw_sheet") as draw:
            refs, _, _ = workflow.resolve(feed, choice("Mira", source))
        self.assertEqual(refs[0], b"approved png")
        profile.assert_not_called()
        draw.assert_not_called()

    def test_reference_retries_after_review_and_keeps_the_passing_sheet(self):
        workflow = CharacterReferences(self.jobs, "fixture", "fixture", "placeholder")
        profile = {"direction": "human school pupil", "excerpts": ["Mira was a pupil."]}
        with patch("bookworm_references.draw_sheet", side_effect=[b"first", b"second"]) as draw, \
             patch("bookworm_references.review_sheet", side_effect=[False, True]):
            self.assertEqual(workflow.produce("f" * 32, "Mira", (1, 40), profile, ()), b"second")
            self.assertEqual(workflow.produce("f" * 32, "Mira", (1, 40), profile, ()), b"second")
        self.assertEqual(draw.call_count, 2)

    def test_reusing_a_sheet_keeps_identity_and_drops_the_old_scene_pose(self):
        from bookworm_references import scene_identity
        profile = {"identity": {"text": "human pupil"}, "appearance": [{"text": "round glasses"}],
                   "direction": "For the inset draw the pupil reading a letter."}
        self.assertEqual(scene_identity(profile, ["Mira"]), "human pupil. Appearance detail. round glasses")

    def test_trait_proof_keeps_its_explicit_owner(self):
        from bookworm_references import belongs_to_another_character
        source = "As Mira looked up, the scar on Ta\u00adlia’s forehead hurt."
        self.assertTrue(belongs_to_another_character("the scar", source, ["Mira"]))
        self.assertFalse(belongs_to_another_character("the scar", source, ["Talia"]))

    def test_visible_cast_recovers_a_named_recipient(self):
        from bookworm_artwork import visible_cast
        event = {"cast": ["Mira"], "action": "Mira hands Talia the flag.", "start": 4, "focus": 5,
                 "evidence": "Luca finishes his tea. Mira hands Talia the flag."}
        with patch("bookworm_artwork.ask_model", return_value={"1": "visible individual", "missing": ["Talia"]}) as ask:
            self.assertEqual(visible_cast(event, "fixture"), {"Mira": "visible individual", "Talia": "visible individual"})
        self.assertEqual(json.loads(ask.call_args.args[0]["prompt"])["focal_action"], "Mira hands Talia the flag.")
