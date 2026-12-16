"""`.no-operator-memory` keeps protected client work's words off the bus."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))

from clients import get_adapter                      # noqa: E402
from core.opt_out import MARKER, REDACTED, redact    # noqa: E402
from core.session import SessionState                # noqa: E402

TURN = "bloodbank.conversation.turn.completed"
STARTED = "bloodbank.conversation.turn.started"


class OptOutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.client = self.root / "clients" / "acme" / "deep"
        self.client.mkdir(parents=True)
        (self.root / "clients" / "acme" / MARKER).write_text("")
        self.other = self.root / "elsewhere"
        self.other.mkdir()
        self.old = os.getcwd()
        self.addCleanup(os.chdir, self.old)

    def shape(self, cwd: Path, ce_type: str, payload: dict) -> dict:
        os.chdir(cwd)  # the claude adapter reads the process cwd, as the hook does
        session = SessionState(path=self.root / "session.json")
        data = get_adapter("claude").shape_data(session, ce_type, "Stop", payload, [])
        return redact(data, payload.get("cwd"))

    def test_a_covered_turn_keeps_its_lifecycle_and_loses_its_words(self):
        data = self.shape(self.client, TURN, {"cwd": str(self.client), "session_id": "s",
                                              "last_assistant_message": "The client's cap table is..."})
        self.assertEqual(data["reply_text"], REDACTED)
        self.assertEqual(data["content_redacted"], "operator_memory_opt_out")
        self.assertEqual(data["outcome"], "completed")
        self.assertIn("reply_length", data)

    def test_a_covered_prompt_is_redacted(self):
        data = self.shape(self.client, STARTED, {"cwd": str(self.client), "session_id": "s",
                                                 "prompt": "Summarise the investor memo"})
        self.assertEqual(data["prompt_text"], REDACTED)

    def test_uncovered_work_is_untouched(self):
        data = self.shape(self.other, TURN, {"cwd": str(self.other), "session_id": "s",
                                             "last_assistant_message": "Public answer"})
        self.assertEqual(data["reply_text"], "Public answer")
        self.assertNotIn("content_redacted", data)

    def test_types_are_preserved_for_schema_validation(self):
        out = redact({"working_directory": str(self.client), "arguments": {"a": 1},
                      "files_modified": ["x"], "turn_number": 3})
        self.assertEqual((out["arguments"], out["files_modified"], out["turn_number"]), ({}, [], 3))


if __name__ == "__main__":
    unittest.main()
