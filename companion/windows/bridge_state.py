"""One selected Codex conversation, paired reader and foreground phone."""

import secrets
import threading
import time


class Conflict(Exception):
    """An old request or an action for the wrong phase."""


class Conversation:
    def __init__(self, initial_reply, send_turn, clock=time.monotonic, history=()):
        self.lock = threading.Lock()
        self.clock = clock
        self.send_turn = send_turn
        self.reply = initial_reply.replace("\x00", "\ufffd") or "This chat has no assistant reply yet."
        self.text = self.reply
        self.history = list(history)[-12:] or [("codex", self.reply)]
        self.base = 0
        self.phase = "idle"
        self.revision = secrets.randbelow(1 << 29) + 1
        self.deadline = 0
        self.worker = None
        self.thread_id = None
        self.partial = ""
        self.partial_item = None
        self.visible_partial = ""
        self.published_at = 0
        self.recorded_at = None
        self.stopped_at = None
        self.microphone_ready = False
        self.error_kind = ""

    def _set(self, phase, text):
        self.phase = phase
        self.text = text
        self.error_kind = ""
        self.revision += 1

    def _expire(self):
        if self.phase in ("listening", "transcribing") and self.clock() >= self.deadline:
            self._set("error", "Dictation timed out. Open the phone companion and try again.")

    def _summary(self):
        return {"phase": self.phase, "revision": self.revision, "microphoneReady": self.microphone_ready}

    def _check(self, revision):
        self._expire()
        if type(revision) is not int or revision != self.revision:
            raise Conflict()

    def state(self, offset=None, limit=0):
        with self.lock:
            self._expire()
            result = self._summary()
            if offset is not None:
                offset = min(offset, len(self.text))
                result.update(offset=offset, total=len(self.text), text=self.text[offset:offset + limit])
            return result

    def switch(self, thread_id, select):
        with self.lock:
            self._expire()
            if thread_id == self.thread_id:
                return self._summary()
            if self.phase not in ("idle", "error"):
                raise Conflict("Finish the current turn or discard the draft first.")
            reply, history = select(thread_id)
            self.thread_id = thread_id
            self.partial = self.visible_partial = ""
            self.reply = reply.replace("\x00", "\ufffd") or "This chat has no assistant reply yet."
            self.history = list(history)[-12:] or [("codex", self.reply)]
            self.base = 0
            self._set("idle", self.reply)
            return self._summary()

    def _append(self, role, text):
        self.history.append((role, text))
        if len(self.history) > 12:
            self.base += len(self.history.pop(0)[1])

    def chat(self, offset, limit):
        with self.lock:
            self._expire()
            messages = self.history
            if self.phase == "review":
                messages = [*messages, ("draft", self.text)]
            if self.phase == "running":
                now = self.clock()
                if self.partial.strip() and self.partial != self.visible_partial and (
                        not self.visible_partial or now - self.published_at >= 1.1):
                    self.visible_partial = self.partial
                    self.published_at = now
                    self.revision += 1
                if self.visible_partial:
                    messages = [*messages, ("codex", self.visible_partial)]
            end = self.base + sum(len(text) for _, text in messages)
            offset = max(self.base, end - limit) if offset == -1 else min(end, max(self.base, offset))
            cursor = self.base
            parts = []
            for role, text in messages:
                start = max(0, offset - cursor)
                stop = min(len(text), offset + limit - cursor)
                if start < stop:
                    parts.append([role, text[start:stop]])
                cursor += len(text)
            return dict(self._summary(), base=self.base, total=end, offset=offset,
                        parts=parts, errorKind=self.error_kind,
                        draft=" ".join(self.text[:120].split()) if self.phase == "review" else "")

    def action(self, revision, action):
        with self.lock:
            self._check(revision)
            if action == "record" and self.phase in ("idle", "error"):
                self.recorded_at = self.clock()
                self.stopped_at = None
                self.microphone_ready = False
                self.deadline = self.recorded_at + 75
                self._set("listening", "Speak into your phone. Pause or tap Home to finish.")
            elif action == "stop" and self.phase == "listening":
                self.stopped_at = self.clock()
                self.deadline = self.stopped_at + 20
                # Keep the recording revision so an in-flight recognizer result is still accepted.
                self.phase = "transcribing"
            elif action == "discard" and self.phase in ("listening", "transcribing", "review", "error"):
                self._set("idle", self.reply)
            elif action == "send" and self.phase == "review":
                accepted = self.clock()
                transcript = self.text
                self._append("you", transcript)
                print("Reader confirmed send.", flush=True)
                self.partial = self.visible_partial = ""
                self.partial_item = None
                self._set("running", "Waiting for Codex…")
                self.worker = threading.Thread(target=self._complete, args=(transcript, accepted), daemon=True)
                try:
                    self.worker.start()
                except RuntimeError:
                    self._set("error", "Unable to start the turn. Check the bridge on the PC.")
            else:
                raise Conflict()
            return self._summary()

    def ready(self, revision):
        with self.lock:
            self._check(revision)
            if self.phase != "listening":
                raise Conflict()
            if not self.microphone_ready:
                self.microphone_ready = True
                print(f"Bridge record request to phone ready: {self.clock() - self.recorded_at:.2f}s.", flush=True)
            return self._summary()

    def result(self, revision, *, text=None, error=None):
        with self.lock:
            self._check(revision)
            if self.phase not in ("listening", "transcribing"):
                raise Conflict()
            if text is not None:
                if not isinstance(text, str) or not text.strip() or len(text) > 6000 or error is not None:
                    raise ValueError("Invalid transcript")
                self._set("review", text.strip().replace("\x00", "\ufffd"))
                if self.stopped_at is not None:
                    print(f"Bridge stop request to transcript: {self.clock() - self.stopped_at:.2f}s.", flush=True)
            else:
                if not isinstance(error, str) or not error.strip() or len(error) > 300:
                    raise ValueError("Invalid recognition error")
                self._set("error", error.strip())
            return self._summary()

    def _stream(self, item, delta):
        with self.lock:
            if self.partial_item != item:
                self.partial_item = item
                self.partial = ""
            self.partial += delta.replace("\x00", "\ufffd")

    def _complete(self, transcript, accepted):
        try:
            reply = self.send_turn(transcript, accepted_at=accepted, on_text=self._stream)
            if not isinstance(reply, str) or not reply.strip():
                raise ValueError("No reply text")
        except Exception as exc:
            # Exceptions from the local adapter are shown only on the operator's PC.
            print(f"Codex turn ended with an error: {exc}", flush=True)
            with self.lock:
                if self.partial.strip():
                    self._append("codex", self.partial)
                self.partial = self.visible_partial = ""
                self._set("error", "Check the conversation and bridge on your PC before sending again.")
                if "already has an active writer" in str(exc):
                    self.error_kind = "locked"
            return
        with self.lock:
            self.partial = self.visible_partial = ""
            self.reply = reply.replace("\x00", "\ufffd")
            self._append("codex", self.reply)
            self._set("idle", self.reply)
