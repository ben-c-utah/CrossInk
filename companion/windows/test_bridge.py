import concurrent.futures
from contextlib import closing
from email.message import Message
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import ssl
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from PIL import Image

from bookworm_artwork import AdventureRenderer, ArtworkRejected, IMAGE_URL
from bookworm_feed import FeedJobs, artwork_checksum
from bridge import Server, main, tls_context
from bridge_state import Conversation
from pairing import pairing
from pc_firmware import FirmwareSlot


class BridgeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        folder, self.reader, self.phone = pairing("127.0.0.1", root)
        self.assertEqual((folder, self.reader, self.phone), pairing("127.0.0.1", root))
        self.now = 0
        self.sent = []
        self.finished = threading.Event()

        def reply(transcript, *, accepted_at, on_text):
            self.assertEqual(accepted_at, self.now)
            self.sent.append(transcript)
            self.finished.wait(3)
            return "Here's the response. " * 100

        self.session = Conversation("One 😊 reply", reply, lambda: self.now)
        self.server = Server(("127.0.0.1", 0), tls_context(folder), self.session, self.reader, self.phone)
        self.cert = (folder / "codex-reader.cfg").read_text().split("\n", 2)[2]
        self.context = ssl.create_default_context(cadata=self.cert)
        self.listener = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.listener.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.finished.set()
        self.server.shutdown()
        self.server.server_close()
        self.listener.join()

    def request(self, path, token, data=None, content_type="application/json"):
        connection = http.client.HTTPSConnection("127.0.0.1", self.server.server_port, context=self.context, timeout=3)
        try:
            connection.request("POST" if data is not None else "GET", path,
                               json.dumps(data) if isinstance(data, dict) else data,
                               {"Authorization": "Bearer " + token, "Content-Type": content_type})
            response = connection.getresponse()
            body = response.read()
            if response.status == 204:
                self.assertIsNone(response.headers.get("Content-Length"))
                self.assertEqual(body, b"")
                return response.status, None
            if response.headers.get_content_type() == "image/png":
                return response.status, body
            return response.status, json.loads(body)
        finally:
            connection.close()

    def action(self, state, action):
        return self.request("/reader/action", self.reader, {"revision": state["revision"], "action": action})

    def test_bookworm_capture_only_saves_meals_without_starting_artwork_worker(self):
        from test_bookworm_artwork import FEED

        with tempfile.TemporaryDirectory() as folder, \
             patch.object(sys, "argv", ["bridge.py", "--host", "127.0.0.1", "--bookworm-capture-only"]), \
             patch("bridge.pairing", return_value=(Path(folder), self.reader, self.phone)), \
             patch("bridge.tls_context"), patch("bridge.Server") as server_factory, \
             patch("bridge.threading.Thread") as worker:
            main()
            server = server_factory.return_value.__enter__.return_value
            server.serve_forever.assert_called_once()
            worker.assert_not_called()
            self.assertEqual(server.feed_jobs.submit(FEED)["status"], "pending")
            self.assertEqual(server.feed_jobs.artwork_status(FEED["id"]), (202, None, None, 0))

    def test_bookworm_policy_rejection_reaches_reader_after_restart(self):
        from test_bookworm_artwork import FEED

        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "feeds.db"
            jobs = self.server.feed_jobs = FeedJobs(db)
            endpoint = "/reader/bookworm"
            self.assertEqual(self.request(endpoint, self.reader, FEED)[0], 202)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "local-test-placeholder"}):
                renderer = AdventureRenderer(jobs)
            headers = Message()
            headers["x-request-id"] = "req_test"
            response = HTTPError(IMAGE_URL, 400, "Bad Request", headers, BytesIO(json.dumps({
                "error": {"code": "moderation_blocked", "moderation_details": {
                    "moderation_stage": "output", "categories": ["other"]
                }}
            }).encode()))
            with patch("bookworm_artwork.plan_scene", return_value="A worm catches a rolling coin."), \
                 patch("bookworm_artwork.post_json", side_effect=response) as send:
                with self.assertRaisesRegex(ArtworkRejected, "moderation_blocked"):
                    jobs.render(FEED["id"], renderer)
            send.assert_called_once()
            self.server.feed_jobs = FeedJobs(db)
            self.assertEqual(self.server.feed_jobs.pending(skip_unresolved_attempts=True), [])
            with closing(http.client.HTTPSConnection("127.0.0.1", self.server.server_port,
                                                      context=self.context, timeout=3)) as connection:
                connection.request("GET", f"{endpoint}?id={FEED['id']}",
                                   headers={"Authorization": "Bearer " + self.reader})
                reply = connection.getresponse()
                self.assertEqual(reply.status, 204)
                self.assertEqual(reply.getheader("X-Bookworm-Hold"), "moderation_blocked")
                self.assertEqual(reply.getheader("X-Bookworm-Attempt"), "1")
                self.assertEqual(reply.read(), b"")

    def test_bookworm_limits_distinct_scenes_and_reports_progress_after_restart(self):
        host = "127.0.0.1"
        endpoint = "/reader/bookworm"
        job = "1" * 32
        feed = {"id": job, "book": "2" * 32, "pages": [
            {"spine": 4, "start": 0, "end": 150,
             "text": "Mira lifts the lantern. A beetle rolls a coin. A crow takes flight. Nia opens the gate."}
        ]}
        span = {"spine": 4, "start": 0, "end": 150}
        events = [
            {"cast": [actor], "action": action, "props": [], "place": "", "role": "looks on quietly",
             "spans": [span], "evidence": f"{actor} {action}"}
            for actor, action in [("Mira", "lifts the lantern"), ("A beetle", "rolls a coin"),
                                  ("A crow", "takes flight"), ("Nia", "opens the gate")]
        ]
        with tempfile.TemporaryDirectory() as folder:
            from bookworm_artwork import distinct_scene_candidates
            from bookworm_planner import scene_brief

            db = Path(folder) / "feeds.db"
            jobs = self.server.feed_jobs = FeedJobs(db)
            self.assertEqual(self.request(endpoint, self.reader, feed)[0], 202)
            record = {"choice": events[0], "brief": scene_brief(events[0]),
                      "shortlist": [*events[:1], dict(events[0], role="waves"), *events[1:]]}
            jobs.scene_plan(job, record)
            first_key, _ = next(distinct_scene_candidates(record))
            jobs.reserve_image(job, "Original scene direction", first_key)
            jobs.reject_scene(job, "moderation_blocked")
            jobs = self.server.feed_jobs = FeedJobs(db)
            self.assertEqual(jobs.pending(skip_unresolved_attempts=True), [job])
            with patch.dict(os.environ, {"OPENAI_API_KEY": "local-test-placeholder"}):
                renderer = AdventureRenderer(jobs)
            submitted = []

            def stop_scene(url, payload, **kwargs):
                self.assertEqual(url, IMAGE_URL)
                with closing(http.client.HTTPSConnection(host, self.server.server_port,
                                                         context=self.context, timeout=3)) as connection:
                    connection.request("GET", f"{endpoint}?id={job}",
                                       headers={"Authorization": "Bearer " + self.reader})
                    reply = connection.getresponse()
                    self.assertEqual(reply.status, 202)
                    self.assertEqual(reply.getheader("X-Bookworm-Attempt"), str(len(submitted) + 2))
                submitted.append(payload["prompt"])
                raise HTTPError(url, 400, "Bad Request", Message(),
                                BytesIO(b'{"error":{"code":"moderation_blocked"}}'))

            with patch("bookworm_artwork.post_json", side_effect=stop_scene):
                with self.assertRaisesRegex(ArtworkRejected, "moderation_blocked"):
                    jobs.render(job, renderer)
            self.assertEqual(len(submitted), 2)
            self.assertIn("rolls a coin", submitted[0])
            self.assertIn("takes flight", submitted[1])
            jobs = FeedJobs(db)
            self.assertEqual(jobs.artwork_status(job), (204, None, "moderation_blocked", 3))
            self.assertEqual(jobs.pending(skip_unresolved_attempts=True), [])

    def test_bookworm_retry_keeps_one_job_and_one_artwork(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "feeds.db"
            self.server.feed_jobs = FeedJobs(db)
            endpoint = "/reader/bookworm"
            job = "1" * 32
            feed = {"id": job, "book": "2" * 32, "pages": [
                {"spine": 3, "start": 100, "end": 200, "text": "A fiery coach lifted off."}
            ]}
            self.assertEqual(self.request(endpoint, self.phone, feed)[0], 401)
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                statuses = list(pool.map(lambda _: self.request(endpoint, self.reader, feed)[0], range(2)))
            self.assertEqual(statuses, [202, 202])

            device_type = "application/vnd.crossink.bookworm-feed"
            excerpt = feed["pages"][0]["text"].encode("utf-8")
            saved = b"BWF1" + bytes.fromhex(job) + struct.pack("<IIII", 3, 100, 200, len(excerpt)) + excerpt
            device_endpoint = f"{endpoint}?book={feed['book']}"
            self.assertEqual(self.request(device_endpoint, self.reader, saved[:-1], device_type)[0], 400)
            self.assertEqual(self.request(device_endpoint, self.reader, saved, device_type)[0], 202)

            # Reopening storage models a bridge restart while a device is offline.
            self.server.feed_jobs = FeedJobs(db)
            self.assertEqual(self.server.feed_jobs.pending(), [job])
            self.assertEqual(self.request(f"{endpoint}?id={job}", self.reader)[0], 202)
            resized_page = {"spine": 3, "start": 150, "end": 250, "text": "Same ride after changing font size."}
            self.assertEqual(self.request(endpoint, self.reader, dict(feed, id="3" * 32, pages=[resized_page]))[0], 409)
            self.assertEqual(self.request(endpoint, self.reader, dict(feed, pages=[resized_page]))[0], 409)

            output = BytesIO()
            blank = Image.new("LA", (480, 800))
            blank.save(output, format="PNG")
            with self.assertRaises(ValueError):
                self.server.feed_jobs.render(job, lambda *_: output.getvalue())
            self.assertEqual(self.request(f"{endpoint}?id={job}", self.reader)[0], 202)
            output = BytesIO()
            blank.paste((0, 255), (210, 350, 270, 450))
            blank.save(output, format="PNG")
            renderer = Mock(return_value=output.getvalue())
            self.server.feed_jobs.render(job, renderer)
            self.server.feed_jobs.render(job, renderer)
            renderer.assert_called_once_with(feed, "")
            self.assertEqual(self.request(endpoint, self.reader, feed)[0], 200)
            self.assertEqual(self.request(f"{endpoint}?id={job}", self.reader), (200, output.getvalue()))

            next_job = {"id": "6" * 32, "book": feed["book"], "pages": [
                {"spine": 2, "start": 50, "end": 100, "text": "Earlier passage, read out of order."}
            ]}
            other_book = dict(feed, id="7" * 32, book="8" * 32)
            self.assertEqual(self.request(endpoint, self.reader, next_job)[0], 202)
            self.assertEqual(self.request(endpoint, self.reader, other_book)[0], 202)
            before_known_scene = Mock(return_value=output.getvalue())
            self.server.feed_jobs.render(next_job["id"], before_known_scene)
            before_known_scene.assert_called_once_with(next_job, "")
            self.server.feed_jobs.reserve_image(other_book["id"], "A worm rides a flying coach.")
            self.server.feed_jobs.reject_artwork(other_book["id"], "extra_scarf_ends")
            self.server.feed_jobs = FeedJobs(db)
            self.assertEqual(self.request(f"{endpoint}?id={other_book['id']}", self.reader), (204, None))
            self.assertEqual(self.server.feed_jobs.pending(), [])
            # The reader has already archived this job after seeing 204. A
            # recheck uses the original GET with its durable job ID, no POST.
            from test_bookworm_artwork import vignette
            jobs = self.server.feed_jobs
            jobs.save_image_output(other_book["id"], vignette())
            with self.assertRaisesRegex(ValueError, "book-only artwork review"):
                jobs.recover(other_book["id"], "accept")
            approved = jobs.recover(other_book["id"], "accept", book_only_reviewed=True)
            self.server.feed_jobs = FeedJobs(db)
            self.assertEqual(self.request(f"{endpoint}?id={other_book['id']}", self.reader), (200, approved))
            self.assertEqual(self.server.feed_jobs.pending(), [])

    def test_bookworm_accepts_whitespace_only_ranges_in_saved_meals(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "feeds.db"
            self.server.feed_jobs = FeedJobs(db)
            book = "2" * 32
            job = "1" * 32
            blank_job = "3" * 32
            endpoint = "/reader/bookworm"
            device_endpoint = f"{endpoint}?book={book}"
            device_type = "application/vnd.crossink.bookworm-feed"
            whitespace = " \n\u00a0".encode()
            excerpt = b"A candle flickered in the window."
            end_of_chapter = struct.pack("<IIII", 1, 259, 0xFFFFFFFF, len(whitespace)) + whitespace
            next_page = struct.pack("<IIII", 2, 0, 30, len(excerpt)) + excerpt
            saved = b"BWF1" + bytes.fromhex(job) + end_of_chapter + next_page
            blank = b"BWF1" + bytes.fromhex(blank_job) + struct.pack("<IIII", 2, 30, 60, len(whitespace)) + whitespace

            self.assertEqual(self.request(device_endpoint, self.reader, saved, device_type)[0], 202)
            self.assertEqual(self.request(device_endpoint, self.reader, saved, device_type)[0], 202)
            self.assertEqual(self.request(device_endpoint, self.reader, blank, device_type)[0], 202)
            self.server.feed_jobs = FeedJobs(db)
            self.assertEqual(self.server.feed_jobs.pending(), [job])
            self.assertEqual(self.request(f"{endpoint}?id={blank_job}", self.reader), (204, None))
            overlap = b"BWF1" + bytes.fromhex("4" * 32) + end_of_chapter
            self.assertEqual(self.request(device_endpoint, self.reader, overlap, device_type)[0], 409)

            renderer = Mock(return_value=b"invalid PNG")
            with self.assertRaises(OSError):
                self.server.feed_jobs.render(job, renderer)
            renderer.assert_called_once_with({"id": job, "book": book, "pages": [
                {"spine": 2, "start": 0, "end": 30, "text": excerpt.decode()}
            ]}, "")

    def test_arrival_and_quiet_meals_through_device_protocol(self):
        from bookworm_artwork import plan_scene
        from unittest.mock import patch

        controls = [
            ("A giant steered a motorcycle into the courtyard.", "steered a motorcycle"),
            ("Mira slipped a letter under the teacup.", "under the teacup"),
        ]
        with tempfile.TemporaryDirectory() as folder:
            jobs = self.server.feed_jobs = FeedJobs(Path(folder) / "queue.db")
            for n, (excerpt, evidence) in enumerate(controls, 1):
                book, job = f"{n:032x}", f"{n+2:032x}"
                records = [(1, 0, 1, b" "), (3, 0, 0xffffffff, excerpt.encode())]
                body = b"BWF1" + bytes.fromhex(job) + b"".join(
                    struct.pack("<IIII", spine, start, end, len(text)) + text
                    for spine, start, end, text in records)
                status, _ = self.request(f"/reader/bookworm?book={book}", self.reader, body,
                                         "application/vnd.crossink.bookworm-feed")
                self.assertEqual(status, 202)
                candidate = dict(start=1, focus=1, end=1, cast=["giant" if n==1 else "Mira"],
                                 props=["motorcycle" if n==1 else "letter"], action=evidence, place="")
                def render(feed, earlier):
                    self.assertEqual(earlier, "")
                    with patch("bookworm_artwork.ask_model", return_value={"events": [candidate]}):
                        brief = plan_scene(feed, earlier, "fixture")
                        self.assertIn(evidence, brief)
                        self.assertIn("Bookworm watches from the side", brief)
                    out = BytesIO()
                    Image.new("LA", (480, 800), (0, 255)).save(out, "PNG")
                    return out.getvalue()
                image = jobs.render(job, render)
                self.assertEqual(self.request(f"/reader/bookworm?id={job}", self.reader), (200, image))

    def test_paired_reader_gets_only_the_exact_staged_x4_pro_build(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            self.server.conversation = None  # the Bookworm-only server also serves firmware
            self.server.firmware_slot = FirmwareSlot(directory)

            def get(token):
                with closing(http.client.HTTPSConnection(
                    "127.0.0.1", self.server.server_port, context=self.context, timeout=5
                )) as connection:
                    connection.request("GET", "/reader/firmware", headers={"Authorization": "Bearer " + token})
                    response = connection.getresponse()
                    return response.status, dict(response.getheaders()), response.read()

            def candidate(name, board, tail):
                data = bytearray(4096)
                data[0] = 0xe9
                data[12] = 0x09
                marker = b"CROSSPOINT-BOARD-V1:" + board + b";"
                data[256:256 + len(marker)] = marker
                data[-1] = tail
                path = directory / name
                path.write_bytes(data)
                return path, bytes(data)

            self.assertEqual(get(self.reader)[0], 404)
            first, _ = candidate("first.bin", b"x4pro", 1)
            second, exact = candidate("selected.bin", b"x4pro", 2)
            wrong, _ = candidate("sticky.bin", b"sticky", 3)
            self.server.firmware_slot.stage(first)
            name, digest, size = self.server.firmware_slot.stage(second)
            second.write_bytes(b"build path reused after staging")
            with self.assertRaises(ValueError):
                self.server.firmware_slot.stage(wrong)
            self.assertEqual(get(self.phone)[0], 401)
            status, headers, body = get(self.reader)
            self.assertEqual((status, body), (200, exact))
            self.assertEqual(headers["X-Firmware-Name"], name)
            self.assertEqual(headers["X-Firmware-SHA256"], digest)
            self.assertEqual(int(headers["Content-Length"]), size)

    def test_bookworm_fixture_supplies_art_and_checksum_to_reader(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            self.server.feed_jobs = FeedJobs(directory / "feeds.db")
            artwork = directory / "approved.png"
            image = Image.new("LA", (480, 800))
            image.paste((0, 255), (200, 330, 280, 470))
            image.save(artwork)
            self.server.conversation = None
            self.server.bookworm_test_artwork = artwork
            book = "9" * 32
            job = "a" * 32
            raw = b"BWF1" + bytes.fromhex(job) + struct.pack("<IIII", 3, 100, 106, 6) + b"Riding"
            endpoint = "/reader/bookworm"
            self.assertEqual(self.request("/reader/state", self.reader)[0], 404)
            self.assertEqual(self.request(f"{endpoint}?id={job}", self.reader)[0], 404)
            self.assertEqual(self.request(f"{endpoint}?book={book}", self.reader, raw,
                                          "application/vnd.crossink.bookworm-feed")[0], 200)
            connection = http.client.HTTPSConnection("127.0.0.1", self.server.server_port,
                                                     context=self.context, timeout=3)
            try:
                connection.request("GET", f"{endpoint}?id={job}", headers={"Authorization": "Bearer " + self.reader})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("X-Bookworm-SHA256"), artwork_checksum(artwork.read_bytes()))
                self.assertEqual(response.read(), artwork.read_bytes())
            finally:
                connection.close()
            second = b"BWF1" + bytes.fromhex("b" * 32) + struct.pack("<IIII", 3, 106, 112, 6) + b"Rested"
            self.assertEqual(self.request(f"{endpoint}?book={book}", self.reader, second,
                                          "application/vnd.crossink.bookworm-feed")[0], 202)

    def catalog(self, query):
        status, result = self.request("/reader/catalog", self.reader, query)
        deadline = time.monotonic() + 3
        follow_up = {key: value for key, value in query.items() if key != "refresh"}
        while status == 200 and result["catalogStatus"] == "refreshing" and time.monotonic() < deadline:
            time.sleep(0.01)
            status, result = self.request("/reader/catalog", self.reader, follow_up)
        self.assertEqual(status, 200)
        self.assertNotEqual(result["catalogStatus"], "refreshing")
        return result

    def test_voice_round_trip(self):
        status, state = self.request("/reader/state?offset=4&limit=1", self.reader)
        self.assertEqual((status, state["text"]), (200, "😊"))
        _, listening = self.action(state, "record")
        self.assertEqual(self.request("/phone/state", self.phone)[1], listening)
        status, review = self.request("/phone/result", self.phone, {"revision": listening["revision"], "text": "Hello"})
        self.assertEqual((status, review["phase"], self.sent), (200, "review", []))
        self.assertEqual(self.request("/reader/state", self.reader)[1]["text"], "Hello")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.action(review, "send")[0], range(2)))
        self.assertEqual(sorted(results), [200, 409])
        self.finished.set()
        self.session.worker.join(3)
        _, final = self.request("/reader/state?offset=1000&limit=40", self.reader)
        self.assertEqual(self.sent, ["Hello"])
        self.assertEqual((final["phase"], final["text"]), ("idle", ("Here's the response. " * 100)[1000:1040]))

    def test_chat_keeps_messages_in_place_as_draft_is_sent(self):
        _, start = self.request("/reader/chat?offset=-1&limit=768", self.reader)
        self.assertEqual(start["parts"], [["codex", "One 😊 reply"]])
        _, listening = self.action(start, "record")
        self.request("/phone/result", self.phone, {"revision": listening["revision"], "text": "Hello\nagain"})
        _, review = self.request("/reader/chat?offset=-1&limit=768", self.reader)
        self.assertEqual(review["parts"][-1], ["draft", "Hello\nagain"])
        self.assertEqual(review["draft"], "Hello again")
        self.assertEqual(self.action(review, "send")[0], 200)
        _, pending = self.request("/reader/chat?offset=-1&limit=768", self.reader)
        self.assertEqual(pending["parts"], [start["parts"][0], ["you", "Hello\nagain"]])
        self.assertEqual(pending["phase"], "running")
        self.finished.set()
        self.session.worker.join(3)
        _, older = self.request("/reader/chat?offset=4&limit=1", self.reader)
        _, latest = self.request("/reader/chat?offset=-1&limit=768", self.reader)
        self.assertEqual(older["parts"], [["codex", "😊"]])
        self.assertEqual(latest["parts"][0][0], "codex")
        self.assertEqual(latest["offset"], latest["total"] - 768)
        self.assertEqual(self.request("/reader/chat", self.phone)[0], 401)

    def test_picker_stop_and_stream(self):
        self.server.catalog = [{"id": str(i), "title": f"Chat {i}", "project": "Project"} for i in range(8)]
        self.server.select_chat = lambda thread_id: (f"Opening {thread_id}", ())
        self.assertEqual(self.request("/reader/threads?offset=6", self.reader)[1]["rows"][0]["id"], "6")
        self.assertEqual(self.request("/reader/threads", self.phone)[0], 401)
        status, selected = self.request("/reader/select", self.reader, {"id": "6"})
        self.assertEqual(status, 200)
        self.assertEqual(self.request("/reader/threads", self.reader)[1]["rows"][0]["id"], "6")
        _, recording = self.action(selected, "record")
        request = {"revision": recording["revision"]}
        self.assertTrue(self.request("/phone/ready", self.phone, request)[1]["microphoneReady"])
        _, stopping = self.action(recording, "stop")
        self.assertEqual(stopping["phase"], "transcribing")
        self.assertEqual(stopping["revision"], recording["revision"])
        self.assertEqual(self.request("/reader/select", self.reader, {"id": "5"})[0], 409)
        _, review = self.request("/phone/result", self.phone, {**request, "text": "Test draft"})
        streamed = threading.Event()

        def generate(text, *, accepted_at, on_text):
            on_text("item", "First chunk")
            streamed.set()
            self.finished.wait(3)
            return "First chunk and the rest"

        self.session.send_turn = generate
        self.assertEqual(self.action(review, "send")[0], 200)
        self.assertTrue(streamed.wait(1))
        _, partial = self.request("/reader/chat?offset=-1", self.reader)
        self.assertEqual(partial["phase"], "running")
        self.assertEqual(partial["parts"][-2:], [["you", "Test draft"], ["codex", "First chunk"]])
        self.assertEqual(self.request("/reader/select", self.reader, {"id": "5"})[0], 409)
        self.finished.set()
        self.session.worker.join(3)
        _, final = self.request("/reader/chat?offset=-1", self.reader)
        self.assertEqual(final["parts"][-1], ["codex", "First chunk and the rest"])
        self.assertEqual(self.request("/reader/select", self.reader, {"id": "5"})[0], 200)
        _, next_chat = self.request("/reader/chat?offset=-1", self.reader)
        self.assertEqual(next_chat["parts"], [["codex", "Opening 5"]])

    def test_catalog_groups_and_refreshes_projects_by_latest_chat(self):
        rows = [
            {"id": "a", "title": "First catalog chat", "cwd": r"C:\Projects\CrossInk", "updated_at": 10},
            {"id": "b", "title": "Other project", "cwd": r"C:\Projects\Other", "updated_at": 30},
            {"id": "c", "title": "Latest catalog chat", "cwd": "c:/projects/CrossInk", "updated_at": 20},
            {"id": "d", "title": "Different CrossInk", "cwd": r"C:\Archive\CrossInk", "updated_at": 15},
        ]
        self.server.list_threads = Mock(return_value=rows)
        load = {"offset": 0, "refresh": True}
        self.assertEqual(self.request("/reader/catalog", self.phone, load)[0], 401)
        self.server.list_threads.assert_not_called()
        projects = self.catalog(load)
        self.assertEqual([row["title"] for row in projects["rows"]],
                         ["Other", "CrossInk (projects)", "CrossInk (Archive)"])
        project = projects["rows"][1]["id"]
        status, chats = self.request("/reader/catalog", self.reader, {"offset": 0, "project": project})
        self.assertEqual((status, [row["id"] for row in chats["rows"]]), (200, ["c", "a"]))
        self.server.list_threads.assert_called_once()

        ready = threading.Event()

        def slow_refresh():
            if not ready.wait(3):
                raise RuntimeError("Test refresh did not release")
            return rows

        self.server.list_threads.side_effect = slow_refresh
        rows[0]["updated_at"] = 40
        try:
            status, updating = self.request("/reader/catalog", self.reader, {**load, "project": project})
            self.assertEqual((status, updating["catalogStatus"], [row["id"] for row in updating["rows"]]),
                             (200, "refreshing", ["c", "a"]))
            self.assertEqual(self.request("/reader/catalog", self.reader, load)[1]["rows"], projects["rows"])
        finally:
            ready.set()
        chats = self.catalog({"offset": 0, "project": project})
        self.assertEqual([row["id"] for row in chats["rows"]], ["a", "c"])
        _, projects = self.request("/reader/catalog", self.reader, {"offset": 0})
        self.assertEqual(projects["rows"][0]["id"], project)
        self.assertEqual(self.server.list_threads.call_count, 2)

        self.server.list_threads.side_effect = RuntimeError("Catalog fetch unavailable")
        failed = self.catalog(load)
        self.assertEqual((failed["catalogStatus"], failed["rows"]), ("failed", projects["rows"]))

    def test_catalog_searches_full_titles_and_pages_eight_rows(self):
        rows = [{"id": str(i), "title": "Long title " * 6 + "über", "cwd": r"C:\Projects\CrossInk",
                 "updated_at": i} for i in range(10)]
        self.server.list_threads = Mock(return_value=rows)
        search = {"offset": 0, "query": "ÜBER crossink"}
        results = self.catalog({**search, "refresh": True})
        self.assertEqual((results["total"], [row["id"] for row in results["rows"]]),
                         (10, list(map(str, range(9, 1, -1)))))
        _, page = self.request("/reader/catalog", self.reader, {**search, "offset": 8})
        self.assertEqual([row["id"] for row in page["rows"]], ["1", "0"])
        self.assertEqual(len(self.request("/reader/threads", self.reader)[1]["rows"]), 6)
        self.assertEqual(self.request("/reader/catalog", self.reader, {**search, "offset": 6})[0], 400)
        self.server.list_threads.return_value = rows[:3]
        page = self.catalog({**search, "offset": 8, "refresh": True})
        self.assertEqual((page["offset"], page["total"], [row["id"] for row in page["rows"]]),
                         (0, 3, ["2", "1", "0"]))

    def test_discard_timeout_and_credentials(self):
        for path, token in (("/reader/state", self.phone), ("/phone/state", self.reader), ("/phone/state", "invalid")):
            self.assertEqual(self.request(path, token)[0], 401)
        _, start = self.request("/reader/state", self.reader)
        _, first = self.action(start, "record")
        _, previous = self.action(first, "discard")
        _, second = self.action(previous, "record")
        self.assertEqual(self.request("/phone/result", self.phone, {"revision": first["revision"], "text": "late"})[0], 409)
        self.now = 76
        status, expired = self.request("/reader/state", self.reader)
        self.assertEqual((status, expired["phase"]), (200, "error"))
        self.assertEqual(self.request("/phone/result", self.phone, {"revision": second["revision"], "text": "late"})[0], 409)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.request("/reader/state?offset=-1", self.reader)[0], 400)
        self.assertEqual(self.request("/reader/state?limit=1025", self.reader)[0], 400)


if __name__ == "__main__":
    unittest.main()
