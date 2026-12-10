"""Local Codex CLI app-server adapter. Use one instance per bridge session."""

from itertools import islice
import json
import queue
import shutil
import subprocess
import threading
import time


class SessionError(RuntimeError):
    pass


class CodexSession:
    def __init__(self):
        executable = shutil.which("codex.exe") or shutil.which("codex")
        if not executable:
            raise SessionError("Install the Codex CLI and place it on PATH.")
        self._process = subprocess.Popen(
            [executable, "app-server", "--stdio"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._events = queue.Queue()
        self._lock = threading.Lock()
        self._sequence = 0
        self._selected = None
        self._ephemeral = False
        self._completed = {}
        self._waiting = None
        self._approval_needed = False
        self._reader = threading.Thread(target=self._read_lines, daemon=True)
        self._reader.start()
        try:
            self._rpc("initialize", {"clientInfo": {
                "name": "crossink_bridge", "title": "CrossInk", "version": "1"},
                "capabilities": {}})
            self._write({"method": "initialized", "params": {}})
        except Exception:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self._process.poll() is None:
            self._process.terminate()
        self._process.wait(timeout=10)
        self._reader.join(timeout=3)
        self._process.stdin.close()
        self._process.stdout.close()

    def _read_lines(self):
        try:
            for line in self._process.stdout:
                event = json.loads(line)
                method = event.get("method")
                if method == "item/agentMessage/delta":
                    params = event["params"]
                    event["received"] = time.monotonic()
                    self._events.put(event)
                elif method == "turn/completed":
                    event["received"] = time.monotonic()
                    self._events.put(event)
                elif "id" in event:
                    self._events.put(event)
        finally:
            self._events.put(None)

    def _write(self, message):
        try:
            self._process.stdin.write(json.dumps(message) + "\n")
            self._process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as error:
            raise SessionError("Codex disconnected. Reconnect and check the chat before retrying.") from error

    def _event(self, deadline):
        try:
            event = self._events.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty as error:
            raise SessionError("Codex timed out. Check the chat before retrying.") from error
        if event is None:
            raise SessionError("Codex disconnected. Reconnect and check the chat before retrying.")
        method = event.get("method")
        if method and "id" in event:
            # An interactive approval/input request must never grant permission.
            self._write({"id": event["id"], "error": {
                "code": -32601, "message": "CrossInk cannot handle interactive requests."}})
            self._approval_needed = True
        elif method == "item/agentMessage/delta" and self._waiting:
            params = event["params"]
            if params["threadId"] == self._waiting:
                delta = params["delta"]
                if delta.strip():
                    self._first_text.setdefault(params["turnId"], event["received"])
                if self._on_text:
                    self._on_text(params["itemId"], delta)
        elif method == "turn/completed" and self._waiting:
            params = event["params"]
            if params["threadId"] == self._waiting:
                turn = params["turn"]
                self._completed[turn["id"]] = turn, event["received"]
        return event

    def _rpc(self, method, params):
        self._sequence += 1
        number = self._sequence
        self._write({"id": number, "method": method, "params": params})
        deadline = time.monotonic() + 30
        while True:
            event = self._event(deadline)
            if event.get("id") == number and "method" not in event:
                if "error" in event:
                    raise SessionError(f"{method}: {event['error'].get('message', 'request failed')}")
                return event["result"]

    def _pages(self, method, params):
        while True:
            page = self._rpc(method, params)
            yield from page["data"]
            cursor = page.get("nextCursor")
            if not cursor:
                return
            params = dict(params, cursor=cursor)

    def list_threads(self):
        with self._lock:
            return [{"id": thread["id"], "title": thread.get("name") or
                     thread.get("preview", "")[:100] or thread["id"], "cwd": thread["cwd"],
                     "updated_at": thread.get("updatedAt") or thread.get("createdAt") or 0}
                    for thread in self._pages("thread/list", {"limit": 100, "sortKey": "updated_at"})
                    if not thread.get("parentThreadId")]

    @staticmethod
    def _reply(items):
        for item in reversed(items):
            if item["type"] == "agentMessage" and item.get("phase") in (None, "final_answer"):
                if item.get("text", "").strip():
                    return item["text"]
        return ""

    def _latest(self, thread_id):
        turns = self._pages("thread/turns/list", {
            "threadId": thread_id, "sortDirection": "desc", "itemsView": "full", "limit": 5})
        recent = list(islice(turns, 5))
        self.history = []
        latest = ""
        for turn in reversed(recent):
            for item in turn["items"]:
                if item["type"] == "userMessage":
                    user = "\n".join(part["text"] for part in item["content"] if part["type"] == "text").strip()
                    if user:
                        self.history.append(("you", user.replace("\x00", "\ufffd")))
            if turn["status"] == "completed":
                reply = self._reply(turn["items"])
                if reply:
                    latest = reply
                    self.history.append(("codex", reply.replace("\x00", "\ufffd")))
        if not latest:
            latest = next((reply for turn in turns if turn["status"] == "completed"
                           and (reply := self._reply(turn["items"]))), "")
            if latest:
                self.history.insert(0, ("codex", latest.replace("\x00", "\ufffd")))
        return latest

    def select(self, thread_id):
        with self._lock:
            previous = self._selected
            self.history = []
            thread = self._rpc("thread/read", {"threadId": thread_id})["thread"]
            ephemeral = thread.get("ephemeral", False)
            reply = "" if ephemeral else self._latest(thread_id)
            if previous and previous != thread_id:
                self._rpc("thread/unsubscribe", {"threadId": previous})
            self._selected = thread_id
            self._ephemeral = ephemeral
            return reply

    def _model_override(self, resumed_model):
        models = list(self._pages("model/list", {"limit": 100, "includeHidden": True}))
        if any(model["model"] == resumed_model for model in models):
            return {}
        default = next((model for model in models if model["isDefault"] and not model["hidden"]), None)
        if default is None:
            raise SessionError(f"Model {resumed_model} is unavailable and Codex reported no default model.")
        print(f"Model {resumed_model} is unavailable to the bridge. Using {default['model']}.", flush=True)
        return {"model": default["model"], "effort": default["defaultReasoningEffort"]}

    def send(self, text, accepted_at=None, on_text=None):
        if not isinstance(text, str) or not text.strip():
            raise SessionError("A message is required.")
        if not self._lock.acquire(blocking=False):
            raise SessionError("The Codex session is busy.")
        began = time.monotonic() if accepted_at is None else accepted_at
        self._first_text = {}
        self._on_text = on_text
        try:
            thread_id = self._selected
            model_override = {}
            if not thread_id:
                raise SessionError("Select a chat on the PC first.")
            if self._ephemeral:
                thread = self._rpc("thread/read", {"threadId": thread_id})["thread"]
            else:
                recent = self._rpc("thread/turns/list", {
                    "threadId": thread_id, "sortDirection": "desc", "limit": 1})["data"]
                if recent and recent[0]["status"] == "inProgress":
                    raise SessionError("The selected chat is busy.")
                resumed = self._rpc("thread/resume", {"threadId": thread_id, "excludeTurns": True})
                thread = resumed["thread"]
            if thread["status"]["type"] != "idle":
                raise SessionError("The selected chat is not idle.")
            if not self._ephemeral and resumed.get("model"):
                model_override = self._model_override(resumed["model"])
            self._waiting = thread_id
            self._approval_needed = False
            turn = self._rpc("turn/start", {"threadId": thread_id, "input": [
                {"type": "text", "text": text, "text_elements": []}], **model_override})["turn"]
            acknowledged = time.monotonic()
            deadline = acknowledged + 600
            while turn["id"] not in self._completed:
                self._event(deadline)
            result, completed = self._completed[turn["id"]]
            first = self._first_text.get(turn["id"])
            first_text = f"{first - began:.2f}s" if first is not None else "unavailable"
            print(f"Turn timing from bridge receipt: start acknowledged {acknowledged - began:.2f}s, "
                  f"first response text {first_text}, completed {completed - began:.2f}s.", flush=True)
            if self._approval_needed:
                raise SessionError("Codex requested interactive input. Check the chat on the PC.")
            if result["status"] != "completed":
                detail = (result.get("error") or {}).get("message")
                raise SessionError(f"Codex turn {result['status']}. {detail or 'Check the chat on the PC.'}")
            reply = self._reply(result["items"])
            if not reply and not self._ephemeral:
                entries = self._pages("thread/items/list", {"threadId": thread_id,
                    "turnId": turn["id"], "sortDirection": "desc", "limit": 16})
                reply = next((value for entry in entries if (value := self._reply([entry["item"]]))), "")
            if not reply:
                raise SessionError("Codex completed without an assistant reply.")
            return reply
        finally:
            self._waiting = None
            self._on_text = None
            self._completed.clear()
            self._lock.release()
