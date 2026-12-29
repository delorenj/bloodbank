"""A turn id names one turn for the life of a native session, across compaction, end and resume."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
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


if __name__ == "__main__":
    unittest.main()
