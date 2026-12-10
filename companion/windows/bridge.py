"""CrossInk personal Codex bridge. Run on the Windows PC hosting the chat."""
import argparse
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import sqlite3
import ssl
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit

from bookworm_feed import FeedConflict, FeedJobs, artwork_checksum, decode_device_feed, run_artwork_renderer, work
from bridge_state import Conflict, Conversation
from pairing import PORT, default_host, local_ip, pairing
from pc_firmware import FirmwareSlot


PAGE_SIZE = 8
LEGACY_PAGE_SIZE = 6
SEARCH_BYTES = 96
FIRMWARE_CHUNK_BYTES = 16 * 1024
FIRMWARE_IDLE_TIMEOUT = 15


def picker_row(row):
    return {"id": row["id"], "title": row["title"][:54], "project": row["project"][:26]}


class Server(ThreadingHTTPServer):
    def __init__(self, address, context, conversation, reader, phone):
        self.context = context
        self.conversation = conversation
        self.tokens = {"reader": reader, "phone": phone}
        self.capacity = threading.BoundedSemaphore(12)
        self.catalog = None
        self.list_threads = None
        self.catalog_lock = threading.Lock()
        self.catalog_status = "ready"
        self.select_chat = None
        self.feed_jobs = None
        self.firmware_slot = None
        self.bookworm_test_artwork = None
        self.bookworm_work_available = None
        self.bookworm_retry_seconds = 0
        self.bookworm_test_job = None
        self.bookworm_test_lock = threading.Lock()
        super().__init__(address, Handler)

    def refresh_catalog(self):
        with self.catalog_lock:
            if self.catalog_status == "refreshing":
                return
            self.catalog_status = "refreshing"
        try:
            threading.Thread(target=self._load_catalog, daemon=True).start()
        except RuntimeError:
            with self.catalog_lock:
                self.catalog_status = "failed"
            raise

    def _load_catalog(self):
        try:
            rows = []
            for thread in self.list_threads():
                cwd = thread["cwd"]
                is_posix = cwd.startswith("/") and not cwd.startswith("//")
                path = PurePosixPath(cwd) if is_posix else PureWindowsPath(cwd)
                key = str(path) if is_posix else str(path).casefold()
                rows.append({
                    "id": thread["id"],
                    "title": " ".join(thread["title"].replace("\x00", " ").split()) or thread["id"],
                    "project": (path.name or path.anchor).replace("\x00", ""),
                    "parent": (path.parent.name or path.parent.anchor).replace("\x00", ""),
                    "project_id": sha256(key.encode("utf-8")).hexdigest()[:32],
                    "updated_at": thread["updated_at"],
                })
            catalog = sorted(rows, key=lambda row: row["updated_at"], reverse=True)
        except Exception as exc:
            with self.catalog_lock:
                self.catalog_status = "failed"
            print(f"Could not load chats: {exc}", flush=True)
        else:
            with self.catalog_lock:
                self.catalog = catalog
                self.catalog_status = "ready"

    def catalog_page(self, offset, project_id, query):
        with self.catalog_lock:
            catalog = self.catalog
            status = self.catalog_status
        has_catalog = catalog is not None
        catalog = catalog or ()
        if project_id:
            rows = [picker_row(row) for row in catalog if row["project_id"] == project_id]
        elif query:
            words = query.casefold().split()
            rows = []
            for row in catalog:
                text = f'{row["title"]} {row["project"]}'.casefold()
                if all(word in text for word in words):
                    rows.append(picker_row(row))
        else:
            projects = {}
            for row in catalog:
                projects.setdefault(row["project_id"], row)
            names = {}
            for row in projects.values():
                name = row["project"].casefold()
                names[name] = names.get(name, 0) + 1
            rows = []
            for key, row in projects.items():
                title = row["project"]
                if names[title.casefold()] > 1:
                    title = f"{title} ({row['parent']})"
                rows.append({"id": key, "title": title[:54], "project": ""})
        # A refresh can shrink the current listing, including removing the last page.
        offset = min(offset, (max(0, len(rows) - 1) // PAGE_SIZE) * PAGE_SIZE)
        return {"offset": offset, "total": len(rows), "rows": rows[offset:offset + PAGE_SIZE],
                "catalogStatus": status, "hasCatalog": has_catalog}

    def process_request(self, request, client_address):
        if not self.capacity.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.capacity.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(5)
            with self.context.wrap_socket(request, server_side=True) as connection:
                self.finish_request(connection, client_address)
                # Send TLS close_notify before closing the Windows socket. Clients
                # may still be finishing a POST when we reject its headers.
                connection.settimeout(1)
                try:
                    connection.unwrap().close()
                except (ConnectionError, TimeoutError, ssl.SSLError):
                    pass
        except (ConnectionError, TimeoutError, ssl.SSLError):
            pass
        finally:
            self.shutdown_request(request)
            self.capacity.release()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Keep conversations, credentials and polling traffic out of logs.

    def answer(self, status, data, *, artwork_attempt=0, artwork_retry=0):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if artwork_attempt:
            self.send_header("X-Bookworm-Attempt", str(artwork_attempt))
        if artwork_retry:
            self.send_header("Retry-After", str(artwork_retry))
        self.end_headers()
        self.wfile.write(body)

    def body_bytes(self, content_type):
        size = int(self.headers.get("Content-Length", "-1"))
        if not 0 < size <= 73728 or self.headers.get_content_type() != content_type:
            raise ValueError()
        payload = self.rfile.read(size)
        if len(payload) != size:
            raise ValueError()
        return payload

    def body(self):
        payload = json.loads(self.body_bytes("application/json").decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError()
        return payload

    def bookworm(self, url):
        jobs = self.server.feed_jobs
        if jobs is None:
            return self.answer(503, {})
        if self.command == "POST":
            device_type = "application/vnd.crossink.bookworm-feed"
            if self.headers.get_content_type() == device_type:
                params = parse_qs(url.query, strict_parsing=True, max_num_fields=1)
                payload = decode_device_feed(params["book"][0], self.body_bytes(device_type))
            else:
                payload = self.body()
            layered_worker = self.server.bookworm_work_available
            result = jobs.submit(payload, layered=layered_worker is not None)
            if result["status"] == "pending" and self.server.bookworm_work_available is not None:
                self.server.bookworm_work_available.set()
            if result["status"] == "pending" and self.server.bookworm_test_artwork is not None:
                # Use the same storage and validation as an image renderer. The
                # fixture completes just the first new meal received in this session.
                with self.server.bookworm_test_lock:
                    if self.server.bookworm_test_job is None:
                        self.server.bookworm_test_job = result["id"]
                    if self.server.bookworm_test_job == result["id"]:
                        try:
                            jobs.render(result["id"], lambda *_: self.server.bookworm_test_artwork.read_bytes())
                            result["status"] = "ready"
                        except (OSError, ValueError):
                            print("Bookworm test artwork failed validation. Meal remains saved.", flush=True)
            return self.answer(200 if result["status"] == "ready" else 202, result)
        params = parse_qs(url.query, strict_parsing=True, max_num_fields=1)
        job = params["id"][0]
        status, artwork, reason, attempts = jobs.artwork_status(job)
        if status == 204:
            self.send_response(204)
            self.send_header("X-Bookworm-Hold", jobs.public_hold_reason(reason))
            if attempts:
                self.send_header("X-Bookworm-Attempt", str(attempts))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if artwork is None:
            auto_poll = status == 202 and self.server.bookworm_work_available is not None and jobs.is_layered_feed(job)
            retry = self.server.bookworm_retry_seconds if auto_poll else 0
            return self.answer(status, {}, artwork_attempt=attempts, artwork_retry=retry)
        self.send_response(status)
        self.send_header("Content-Type", "image/png")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(artwork)))
        self.send_header("X-Bookworm-SHA256", artwork_checksum(artwork))
        self.end_headers()
        self.wfile.write(artwork)

    def pc_firmware(self):
        if self.server.firmware_slot is None:
            return self.answer(503, {})
        try:
            staged = self.server.firmware_slot.current()
        except sqlite3.Error:
            return self.answer(503, {})
        if staged is None:
            return self.answer(404, {})
        name, digest, image = staged
        # sendall's timeout covers a whole write. Bound each write so a reader
        # streaming several megabytes to SD can keep making progress.
        self.connection.settimeout(FIRMWARE_IDLE_TIMEOUT)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(image)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Firmware-Name", name)
        self.send_header("X-Firmware-SHA256", digest)
        self.end_headers()
        sent = 0
        view = memoryview(image)
        try:
            for offset in range(0, len(view), FIRMWARE_CHUNK_BYTES):
                chunk = view[offset:offset + FIRMWARE_CHUNK_BYTES]
                self.wfile.write(chunk)
                sent += len(chunk)
        except (ConnectionError, TimeoutError, ssl.SSLError):
            print(f"PC update transfer stopped at {sent:,}/{len(view):,} bytes to {self.client_address[0]}", flush=True)
            return
        print(f"PC update served {name} ({sent:,} bytes) to {self.client_address[0]}", flush=True)

    def route(self):
        url = urlsplit(self.path)
        endpoints = {("GET", "/reader/state"), ("GET", "/reader/chat"), ("GET", "/phone/state"),
                     ("GET", "/reader/threads"), ("POST", "/reader/catalog"), ("POST", "/reader/select"),
                     ("POST", "/reader/action"), ("POST", "/phone/result"), ("POST", "/phone/ready"),
                     ("POST", "/reader/bookworm"), ("GET", "/reader/bookworm"), ("GET", "/reader/firmware")}
        if (self.command, url.path) not in endpoints:
            return self.answer(404, {})
        if self.server.conversation is None and url.path not in ("/reader/bookworm", "/reader/firmware"):
            return self.answer(404, {})
        role = url.path.split("/")[1]
        auth = self.headers.get("Authorization", "")
        if not auth.isascii() or not hmac.compare_digest(auth, "Bearer " + self.server.tokens[role]):
            return self.answer(401, {})
        session = self.server.conversation
        try:
            if url.path == "/reader/firmware":
                return self.pc_firmware()
            if url.path == "/reader/bookworm":
                try:
                    return self.bookworm(url)
                except FeedConflict:
                    return self.answer(409, {})
            if url.path == "/reader/threads":
                catalog = self.server.catalog
                if catalog is None:
                    return self.answer(503, {})
                active_id = session.thread_id
                catalog = sorted(catalog, key=lambda row: row["id"] != active_id)
                params = parse_qs(url.query, strict_parsing=True, max_num_fields=1)
                offset = int(params.get("offset", ["0"])[0])
                if not 0 <= offset <= len(catalog):
                    raise ValueError()
                result = {"offset": offset, "total": len(catalog),
                          "rows": [picker_row(row) for row in catalog[offset:offset + LEGACY_PAGE_SIZE]]}
            elif url.path == "/reader/catalog":
                data = self.body()
                offset = data["offset"]
                project_id = data.get("project", "")
                query = data.get("query", "")
                refresh = data.get("refresh", False)
                if (type(offset) is not int or offset < 0 or offset % PAGE_SIZE or
                        not isinstance(project_id, str) or (project_id and
                        (len(project_id) != 32 or any(c not in "0123456789abcdef" for c in project_id))) or
                        not isinstance(query, str) or len(query.encode("utf-8")) > SEARCH_BYTES or
                        (project_id and query) or type(refresh) is not bool):
                    raise ValueError()
                if refresh:
                    if self.server.list_threads is None:
                        return self.answer(503, {})
                    self.server.refresh_catalog()
                result = self.server.catalog_page(offset, project_id, query.strip())
            elif url.path == "/reader/select":
                thread_id = self.body()["id"]
                if not any(row["id"] == thread_id for row in self.server.catalog or ()):
                    return self.answer(404, {})
                result = session.switch(thread_id, self.server.select_chat)
            elif url.path in ("/reader/state", "/reader/chat"):
                params = parse_qs(url.query, strict_parsing=True, max_num_fields=2)
                offset = int(params.get("offset", ["0"])[0])
                limit = int(params.get("limit", ["512"])[0])
                chat = url.path == "/reader/chat"
                if offset < (-1 if chat else 0) or not 1 <= limit <= 1024:
                    raise ValueError()
                result = session.chat(offset, limit) if chat else session.state(offset, limit)
            elif url.path == "/phone/state":
                result = session.state()
            else:
                data = self.body()
                revision = data.pop("revision")
                if url.path == "/reader/action":
                    result = session.action(revision, data["action"])
                elif url.path == "/phone/ready":
                    result = session.ready(revision)
                else:
                    for key in ("text", "error"):
                        if key in data:
                            data[key].encode("utf-8")  # Reject unpaired surrogate escapes.
                    result = session.result(revision, **data)
        except Conflict as exc:
            return self.answer(409, {"error": str(exc) or "State changed. Refresh first."})
        except RuntimeError as exc:
            print(f"Bridge request failed: {exc}", flush=True)
            return self.answer(503, {})
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            return self.answer(400, {"error": "Invalid request."})
        self.answer(200, result)

    do_GET = route
    do_POST = route


def tls_context(folder):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(folder / "server.pem", folder / "server.key")
    return context


def choose(adapter, thread_id):
    if thread_id:
        return thread_id
    threads = adapter.list_threads()
    if not threads:
        raise ValueError("No local Codex chats available.")
    matches = threads
    while True:
        visible = matches[:12]
        for i, row in enumerate(visible, 1):
            title = " ".join(row["title"].split())
            print(f"{i:2}. {title}  [{row['cwd']}]")
        print(f"Showing {len(visible)} of {len(matches)} chats.")
        value = input("Choose a number, or type a title/project to search (Enter resets): ").strip()
        if value.isascii() and value.isdigit() and 1 <= int(value) <= len(visible):
            return visible[int(value) - 1]["id"]
        search = value.casefold()
        matches = [row for row in threads if search in (row["title"] + " " + row["cwd"]).casefold()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", help="PC's LAN IPv4 address")
    parser.add_argument("--thread", help="use a known local Codex chat ID")
    parser.add_argument("--choose-on-pc", action="store_true", help="select a chat from the PC for older firmware")
    parser.add_argument("--pair-only", action="store_true", help="prepare pairing files and exit")
    artwork = parser.add_mutually_exclusive_group()
    artwork.add_argument("--bookworm-renderer", type=Path,
                         help="local executable accepting scene JSON, puppet PNG and output PNG paths")
    artwork.add_argument("--bookworm-layered-renderer", type=Path,
                         help="local executable accepting scene JSON, puppet PNG and layer manifest paths")
    artwork.add_argument("--bookworm-replay", type=Path,
                         help="replay a saved layer manifest using an isolated queue and no image requests")
    artwork.add_argument("--bookworm-test-artwork", type=Path,
                         help="return this approved 480×800 PNG for the Bookworm transfer test")
    artwork.add_argument("--bookworm-openai", action="store_true",
                         help="try up to three distinct scenes, one paid image request per scene")
    artwork.add_argument("--bookworm-capture-only", action="store_true",
                         help="receive saved meals and serve firmware without starting an artwork worker")
    parser.add_argument("--bookworm-model", help="Text model for the selected Bookworm planner")
    args = parser.parse_args()
    host = args.host or ("127.0.0.1" if args.bookworm_replay else default_host())
    if not args.host and not args.bookworm_replay and local_ip(host).is_loopback:
        raise SystemExit("Could not detect a network address. Connect to Wi-Fi and try again.")
    print(f"Using PC address {host}", flush=True)
    replay = args.bookworm_replay.resolve(strict=True) if args.bookworm_replay else None
    if replay:
        replay_state = Path(tempfile.mkdtemp(prefix="replay-bridge-", dir=replay.parent))
        folder, reader, phone = pairing(host, replay_state)
    else:
        folder, reader, phone = pairing(host)
    print("Copy to the root of the reader SD card:", folder / "codex-reader.cfg")
    print("Import on the phone:", folder / "codex-phone.json", flush=True)
    if args.pair_only:
        return
    firmware_slot = FirmwareSlot(folder)
    if (args.bookworm_test_artwork or args.bookworm_openai or args.bookworm_capture_only
            or args.bookworm_layered_renderer or replay):
        with Server((host, PORT), tls_context(folder), None, reader, phone) as server:
            server.firmware_slot = firmware_slot
            server.feed_jobs = FeedJobs(Path(folder) / "bookworm-feeds.sqlite3")
            stop_bookworm = threading.Event()
            if args.bookworm_layered_renderer or replay:
                if replay:
                    from bookworm_layered import compose_manifest
                    def renderer(feed, _context):
                        return compose_manifest(replay, feed)
                else:
                    from bookworm_feed import run_layered_artwork_renderer
                    from bookworm_layered import LOCAL_MODEL
                    executable = args.bookworm_layered_renderer.resolve(strict=True)
                    def renderer(feed, _context):
                        return run_layered_artwork_renderer(server.feed_jobs, executable, feed,
                                                            args.bookworm_model or LOCAL_MODEL)
                wake = server.bookworm_work_available = threading.Event()
                server.bookworm_retry_seconds = 3 if replay else 15
                threading.Thread(target=work, args=(server.feed_jobs, renderer, stop_bookworm),
                                 kwargs={"wake": wake, "paid": not replay}, daemon=True).start()
                mode = "layered replay" if replay else "layered"
            elif args.bookworm_openai:
                from bookworm_artwork import AdventureRenderer, TEXT_MODEL
                renderer = AdventureRenderer(server.feed_jobs, args.bookworm_model or TEXT_MODEL, require_references=True)
                threading.Thread(target=work, args=(server.feed_jobs, renderer, stop_bookworm),
                                 kwargs={"paid": True, "retry_holds": renderer.references.retry_changed_holds},
                                 daemon=True).start()
                mode = "adventure"
            elif args.bookworm_test_artwork:
                server.bookworm_test_artwork = args.bookworm_test_artwork.resolve(strict=True)
                mode = "test"
            else:
                mode = "capture-only"
            print(f"Bookworm {mode} bridge ready on https://{host}:{PORT}. Press Ctrl+C to stop.", flush=True)
            try:
                server.serve_forever()
            finally:
                stop_bookworm.set()
                if server.bookworm_work_available is not None:
                    server.bookworm_work_available.set()
        return
    from codex_session import CodexSession
    with CodexSession() as adapter:
        print("Use an idle chat. Leave other Codex clients out of that conversation while paired.")
        conversation = Conversation("", adapter.send)
        def select(thread_id):
            opening = adapter.select(thread_id)
            return opening, adapter.history

        if args.thread or args.choose_on_pc:
            conversation.switch(choose(adapter, args.thread), select)

        with Server((host, PORT), tls_context(folder), conversation, reader, phone) as server:
            server.firmware_slot = firmware_slot
            server.select_chat = select
            server.feed_jobs = FeedJobs(Path(folder) / "bookworm-feeds.sqlite3")

            def list_catalog_threads():
                # Listing can take seconds. Keep it off the client that opens chats and sends turns.
                with CodexSession() as catalog_adapter:
                    return catalog_adapter.list_threads()

            server.list_threads = list_catalog_threads
            server.refresh_catalog()
            print(f"Ready on https://{host}:{PORT}. Press Ctrl+C to stop.", flush=True)
            stop_bookworm = threading.Event()
            if args.bookworm_renderer:
                executable = args.bookworm_renderer.resolve(strict=True)
                def renderer(feed, context):
                    return run_artwork_renderer(executable, feed, context)
                threading.Thread(target=work, args=(server.feed_jobs, renderer, stop_bookworm),
                                 daemon=True).start()
            try:
                server.serve_forever()
            finally:
                stop_bookworm.set()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nBridge stopped.")
    except (OSError, ValueError, RuntimeError, EOFError) as exc:
        raise SystemExit(str(exc)) from exc
