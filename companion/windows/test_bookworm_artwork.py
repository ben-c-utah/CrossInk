import base64
from email.message import Message
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from PIL import Image, ImageOps

from bookworm_artwork import (AdventureRenderer, ArtworkRejected, BOOK_ONLY_ART_DIRECTION, IMAGE_URL, REFERENCE, PlannerUnavailable,
                              make_sleep_overlay, plan_scene, review_image)
from bookworm_feed import FeedJobs, ImageAlreadyRequested


FEED = {"id": "1" * 32, "book": "2" * 32, "pages": [
    {"spine": 4, "start": 18, "end": 90, "text": "The beetle rolled the copper coin down a steep stone ramp."}
]}


def response(text, status="completed"):
    return {"status": status, "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]}


def vignette():
    image = Image.new("LA", (100, 200))
    image.paste((0, 255), (21, 31, 79, 130))
    image.paste((255, 0), (40, 60, 50, 70))
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class BookwormArtworkTest(unittest.TestCase):
    def test_cast_rewrites_named_narration_as_a_visual_description(self):
        from bookworm_artwork import cast_descriptions

        source = ("Mira was hanging on to every word her teacher said. "
                  "The round-faced pupil Mira gripped the rail.")
        first = dict(number=1, species="human", appearance="Mira was hanging on to every word her teacher said",
                     evidence="Mira was hanging on to every word her teacher said")
        second = dict(number=1, species="human", appearance="Mira: round-faced pupil",
                      evidence="The round-faced pupil Mira gripped the rail")
        with patch("bookworm_artwork.ask_model", side_effect=[{"figures": [first]}, {"figures": [second]}]) as ask:
            self.assertEqual(cast_descriptions(["Mira"], source, "fixture"), {1: "human, round-faced pupil"})
        self.assertEqual(ask.call_count, 2)

    def test_cast_can_keep_a_grounded_human_role_after_malformed_descriptions(self):
        from bookworm_artwork import cast_descriptions

        source = "During the flying lesson, Mira joined the other pupils."
        narration = {"figures": [
            dict(number=1, species="round-faced school pupil", appearance="holds a broom", evidence=source)
        ]}
        report = {"figures": [dict(number=1, species="human", appearance="school pupil", evidence_id=1)]}
        with patch("bookworm_artwork.ask_model", side_effect=[narration, narration, report]) as ask:
            result = cast_descriptions(["Mira"], source, "fixture")
        self.assertEqual(result, {1: "human, school pupil"})
        self.assertEqual(ask.call_count, 3)
        self.assertEqual(json.loads(ask.call_args.args[0]["prompt"])["numbered_cast"][0]["excerpts"],
                         [{"id": 1, "text": source.rstrip(".")}])

    def test_cast_evidence_must_name_the_figure_it_supports(self):
        from bookworm_artwork import PlannerResponseError, parse_cast_descriptions

        source = "Jules wore circular glasses. The pupil Ada tied back her curls."
        figure = dict(number=1, species="human", appearance="pupil", evidence="The pupil Ada tied back her curls")
        with self.assertRaisesRegex(PlannerResponseError, "unsupported"):
            parse_cast_descriptions({"figures": [figure]}, {1: "Jules"}, ["Jules", "Ada"], source)

    def test_renderer_sends_summary_and_reference_and_only_requests_once(self):
        with TemporaryDirectory() as folder:
            db = Path(folder) / "feeds.db"
            jobs = FeedJobs(db)
            source = "Mira Stone wore round spectacles. The pupil Ada tied back her curls."
            feed = dict(FEED, pages=[dict(spine=4, start=0, end=len(source), text=source)])
            jobs.submit(feed)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "local-test-placeholder"}):
                renderer = AdventureRenderer(jobs)
            response = {"data": [{"b64_json": base64.b64encode(vignette()).decode("ascii")}]}
            scene = "Mira Stone guides a large coin down a ramp beside Ada. Mira signals the worm."
            jobs.scene_plan(FEED["id"], {
                "choice": {"cast": ["Mira Stone", "Ada"]},
                "brief": scene + " Reference sheet for Mira Stone: An unreviewed older coat design.",
                "references": [{"entity": "Mira Stone", "revision": 1, "choices": "An unreviewed older coat design"}],
            })
            profiles = {"figures": [
                {"number": 1, "species": "human", "appearance": "pupil with circular glasses",
                 "evidence": "Mira Stone wore round spectacles"},
                {"number": 2, "species": "pupil", "appearance": "tied curls",
                 "evidence": "The pupil Ada tied back her curls"},
            ]}
            with patch("bookworm_artwork.review_image") as review, \
                 patch("bookworm_artwork.ask_model", return_value=profiles), \
                 patch("bookworm_artwork.post_json", return_value=response) as send:
                first = jobs.render(FEED["id"], renderer)
                self.assertEqual(FeedJobs(db).render(FEED["id"], renderer), first)
                send.assert_called_once()
                url, payload = send.call_args.args
                self.assertEqual(url, IMAGE_URL)
                self.assertEqual(payload["n"], 1)
                self.assertIn(BOOK_ONLY_ART_DIRECTION, payload["prompt"])
                self.assertIn("Make the selected action read first at small size.", payload["prompt"])
                self.assertIn("medium-gray irises and small distinct black pupils", payload["prompt"])
                self.assertIn("Draw only the stated visible cast", payload["prompt"])
                self.assertIn("pen weight at every distance", payload["prompt"])
                self.assertIn("same charcoal gray at every size", payload["prompt"])
                self.assertIn("a few spaced marks that stay distinct at reader size", payload["prompt"])
                self.assertNotRegex(payload["prompt"].lower(), r"\bboa\b|individual scales")
                self.assertIn("figure 1 guides a large coin down a ramp beside figure 2. figure 1 signals the worm.",
                              payload["prompt"])
                self.assertIn("Figure 1 is human, pupil with circular glasses.", payload["prompt"])
                self.assertIn("Figure 2 is human, pupil, tied curls.", payload["prompt"])
                self.assertEqual(review.call_args.kwargs["grounded_scene"]["cast"],
                                 ["human, pupil with circular glasses", "human, pupil, tied curls"])
                self.assertNotIn("Mira", payload["prompt"])
                self.assertNotIn("Ada", payload["prompt"])
                self.assertNotIn("unreviewed older coat design", payload["prompt"])
                self.assertNotIn("Mira Stone wore round spectacles", payload["prompt"])
                self.assertEqual(len(payload["images"]), 1)
                prefix, encoded = payload["images"][0]["image_url"].split(",", 1)
                self.assertEqual(prefix, "data:image/png;base64")
                self.assertEqual(REFERENCE.name, "bookworm-wise-portrait-v10.png")
                with Image.open(REFERENCE) as source, Image.open(BytesIO(base64.b64decode(encoded))) as attached:
                    expected = source.convert("RGBA")
                    expected.thumbnail((768, 768), Image.Resampling.LANCZOS)
                    self.assertEqual(attached.tobytes(), expected.tobytes())

    def test_uncertain_request_is_held_across_restarts(self):
        with TemporaryDirectory() as folder:
            db = Path(folder) / "feeds.db"
            jobs = FeedJobs(db)
            jobs.submit(FEED)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "local-test-placeholder"}):
                renderer = AdventureRenderer(jobs)
            with patch("bookworm_artwork.plan_scene", return_value="The worm catches a rolling coin."), \
                 patch("bookworm_artwork.post_json", side_effect=TimeoutError) as send:
                with self.assertRaises(TimeoutError):
                    jobs.render(FEED["id"], renderer)
                reopened = FeedJobs(db)
                self.assertEqual(reopened.artwork_status(FEED["id"]), (204, None, "request_uncertain", 1))
                self.assertEqual(reopened.pending(skip_unresolved_attempts=True), [])
                with self.assertRaises(ImageAlreadyRequested):
                    reopened.render(FEED["id"], renderer)
                send.assert_called_once()

    def test_restart_stops_a_reserved_scene_without_a_response(self):
        with TemporaryDirectory() as folder:
            db = Path(folder) / "feeds.db"
            jobs = FeedJobs(db)
            jobs.submit(FEED)
            jobs.reserve_image(FEED["id"], "The worm watches a coin.", "first-scene")
            self.assertEqual(jobs.artwork_status(FEED["id"]), (202, None, None, 1))
            reopened = FeedJobs(db)
            reopened.stop_interrupted_attempts()
            self.assertEqual(reopened.artwork_status(FEED["id"]), (204, None, "request_uncertain", 1))
            self.assertEqual(reopened.pending(skip_unresolved_attempts=True), [])

    def test_external_image_uses_local_paraphrase_and_leaves_source_quotes_in_plan(self):
        with TemporaryDirectory() as folder:
            jobs = FeedJobs(Path(folder) / "feeds.db")
            jobs.submit(FEED)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "local-test-placeholder"}):
                renderer = AdventureRenderer(jobs)
            excerpt = FEED["pages"][0]["text"]
            quote = "A raw appearance quote attached only for local inspection."
            jobs.scene_plan(FEED["id"], {
                "choice": {"cast": []},
                "brief": excerpt + " Appearance evidence: " + quote,
            })
            response = {"data": [{"b64_json": base64.b64encode(vignette()).decode("ascii")}]}
            paraphrase = {"direction": "A beetle pushes a heavy coin downhill on a stone slope."}
            with patch("bookworm_artwork.ask_model", return_value=paraphrase) as rewrite, \
                 patch("bookworm_artwork.review_image"), \
                 patch("bookworm_artwork.post_json", return_value=response) as send:
                jobs.render(FEED["id"], renderer)
            rewrite.assert_called_once()
            send.assert_called_once()
            url, payload = send.call_args.args
            self.assertEqual(url, IMAGE_URL)
            self.assertIn(paraphrase["direction"], payload["prompt"])
            self.assertNotIn(excerpt, payload["prompt"])
            self.assertNotIn(quote, payload["prompt"])
            self.assertIn(quote, jobs.scene_plan(FEED["id"])["brief"])

    def test_bookworm_installs_first_successful_fallback(self):
        from bookworm_planner import scene_brief
        with TemporaryDirectory() as folder:
            jobs = FeedJobs(Path(folder) / "feeds.db")
            feed = dict(FEED, pages=[{"spine": 4, "start": 0, "end": 112,
                                    "text": "A beetle rolls a coin. A crow takes flight. Nia opens the gate."}])
            jobs.submit(feed)
            events = [
                {"cast": [actor], "action": action, "props": [], "place": "", "role": "watches quietly",
                 "spans": [{"spine": 4, "start": 0, "end": 112}], "evidence": f"{actor} {action}"}
                for actor, action in [("A beetle", "rolls a coin"), ("A crow", "takes flight"), ("Nia", "opens the gate")]
            ]
            jobs.scene_plan(feed["id"], {"choice": events[0], "brief": scene_brief(events[0]), "shortlist": events})
            with patch.dict(os.environ, {"OPENAI_API_KEY": "local-test-placeholder"}):
                renderer = AdventureRenderer(jobs)
            block = HTTPError(IMAGE_URL, 400, "Rejected", Message(),
                              BytesIO(b'{"error":{"code":"moderation_blocked"}}'))
            response = {"data": [{"b64_json": base64.b64encode(vignette()).decode("ascii")}]}
            with patch("bookworm_artwork.post_json", side_effect=[block, response]) as send, \
                 patch("bookworm_artwork.review_image"):
                artwork = jobs.render(feed["id"], renderer)
                self.assertEqual(jobs.render(feed["id"], renderer), artwork)
            self.assertEqual(send.call_count, 2)
            self.assertIn("takes flight", send.call_args.args[1]["prompt"])
            self.assertEqual(jobs.artwork_status(feed["id"]), (200, artwork, None, 2))

    def test_external_image_paraphrases_earlier_meal_context(self):
        with TemporaryDirectory() as folder:
            jobs = FeedJobs(Path(folder) / "feeds.db")
            excerpt = "A silver lantern flickered beside the narrow doorway."
            jobs.submit({"id": "3" * 32, "book": FEED["book"], "pages": [
                {"spine": 3, "start": 0, "end": len(excerpt), "text": excerpt}
            ]})
            jobs.submit(FEED)
            jobs.scene_plan(FEED["id"], {"choice": {"cast": []}, "brief": excerpt})
            with patch.dict(os.environ, {"OPENAI_API_KEY": "local-test-placeholder"}):
                renderer = AdventureRenderer(jobs)
            direction = "Put a wavering lamp next to a slim entryway."
            response = {"data": [{"b64_json": base64.b64encode(vignette()).decode("ascii")}]}
            rewrites = [{"direction": excerpt}, {"direction": excerpt}, {"directions": [excerpt, direction]}]
            with patch("bookworm_artwork.ask_model", side_effect=rewrites) as rewrite, \
                 patch("bookworm_artwork.review_image"), \
                 patch("bookworm_artwork.post_json", return_value=response) as send:
                jobs.render(FEED["id"], renderer)
            self.assertEqual(rewrite.call_count, 3)
            self.assertIn("silver lantern flickered beside the", rewrite.call_args.args[0]["prompt"])
            send.assert_called_once()
            self.assertIn(direction, send.call_args.args[1]["prompt"])
            self.assertNotIn(excerpt, send.call_args.args[1]["prompt"])

    def test_planner_rejects_unread_props_and_merges_reactions(self):
        from bookworm_planner import plan
        candidate = dict(start=1, focus=1, end=1, cast=["beetle"], action="rolls the coin", props=["coin"], place="ramp")
        options = [candidate, dict(candidate, props=["dragon"])]
        record = plan(FEED, "stub", lambda _: {"events":options})
        self.assertEqual(len(record["shortlist"]), 1)
        self.assertEqual(len(record["merged_or_rejected"]), 2)
        self.assertNotIn("dragon", record["brief"])
        self.assertIn("watches from the side", record["brief"])

    def test_live_classroom_action_beats_a_higher_scoring_train_recollection(self):
        from bookworm_planner import plan

        recall = "The pupil remembered his friend telling him about a carriage on the train."
        lesson = "The teacher tipped a jar into a bubbling cauldron in the classroom."
        text = f"{recall} {lesson}"
        feed = dict(FEED, pages=[dict(spine=2, start=0, end=len(text), text=text)])
        train = dict(start=1, focus=1, end=1, cast=["pupil", "friend"], action="remembered",
                     props=["carriage"], place="train")
        classroom = dict(start=2, focus=2, end=2, cast=["teacher"], action="tips a jar",
                         props=["jar", "cauldron"], place="classroom")
        for memory_candidate in (train, dict(train, action="telling", cast=["friend"])):
            with self.subTest(action=memory_candidate["action"]):
                record = plan(feed, "fixture", lambda _: {"events": [memory_candidate, classroom]})
                self.assertEqual(record["choice"]["place"], "classroom")
                self.assertEqual(len(record["shortlist"]), 1)

    def test_stitched_meal_ranks_the_payoff_independently_of_pagination(self):
        from bookworm_planner import plan, reassemble

        initial = "A messenger brought Talia a copper ring."
        setup = "A guard tossed it into the river."
        payoff = "Talia jumped from the bridge and caught the ring."
        final = "Talia crossed safely."

        def model(request):
            if "comparisons" in request["format"]["properties"]:
                return {"comparisons": [
                    dict(id=1, significance=2, support=5, clarity=5, reason="The delivery sets up the later rescue."),
                    dict(id=2, significance=5, support=5, clarity=4, reason="The catch resolves the danger."),
                ]}
            self.assertIn(f"2. {setup}\n3. {payoff}", request["prompt"])
            return {"events": [
                dict(start=1, focus=1, end=1, cast=["messenger", "Talia"], action="The messenger delivers a ring",
                     props=["ring"], place=""),
                dict(start=2, focus=3, end=4, cast=["Talia"], action="Talia dives to catch the thrown ring",
                     props=["ring"], place="bridge"),
            ]}

        text = " ".join([initial, setup, payoff, final])
        for cuts in ([], [len(initial), len(initial) + 1 + len(setup)], [text.index("caught")]):
            bounds = [0, *cuts, len(text)]
            feed = dict(FEED, pages=[dict(spine=1, start=a, end=b, text=text[a:b]) for a, b in zip(bounds, bounds[1:])])
            self.assertEqual(reassemble(feed["pages"])[0]["text"], text)
            record = plan(feed, "fixture", model)
            self.assertEqual(record["choice"]["id"], 2)
            self.assertEqual(record["choice"]["evidence"], " ".join([setup, payoff, final]))
            self.assertEqual(record["comparisons"][0]["stage"], "final")
            self.assertNotIn("role", record["candidates"][0])

    def test_stitching_preserves_unfed_gaps_and_chapter_boundaries(self):
        from bookworm_planner import reassemble

        passages = reassemble([
            dict(spine=2, start=0, end=5, text="some\u00ad"),
            dict(spine=2, start=5, end=10, text="thing"),
            dict(spine=2, start=20, end=25, text="else"),
            dict(spine=3, start=25, end=30, text="home"),
        ])
        self.assertEqual([p["text"] for p in passages], ["something", "else", "home"])
        self.assertEqual(passages[1]["gap_before"], {"start": 10, "end": 20})
        self.assertIsNone(passages[2]["gap_before"])

    def test_event_grouping_keeps_throw_and_catch_together(self):
        from bookworm_planner import plan

        text = ("A messenger brought Talia a copper ring. Talia saw the guard throw it high. "
                "She dived for the ring and caught it.")
        beat = dict(cast=["Talia"], props=["ring"], place="")
        responses = [
            {"events": [
                dict(beat, start=1, focus=1, end=1, action="Talia receives a ring"),
                dict(beat, start=1, focus=2, end=2, action="The guard throws the ring for Talia to catch"),
                dict(beat, start=3, focus=3, end=3, action="Talia dives to catch the ring"),
            ]},
            {"comparisons": [
                dict(id=1, significance=2, support=5, clarity=5, reason="Establishes the object."),
                dict(id=2, significance=5, support=5, clarity=5, reason="Resolves what happens to it."),
            ]},
        ]
        feed = dict(FEED, pages=[dict(spine=1, start=0, end=len(text), text=text)])
        record = plan(feed, "fixture", lambda _: responses.pop(0))
        self.assertEqual(len(record["candidates"]), 2)
        self.assertEqual(record["choice"]["focus"], 3)
        self.assertIn("Talia saw the guard throw it high.", record["choice"]["setup"])
        self.assertIn("She dived for the ring and caught it.", record["choice"]["evidence"])

    def test_winning_summary_uses_source_instead_of_invented_objects_in_proposals(self):
        from bookworm_planner import plan

        delivery = "A courier brought Talia a parcel."
        payoff = "Talia caught a letter as it fell onto the parcel."
        text = f"{delivery} {payoff}"
        feed = dict(FEED, pages=[dict(spine=1, start=0, end=len(text), text=text)])
        beat = dict(cast=["Talia"], place="", props=["parcel"])
        events = [
            dict(beat, start=1, focus=1, end=1, action="Talia receives a parcel and a second parcel"),
            dict(beat, start=2, focus=2, end=2, action="Talia receives a third parcel and a letter"),
        ]

        record = plan(feed, "fixture", lambda _: {"events": events})

        self.assertEqual(record["choice"]["setup"], delivery)
        self.assertEqual(record["choice"]["action"], payoff)
        self.assertIn(f"{delivery} {payoff}", record["brief"])
        for event in [record["choice"], *record["shortlist"], *record["candidates"]]:
            self.assertNotIn("second parcel", event.get("setup", ""))
            self.assertNotIn("third parcel", event["action"])

    def test_source_summary_is_paraphrased_even_when_its_excerpt_is_short(self):
        from bookworm_artwork import outbound_direction

        excerpt = "Talia catches a letter."
        rewritten = "Figure 1 snatches the falling envelope."
        with patch("bookworm_artwork.ask_model", return_value={"direction": rewritten}) as model:
            result = outbound_direction(excerpt, ["Talia"], [{"text": excerpt}], "", "fixture",
                                        source_excerpt=excerpt)
        self.assertEqual(result, rewritten)
        model.assert_called_once()

    def test_event_grouping_follows_a_prop_referenced_in_the_next_action(self):
        from bookworm_planner import plan

        delivery = dict(start=1, focus=1, end=1, cast=["Talia"], props=["package"], place="",
                        action="Talia receives the package from a courier")
        letter = dict(start=2, focus=2, end=2, cast=["Talia"], props=["letter"], place="",
                      action="Talia receives the letter from a courier")

        def model(request):
            if "events" in request["format"]["properties"]:
                return {"events": [delivery, letter]}
            return {"comparisons": [
                dict(id=1, significance=4, support=5, clarity=4, reason="The package arrives."),
                dict(id=2, significance=3, support=5, clarity=4, reason="The letter arrives."),
            ]}

        for followup, props, expected in (
            ("Talia caught the letter as it fell onto the parcel.", ["package"], 1),
            ("Talia caught the letter as it fell onto the parcel.", [], 1),
            ("Talia caught the letter as it fell onto the table.", [], 2),
            ("Talia stepped out of the way and caught the letter.", [], 2),
        ):
            with self.subTest(followup=followup, props=props):
                text = f"A courier gave Talia a package on the way home. {followup}"
                feed = dict(FEED, pages=[dict(spine=1, start=0, end=len(text), text=text)])
                delivery["props"] = props
                record = plan(feed, "fixture", model)
                self.assertEqual(len(record["candidates"]), expected)
                if expected == 1:
                    self.assertEqual(record["choice"]["evidence"], text)
                    self.assertIn("letter", record["choice"]["props"])
                    self.assertTrue({"package", "parcel"} & set(record["choice"]["props"]))

    def test_planner_revisits_the_uncovered_tail_of_a_full_window(self):
        from bookworm_planner import plan

        prompts = []
        text = " ".join(f"Talia crossed gate number {i}." for i in range(1, 12))
        feed = dict(FEED, pages=[dict(spine=1, start=0, end=len(text), text=text)])

        def model(request):
            properties = request["format"]["properties"]
            if "events" in properties:
                prompts.append(request["prompt"])
                numbers = [int(line.partition(".")[0]) for line in request["prompt"].splitlines()]
                indices = numbers[:properties["events"]["maxItems"]] if len(prompts) == 1 else numbers[-1:]
                return {"events": [
                    dict(start=i, focus=i, end=i, cast=["Talia"], props=[], place="", action="crosses")
                    for i in indices
                ]}
            candidates = json.loads(request["prompt"])
            return {"comparisons": [
                dict(id=e["id"], significance={"1.": 4, "11.": 5}.get(e["evidence"].split()[-1], 3),
                     support=5, clarity=5, reason="Talia crosses the gate.")
                for e in candidates
            ]}

        record = plan(feed, "fixture", model)
        self.assertEqual(len(prompts), 2)
        self.assertIn("11. Talia crossed gate number 11.", prompts[-1])
        self.assertEqual(record["choice"]["focus"], 11)

    def test_equal_scores_get_a_comparative_tie_break(self):
        from bookworm_planner import plan

        text = "Talia raised a flag. Talia pulled the lost boat to shore."
        proposals = [
            dict(start=1, focus=1, end=1, cast=["Talia"], props=["flag"], place="", action="raises the flag"),
            dict(start=2, focus=2, end=2, cast=["Talia"], props=["boat"], place="shore", action="rescues the boat"),
        ]
        rows = [dict(id=i, significance=4, support=5, clarity=4, reason="The scene has a clear actor.") for i in (1, 2)]
        replies = iter([{"events": proposals}, {"comparisons": rows},
                        {"winner": 2, "reason": "The rescue resolves the danger."}])
        feed = dict(FEED, pages=[dict(spine=1, start=0, end=len(text), text=text)])
        record = plan(feed, "fixture", lambda _: next(replies))
        self.assertEqual(record["choice"]["id"], 2)
        self.assertEqual(record["comparisons"][-1]["stage"], "tie-break")

    def test_review_requires_positive_scene_match_for_new_artwork(self):
        expected = {"cast": ["human pupil"], "action": "pours into a cauldron", "place": "classroom"}
        for field in ("cast_matches", "action_matches", "setting_matches", "observation"):
            with self.subTest(field=field):
                report = dict(defect="none", visible_count=1, observation="A worm and a dog on a train",
                              cast_matches=True, action_matches=True, setting_matches=True)
                report.pop(field)
                with patch("bookworm_artwork.ask_model", return_value=report):
                    with self.assertRaisesRegex(ArtworkRejected, "scene_mismatch"):
                        review_image(make_sleep_overlay(vignette()), "An anonymous figure", "fixture",
                                     grounded_scene=expected)

    def test_critical_visual_details_survive_the_scene_rewrite(self):
        from bookworm_artwork import image_request
        from bookworm_planner import scene_brief

        cases = (
            ("Mira lifted the note from a long, thin package. "
             "The note said do not open the parcel.", ["parcel", "note"], "",
             "Figure 1 reads a note by a parcel.",
             [("Figure 1 reads the note", [1])]),
            ("Mira held the copper ring over an open chest. Ada waited with empty hands.", ["ring", "chest"], "",
             "Figure 1 and Figure 2 stand together by a chest.",
             [("Figure 1 suspends the copper ring above the chest", [1]), ("Figure 2 holds nothing", [2])]),
            ("Mira entered a courtyard through the only arch, which had a jagged split down the middle.", [],
             "courtyard", "Figure 1 enters a courtyard.", [("A cracked arch is the only entrance", [1])]),
        )
        for source, props, place, rewritten, wanted in cases:
            with self.subTest(place=place, props=props):
                span = dict(spine=4, start=0, end=len(source))
                feed = dict(FEED, pages=[dict(span, text=source)])
                cast = ["Mira", "Ada"] if "Ada" in source else ["Mira"]
                choice = dict(cast=cast, action=source, props=props, place=place, passage=1, spans=[span],
                              evidence=source, start=1, action_from_source=True)
                renderer = AdventureRenderer.__new__(AdventureRenderer)
                renderer.model = "fixture"
                renderer.references = Mock()
                renderer.references.resolve.return_value = ([], [], {})
                visual = {"requirements": [dict(description=text, sources=sources) for text, sources in wanted]}
                if "parcel" in props:
                    visual["requirements"].append(dict(description="The parcel is a square open box", sources=[1, 2]))
                with patch("bookworm_artwork.ask_model", side_effect=[{"direction": rewritten}, visual]):
                    direction, sheets, grounded = renderer.prepare_scene(feed, "", {"choice": choice}, scene_brief(choice))
                payload = image_request(direction, REFERENCE, sheets)
                by_description = {requirement["description"]: requirement for requirement in grounded["visual_requirements"]}
                for description, sources in wanted:
                    requirement = by_description[description]
                    self.assertIn(description, payload["prompt"])
                    self.assertEqual([citation["sentence"] for citation in requirement["citations"]], sources)
                self.assertIn(rewritten, payload["prompt"])
                self.assertNotIn(source, payload["prompt"])
                self.assertNotIn("citations", payload["prompt"])
                if "parcel" in props:
                    shape = by_description["Give the parcel a long, thin silhouette."]
                    closure = by_description["Keep the parcel closed with its contents hidden."]
                    self.assertEqual(shape["aspect"], "elongated")
                    self.assertEqual(shape["citations"][0]["sentence"], 1)
                    self.assertEqual(closure["citations"][0]["sentence"], 2)
                    self.assertNotIn("square open box", payload["prompt"])

    def test_scene_review_checks_each_required_visual_detail(self):
        expected = {"visual_requirements": [{"description": "A narrow parcel remains wrapped",
                                             "citations": [{"text": "Local citation"}]}]}
        match = dict(defect="none", visible_count=1, observation="One Bookworm beside a parcel.",
                     cast_matches=True, action_matches=True, setting_matches=True)
        png = make_sleep_overlay(vignette())
        for status in ("met", "missing", "unclear"):
            with self.subTest(status=status):
                report = dict(match, requirements=[dict(id=1, status=status, observation="Parcel silhouette")])
                with patch("bookworm_artwork.ask_model", side_effect=[report, report]) as vision:
                    if status == "met":
                        review_image(png, "A parcel beside Bookworm.", "fixture", grounded_scene=expected)
                    else:
                        with self.assertRaisesRegex(ArtworkRejected, "scene_mismatch"):
                            review_image(png, "A parcel beside Bookworm.", "fixture", grounded_scene=expected)
                context = json.loads(vision.call_args_list[0].args[0]["prompt"])["grounded_scene"]
                self.assertEqual(context["visual_requirements"], [{"id": 1, "description": "A narrow parcel remains wrapped"}])

    def test_prop_proportion_review_does_not_show_the_expected_shape(self):
        expected = {"visual_requirements": [{"description": "Give the parcel a long, thin silhouette.",
                                             "subject": "parcel", "aspect": "elongated"}]}
        report = {"aspect": "compact", "observation": "A squat gift box sits beside the reader."}
        scene_match = dict(defect="none", visible_count=1, observation="The cast and action are clear.",
                           cast_matches=True, action_matches=True, setting_matches=True)
        records = []
        with patch("bookworm_artwork.ask_model", side_effect=[report, report, scene_match]) as vision:
            with self.assertRaisesRegex(ArtworkRejected, "scene_mismatch"):
                review_image(make_sleep_overlay(vignette()), "A long parcel", "fixture",
                             record_check=records.append, grounded_scene=expected)
        self.assertEqual([call.args[0]["prompt"] for call in vision.call_args_list[:2]], ["Object to inspect: parcel"] * 2)
        scene_context = json.loads(vision.call_args_list[2].args[0]["prompt"])["grounded_scene"]
        self.assertNotIn("visual_requirements", scene_context)
        self.assertEqual([record["requirements"][0]["status"] for record in records[:2]], ["missing", "missing"])

    def test_prop_proportion_retry_focuses_only_an_unambiguous_detached_object(self):
        expected = {"visual_requirements": [{"description": "Give the parcel a long, thin silhouette.",
                                             "subject": "parcel", "aspect": "elongated"}]}
        missed = dict(aspect="compact", observation="A small parcel is on the ground.")
        checks = dict(defect="none", visible_count=1, observation="The figure is near the parcel.",
                      cast_matches=True, action_matches=True, setting_matches=True)
        scarf = dict(defect="none", visible_count=2, observation="Two scarf ends.")
        cases = ((1, 165, True, False, False, True), (1, 165, False, False, False, False),
                 (1, 38, True, True, False, False), (2, 165, True, False, True, False),
                 (2, 165, True, True, False, False), (2, 165, True, True, True, True))
        for detached, width, identified, first_matched, second_matched, should_pass in cases:
            with self.subTest(detached=detached, width=width, identified=identified,
                              first_matched=first_matched, second_matched=second_matched):
                overlay = Image.new("LA", (480, 800))
                overlay.paste((0, 255), (95, 50, 370, 695))
                overlay.paste((85, 255), (130, 710, 130 + width, 742))
                if detached == 2:
                    overlay.paste((85, 255), (380, 720, 420, 760))
                png = BytesIO()
                overlay.save(png, "PNG")
                focused = dict(observation="A wrapped object.", subject_visible=identified)
                met = dict(aspect="elongated", observation="A long wrapped roll.")
                replies = [met if first_matched else missed,
                           focused if detached == 1 else met if second_matched else missed, checks, scarf]
                records = []
                with patch("bookworm_artwork.ask_model", side_effect=replies) as vision:
                    args = (png.getvalue(), "A wrapped parcel beside Bookworm.", "fixture")
                    if should_pass:
                        review_image(*args, record_check=records.append, grounded_scene=expected)
                    else:
                        with self.assertRaisesRegex(ArtworkRejected, "scene_mismatch"):
                            review_image(*args, record_check=records.append, grounded_scene=expected)
                request = vision.call_args_list[1].args[0]
                self.assertEqual(request["prompt"], "Object to inspect: parcel")
                with Image.open(BytesIO(base64.b64decode(request["images"][0]))) as view:
                    if detached == 1:
                        self.assertLess(view.width, overlay.width)
                        self.assertLess(view.height, overlay.height)
                        darkest, lightest = view.getextrema()
                        self.assertGreater(darkest, 0)
                        self.assertEqual(lightest, 255)
                        self.assertIn("subject_visible", request["format"]["required"])
                        self.assertNotIn("aspect", request["format"]["properties"])
                    else:
                        self.assertEqual(view.size, overlay.size)
                        self.assertNotIn("subject_visible", request["format"]["required"])
                self.assertEqual(records[1]["view"], "focused_crop" if detached == 1 else "full_scene")
                if not identified:
                    self.assertEqual(records[1]["requirements"][0]["status"], "unclear")
                if detached == 1:
                    self.assertAlmostEqual(records[1]["silhouette_ratio"], width / 32, places=2)

    def test_grounded_review_counts_human_faces_without_showing_the_expected_cast(self):
        expected = {"cast": ["human, pupil with round glasses", "human, pupil with freckles"],
                    "action": "reads a letter", "place": "classroom"}
        match = dict(defect="none", visible_count=1, observation="One Bookworm in a classroom.",
                     cast_matches=True, action_matches=True, setting_matches=True)
        png = make_sleep_overlay(vignette())
        for counts in ((2,), (0, 2), (1, 1), (None, None)):
            with self.subTest(counts=counts), patch("bookworm_artwork.ask_model") as vision:
                records = []
                charged = []

                def charge():
                    charged.append(True)
                    return True

                def local_review(request):
                    fields = request["format"]["properties"]
                    if "faces" in fields:
                        self.assertEqual(set(fields), {"faces"})
                        self.assertEqual(len(request["images"]), 1)
                        for description in expected["cast"]:
                            self.assertNotIn(description, request["system"] + request["prompt"])
                        count = next(face_counts)
                        if count is None:
                            return {"faces": [{"observation": "Visible facial features."}]}
                        return {"faces": [
                            *[{"kind": "human", "observation": f"Pupil {i}"} for i in range(count)],
                            {"kind": "creature", "observation": "Scarf-wearing caterpillar."},
                        ]}
                    if "cast_matches" in fields:
                        return match
                    self.assertEqual(len(request["images"]), 2)
                    return dict(defect="none", visible_count=2, observation="Two attached scarf ends.")

                face_counts = iter(counts)
                vision.side_effect = local_review
                args = (png, "Two pupils beside Bookworm", "fixture", charge, records.append)
                if counts[-1] == 2:
                    review_image(*args, grounded_scene=expected)
                else:
                    with self.assertRaisesRegex(ArtworkRejected, "scene_mismatch"):
                        review_image(*args, grounded_scene=expected)
                self.assertEqual([record["human_faces"] for record in records
                                  if record.get("stage") == "human_faces"], list(counts))
                self.assertEqual(len(charged), vision.call_count)

    def test_image_request_requires_budget_for_human_faces_and_prop_proportions(self):
        from bookworm_artwork import MAX_REVIEW_CHECKS

        jobs = Mock()
        jobs.artwork_checks.return_value = MAX_REVIEW_CHECKS - 4
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test"}):
            renderer = AdventureRenderer(jobs)
        expected = {"cast": ["human pupil"], "visual_requirements": [{"aspect": "elongated"}]}
        with patch("bookworm_artwork.image_request", side_effect=AssertionError("image request attempted")) as image_request:
            with self.assertRaisesRegex(RuntimeError, "too few local checks"):
                renderer.request_image(FEED["id"], "fixture", "A pupil reads a letter.", [], expected)
        jobs.stop_artwork.assert_called_once_with(FEED["id"], "review_check_limit")
        image_request.assert_not_called()
        jobs.reserve_image.assert_not_called()

    def test_paraphrase_cannot_drop_a_grounded_character(self):
        from bookworm_artwork import PlannerResponseError

        excerpt = "Mira lifted the lantern and set it on the windowsill."
        feed = dict(FEED, pages=[dict(spine=4, start=0, end=len(excerpt), text=excerpt)])
        profiles = {"figures": [
            dict(number=1, species="human", appearance="pupil with tied curls", evidence="Mira lifted the lantern")
        ]}
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"OPENAI_API_KEY": "local-test-placeholder"}):
            renderer = AdventureRenderer(FeedJobs(Path(folder) / "feeds.db"))
            with patch("bookworm_artwork.ask_model", side_effect=[profiles, {"direction": "A lantern by the window."}]):
                with self.assertRaisesRegex(PlannerResponseError, "omitted a numbered character"):
                    renderer.prepare_scene(feed, "", {"choice": {"cast": ["Mira"]}}, excerpt)

    def test_wrong_scene_falls_back_and_persists_the_new_grounded_review(self):
        from bookworm_planner import scene_brief

        text = "A beetle rolls a coin. A crow takes flight."
        span = dict(spine=4, start=0, end=len(text))
        feed = dict(FEED, pages=[dict(span, text=text)])
        scenes = [dict(cast=[cast], action=action, place="", props=[], role="watches beside the action",
                       evidence=f"{cast} {action}", spans=[span])
                  for cast, action in [("A beetle", "rolls a coin"), ("A crow", "takes flight")]]
        match = dict(defect="none", observation="The crow is in flight beside one Bookworm.", visible_count=1,
                     cast_matches=True, action_matches=True, setting_matches=True)
        mismatch = dict(match, observation="The worm is alone beside a plate.", cast_matches=False,
                        action_matches=False)
        response = {"data": [{"b64_json": base64.b64encode(vignette()).decode("ascii")}]}
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"OPENAI_API_KEY": "local-test-placeholder"}):
            db = Path(folder) / "feeds.db"
            jobs = FeedJobs(db)
            jobs.submit(feed)
            jobs.scene_plan(FEED["id"], {"choice": scenes[0], "brief": scene_brief(scenes[0]), "shortlist": scenes})
            renderer = AdventureRenderer(jobs)
            reports = [mismatch, mismatch, match, dict(defect="none", visible_count=2)]
            with patch("bookworm_artwork.ask_model", side_effect=reports) as vision, \
                 patch("bookworm_artwork.post_json", return_value=response) as send:
                artwork = jobs.render(FEED["id"], renderer)
            self.assertEqual(send.call_count, 2)
            self.assertIn("takes flight", send.call_args.args[1]["prompt"])
            self.assertEqual(jobs.attempted_scenes(FEED["id"])[0][2], "scene_mismatch")
            self.assertEqual(jobs.artwork_status(FEED["id"]), (200, artwork, None, 2))
            expected = json.loads(vision.call_args_list[2].args[0]["prompt"])["grounded_scene"]
            self.assertEqual(expected["cast"], ["A crow"])
            self.assertEqual(FeedJobs(db).image_output(FEED["id"])[2], expected)

    def test_long_meal_considers_every_position(self):
        from bookworm_planner import plan
        from copy import deepcopy
        for position in (0, 12, 24):
            feed = deepcopy(FEED)
            feed["pages"] = [dict(spine=i,start=0,end=0xffffffff,text="Rain fell. "*120) for i in range(25)]
            moment = "A giant arrived on a motorcycle."
            feed["pages"][position]["text"] += moment
            def extract(request):
                if moment not in request["prompt"]: return {"events":[]}
                index = int(next(line for line in request["prompt"].splitlines() if moment in line).partition(".")[0])
                return {"events":[dict(start=index,focus=index,end=index,cast=["giant"],
                                        action="arrived",props=["motorcycle"],place="")]}
            choice = plan(feed, "fixture", extract)["choice"]
            self.assertEqual(choice["spans"][0]["spine"], position)

    def test_planner_retries_truncated_json_for_only_the_affected_window(self):
        moment = "The keeper caught the lantern as it fell from the tower."
        feed = dict(FEED, pages=FEED["pages"] + [dict(spine=5, start=0, end=1, text=moment)])
        candidate = dict(start=1, focus=1, end=1, cast=["keeper"], action="caught", props=["lantern"], place="tower")
        replies = [
            response('{"events": []}'),
            response('{"events": [', "incomplete"),
            response(json.dumps({"events": [candidate]})),
        ]
        with TemporaryDirectory() as folder:
            jobs = FeedJobs(Path(folder) / "feeds.db")
            jobs.submit(feed)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}), patch("bookworm_artwork.post_json", side_effect=replies) as send:
                plan_scene(feed, [], "synthetic-model", jobs)
            record = jobs.scene_plan(feed["id"])

        self.assertEqual(record["choice"]["evidence"], moment)
        self.assertEqual([call.args[1]["input"][0]["content"][0]["text"] for call in send.call_args_list],
                         [f"1. {FEED['pages'][0]['text']}", f"1. {moment}", f"1. {moment}"])

    def test_planner_holds_meal_when_retry_cannot_cover_a_window(self):
        with TemporaryDirectory() as folder:
            jobs = FeedJobs(Path(folder) / "feeds.db")
            jobs.submit(FEED)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}), patch("bookworm_artwork.post_json", return_value=response('{"events": [')) as send:
                with self.assertRaises(PlannerUnavailable):
                    plan_scene(FEED, [], "synthetic-model", jobs)
            self.assertEqual(send.call_count, 2)
            self.assertIsNone(jobs.scene_plan(FEED["id"]))

    def test_confirmed_scarf_defect_keeps_art_off_the_reader_and_reuses_one_request(self):
        with TemporaryDirectory() as folder:
            db = Path(folder) / "feeds.db"
            jobs = FeedJobs(db)
            jobs.submit(FEED)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "local-test-placeholder"}):
                renderer = AdventureRenderer(jobs, reviewer="local-vision-test")
            reports = iter([
                {"defect": "none", "visible_count": 1, "observation": "A worm rides a coin.",
                 "cast_matches": True, "action_matches": True, "setting_matches": True},
                {"defect": "none", "visible_count": 3},
                {"defect": "none", "visible_count": 3},
            ])

            def service(url, payload, **kwargs):
                if url == IMAGE_URL:
                    return {"data": [{"b64_json": base64.b64encode(vignette()).decode("ascii")}]}
                self.assertEqual(payload["model"], "local-vision-test")
                self.assertEqual(sum(part["type"] == "input_image" for part in payload["input"][0]["content"]), 2)
                return response(json.dumps(next(reports)))

            scene = "A cheerful bookworm rides on a rolling coin."
            with patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}), \
                 patch("bookworm_artwork.plan_scene", return_value=scene) as pick, \
                 patch("bookworm_artwork.post_json", side_effect=service) as send:
                with self.assertRaisesRegex(ArtworkRejected, "extra_scarf_ends"):
                    jobs.render(FEED["id"], renderer)
                reopened = FeedJobs(db)
                self.assertEqual(reopened.result(FEED["id"]), (204, None))
                self.assertEqual(reopened.pending(skip_unresolved_attempts=True), [])
                with self.assertRaises(ImageAlreadyRequested):
                    reopened.render(FEED["id"], renderer)
                pick.assert_called_once()
                self.assertEqual([call.args[0] for call in send.call_args_list].count(IMAGE_URL), 1)

    def test_review_rejects_confirmed_adaptation_likeness(self):
        report = {"defect": "adaptation_likeness", "visible_count": 1, "observation": "Distinctive screen costume"}
        with patch("bookworm_artwork.ask_model", return_value=report) as ask:
            with self.assertRaisesRegex(ArtworkRejected, "adaptation_likeness"):
                review_image(make_sleep_overlay(vignette()), "A girl passes the worm a coin.", "local-vision-test")
            self.assertEqual(ask.call_count, 2)
            self.assertIn("adaptation_likeness", ask.call_args.args[0]["format"]["properties"]["defect"]["enum"])

    def test_review_holds_distracting_character_detail_only_when_confirmed(self):
        defect = "distracting_character_detail"
        flagged = {"defect": defect, "visible_count": 1, "observation": "Dark nose blotch draws the eye from her gaze"}
        clear = {"defect": "none", "visible_count": 1, "observation": "Small scattered freckles"}
        png = make_sleep_overlay(vignette())
        scene = "A freckled pupil glances at Bookworm while passing him a coin."

        with patch("bookworm_artwork.ask_model", side_effect=[flagged, flagged]) as ask:
            with self.assertRaisesRegex(ArtworkRejected, defect):
                review_image(png, scene, "local-vision-test")
            first, confirmation = (call.args[0] for call in ask.call_args_list)
            self.assertIn(defect, first["format"]["properties"]["defect"]["enum"])
            self.assertEqual(confirmation["format"]["properties"]["defect"]["enum"], ["none", defect])
            self.assertIn("Preserve normal freckles", confirmation["system"])

        scarf = {"defect": "none", "visible_count": 2, "observation": "Two scarf ends"}
        with patch("bookworm_artwork.ask_model", side_effect=[flagged, clear, scarf]) as ask:
            review_image(png, scene, "local-vision-test")
            self.assertEqual(ask.call_count, 3)

    def test_sleep_art_is_centered_at_reader_size_and_has_an_opaque_subject(self):
        with Image.open(BytesIO(make_sleep_overlay(vignette()))) as image:
            self.assertEqual((image.mode, image.size), ("LA", (480, 800)))
            alpha = image.getchannel("A")
            self.assertEqual({value for value, count in enumerate(alpha.histogram()) if count}, {0, 255})
            box = alpha.getbbox()
            self.assertAlmostEqual((box[0] + box[2]) / 2, 240, delta=1)
            self.assertAlmostEqual((box[1] + box[3]) / 2, 400, delta=1)

    def test_review_holds_a_moved_mirrored_segmented_limb_even_if_the_model_misses_it(self):
        def overlay(subject):
            image = Image.new("LA", (480, 800))
            image.paste(subject, (145, 290))
            output = BytesIO()
            image.save(output, "PNG")
            return output.getvalue()

        subject = Image.new("LA", (160, 180), (235, 255))
        subject.paste((30, 255), (24, 46, 118, 116))
        with patch("bookworm_artwork.ask_model", return_value={"defect": "none", "visible_count": 1}) as ask:
            review_image(overlay(subject), "A bookworm opens an observatory.", "local-vision-test")
            self.assertEqual(ask.call_count, 2)
            with Image.open(Path(__file__).with_name("bookworm-branch-pattern.png")) as pattern:
                limb = ImageOps.mirror(pattern.resize((16, 48), Image.Resampling.LANCZOS))
                subject.paste(limb, (73, 88), limb.getchannel("A"))
            with self.assertRaisesRegex(ArtworkRejected, "extra_appendage"):
                review_image(overlay(subject), "A bookworm opens an observatory.", "local-vision-test")
            self.assertEqual(ask.call_count, 2)

    def test_review_counter_survives_restart(self):
        with TemporaryDirectory() as folder:
            db = Path(folder) / "feeds.db"
            jobs = FeedJobs(db)
            job = FEED["id"]
            jobs.submit(FEED)
            jobs.reserve_image(job, "Bookworm rides a rolling coin.")
            for _ in range(10):
                self.assertTrue(jobs.record_artwork_check(job, 10))
            self.assertFalse(FeedJobs(db).record_artwork_check(job, 10))


if __name__ == "__main__":
    unittest.main()
