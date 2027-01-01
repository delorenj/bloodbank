"""A turn id names one turn for the life of a native session, across compaction, end, resume and self-made replies."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from clients.claude import ClaudeAdapter  # noqa: E402
from core import publisher  # noqa: E402
from core.session import SessionState  # noqa: E402


class TurnIdentity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def state(self, native="s1"):
        return SessionState(self.root / "live" / f"{native}.json", native_id=native, archive_dir=self.root / "archive")

    def test_compaction_mid_turn_keeps_the_open_turn_and_the_counter(self):
        state = self.state()
        state.begin_turn(); state.begin_turn()
        state.bump_tool("Bash")
        state = self.state(); state.reset("s1")  # SessionStart source=compact
        self.assertEqual(state.current_turn_id, "s1:turn:2")  # the reply still belongs to turn 2
        self.assertEqual(state.turn_number, 0)  # everything else restarts, as before
        self.assertEqual(state.begin_turn(), "s1:turn:3")

    def test_resume_after_end_does_not_reissue_a_turn_id(self):
        state = self.state(); state.begin_turn(); state.begin_turn()
        state.archive(self.root / "archive")
        self.assertEqual(self.state().begin_turn(), "s1:turn:3")

    def test_another_session_starts_at_one(self):
        state = self.state(); state.begin_turn(); state.begin_turn()
        state.archive(self.root / "archive")
        self.assertEqual(self.state("s2").begin_turn(), "s2:turn:1")
        state = self.state("s1"); state.reset("s2")
        self.assertEqual(state.begin_turn(), "s2:turn:1")

    def test_native_turn_id_survives_compaction(self):
        state = self.state(); state.begin_turn("native-7"); state.reset("s1")
        self.assertEqual(state.current_turn_id, "native-7")

    def test_a_reply_without_a_prompt_gets_its_own_id(self):
        state = self.state(); state.begin_turn()
        self.assertEqual((state.end_turn(), state.current_turn_id), (False, "s1:turn:1"))
        self.assertEqual((state.end_turn(), state.current_turn_id), (True, "s1:turn:1:reply:2"))
        self.assertTrue(state.end_turn())
        self.assertEqual(state.current_turn_id, "s1:turn:1:reply:3")
        self.assertEqual(state.begin_turn(), "s1:turn:2")
        self.assertFalse(state.end_turn())

    def test_a_closed_turn_stays_closed_across_compaction_and_resume(self):
        state = self.state(); state.begin_turn(); state.end_turn(); state.reset("s1")
        state.archive(self.root / "archive")
        state = self.state()
        self.assertEqual((state.end_turn(), state.current_turn_id), (True, "s1:turn:1:reply:2"))

    def test_replay_counts_a_reply_once(self):
        state = self.state(); state.begin_turn()
        self.assertEqual([state.end_turn(event_id="e1"), state.end_turn(event_id="e1")], [False, False])
        self.assertEqual([state.end_turn(event_id="e2"), state.end_turn(event_id="e2")], [True, True])
        self.assertEqual(state.current_turn_id, "s1:turn:1:reply:2")

    def test_native_ids_and_sessions_without_prompts_are_left_alone(self):
        state = self.state(); state.begin_turn("n1"); state.end_turn("n1")
        self.assertEqual((state.end_turn("n1"), state.current_turn_id), (False, "n1"))
        state = self.state("s2")
        self.assertEqual([state.end_turn(), state.end_turn()], [False, False])
        self.assertEqual(state.current_turn_id, "s2:turn:1")


class PublishedTurns(unittest.TestCase):
    def test_claude_waking_itself_publishes_a_marked_turn(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sent = []
        with patch.dict(os.environ, {"BB_HOOK_HUB": "off", "BLOODBANK_ENABLED": "true"}), \
                patch.object(publisher, "publish_stored", lambda subject, body, **_: sent.append(json.loads(body)["data"])), \
                patch.object(ClaudeAdapter, "get_session_path", lambda *_: Path(tmp.name) / "s.json"), \
                patch.object(ClaudeAdapter, "sessions_dir", Path(tmp.name) / "archive"):
            for hook, text in (("UserPromptSubmit", {"prompt": "go"}), ("Stop", {"last_assistant_message": "a"}),
                               ("Stop", {"last_assistant_message": "b"}), ("UserPromptSubmit", {"prompt": "more"})):
                payload = json.dumps({"session_id": "s1", "hook_event_name": hook, "cwd": tmp.name, **text})
                with patch.object(sys, "stdin", io.StringIO(payload)):
                    publisher.run(ClaudeAdapter(), ["publish.py", hook])
        self.assertEqual([(d["turn_id"], d.get("unprompted")) for d in sent],
                         [("s1:turn:1", None), ("s1:turn:1", None), ("s1:turn:1:reply:2", True), ("s1:turn:2", None)])


if __name__ == "__main__":
    unittest.main()
