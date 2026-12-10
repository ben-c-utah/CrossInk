import threading
import unittest
from unittest.mock import Mock

from codex_session import CodexSession, SessionError


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.session = CodexSession.__new__(CodexSession)
        self.session._lock = threading.Lock()
        self.session._completed = {}
        self.session._selected = "selected"
        self.session._ephemeral = False
        self.session._rpc = Mock()

    def test_busy_history_stops_before_resume(self):
        self.session._rpc.return_value = {"data": [{"status": "inProgress"}]}
        with self.assertRaisesRegex(SessionError, "busy"):
            self.session.send("hello")
        self.assertEqual(self.session._rpc.call_count, 1)

    def test_latest_completed_reply_ignores_commentary_and_failed_turns(self):
        self.session._pages = Mock(return_value=[
            {"status": "failed", "items": [{"type": "agentMessage", "text": "failed"}]},
            {"status": "completed", "items": [
                {"type": "agentMessage", "phase": "commentary", "text": "working"},
                {"type": "agentMessage", "phase": "final_answer", "text": "answer"},
                {"type": "agentMessage", "phase": "partial_answer", "text": "partial"}]},
        ])
        self.assertEqual(self.session._latest("selected"), "answer")
        self.assertEqual(self.session._pages.call_args.args[1]["sortDirection"], "desc")

    def test_lost_start_response_never_replays(self):
        self.session._rpc.side_effect = [
            {"data": []}, {"thread": {"status": {"type": "idle"}}},
            SessionError("disconnected"),
        ]
        with self.assertRaisesRegex(SessionError, "disconnected"):
            self.session.send("hello")
        methods = [call.args[0] for call in self.session._rpc.call_args_list]
        self.assertEqual(methods, ["thread/turns/list", "thread/resume", "turn/start"])

    def test_unavailable_resumed_model_uses_catalog_default(self):
        self.session._pages = Mock(return_value=[
            {"model": "available", "isDefault": True, "hidden": False, "defaultReasoningEffort": "low"},
        ])
        self.session._rpc.side_effect = [
            {"data": []}, {"thread": {"status": {"type": "idle"}}, "model": "unavailable"},
            SessionError("start observed"),
        ]
        with self.assertRaisesRegex(SessionError, "start observed"):
            self.session.send("hello")
        method, params = self.session._rpc.call_args.args
        self.assertEqual(method, "turn/start")
        self.assertEqual((params["model"], params["effort"]), ("available", "low"))


if __name__ == "__main__":
    unittest.main()
