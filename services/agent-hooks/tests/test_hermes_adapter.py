"""Hermes adapter: the native shell-hook wire -> bus event data.

Pins the real field names Hermes' shell_hooks bridge sends (hermes-agent
agent/shell_hooks.py _payload_fields + turn_finalizer on_session_end), so a
rename on either side fails here and not in a silent artifact-capture gap:
on_session_end carries the reply as `final_response` (under `extra`), the
session cwd as top-level `cwd`, and post_tool_call the call args as
top-level `tool_input`.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))

from clients import get_adapter          # noqa: E402
from core.session import SessionState    # noqa: E402

PROJECT = "/home/delorenj/code/33GOD/bloodbank"


def _shape(ce_type: str, payload: dict) -> dict:
    session = SessionState(path=Path("/tmp/hermes-adapter-test-session.json"))
    return get_adapter("hermes").shape_data(session, ce_type, "hook", payload, [])


class HermesNativeWireTest(unittest.TestCase):
    def test_turn_completed_reads_final_response(self):
        reply = "Here:\n```mermaid\ngraph TD; A-->B\n```\n"
        data = _shape("bloodbank.conversation.turn.completed", {
            "hook_event_name": "on_session_end",
            "session_id": "s1",
            "cwd": PROJECT,
            "profile": "rererere",
            "extra": {
                "turn_id": "t1", "completed": True, "failed": False,
                "interrupted": False, "platform": "cli",
                "final_response": reply,
            },
        })
        self.assertEqual(data["reply_text"], reply)
        self.assertEqual(data["reply_length"], len(reply.encode()))
        self.assertEqual(data["working_directory"], PROJECT)
        self.assertEqual(data["outcome"], "completed")

    def test_final_response_wins_over_generic_keys(self):
        data = _shape("bloodbank.conversation.turn.completed", {
            "cwd": PROJECT,
            "extra": {"final_response": "real reply", "result": "noise"},
        })
        self.assertEqual(data["reply_text"], "real reply")

    def test_empty_final_response_stays_empty(self):
        data = _shape("bloodbank.conversation.turn.completed", {
            "cwd": PROJECT, "extra": {"final_response": ""},
        })
        self.assertEqual(data["reply_text"], "")

    def test_plain_reply_is_conversation_not_delivered(self):
        # Policy 2026-12-04: reply text is never an artifact on its own.
        for platform in ("telegram", "cli", "cron", "bloodbank", None):
            extra = {"final_response": "a long, substantive status reply " * 5, "completed": True}
            if platform:
                extra["platform"] = platform
            data = _shape("bloodbank.conversation.turn.completed", {"cwd": PROJECT, "extra": extra})
            self.assertNotIn("delivered", data, platform)
            self.assertNotIn("deliverables", data, platform)

    def test_media_tokens_become_deliverables(self):
        reply = ("Here is the chart MEDIA:/home/u/code/p/out/chart.png and the deck "
                 "MEDIA:/home/u/code/p/out/deck.pdf. Again MEDIA:/home/u/code/p/out/chart.png")
        for platform in ("telegram", "cli", "cron", "bloodbank", None):
            extra = {"final_response": reply}
            if platform:
                extra["platform"] = platform
            data = _shape("bloodbank.conversation.turn.completed", {"cwd": PROJECT, "extra": extra})
            self.assertEqual(
                data.get("deliverables"),
                ["/home/u/code/p/out/chart.png", "/home/u/code/p/out/deck.pdf"],
                platform,
            )
            self.assertNotIn("delivered", data, platform)

    def test_subagent_and_failed_media_replies_deliver_nothing(self):
        cases = [
            {"final_response": "MEDIA:/tmp/x.png", "platform": "subagent"},
            {"final_response": "MEDIA:/tmp/x.png", "failed": True},
            {"final_response": "MEDIA:/tmp/x.png", "interrupted": True},
        ]
        for extra in cases:
            data = _shape("bloodbank.conversation.turn.completed", {"cwd": PROJECT, "extra": extra})
            self.assertNotIn("delivered", data, extra)
            self.assertNotIn("deliverables", data, extra)

    def test_native_explicit_marker_still_promoted(self):
        data = _shape("bloodbank.conversation.turn.completed", {
            "cwd": PROJECT, "extra": {"final_response": "report body", "delivered": True},
        })
        self.assertIs(data.get("delivered"), True)

    def test_tool_completed_promotes_tool_input(self):
        args = {"path": f"{PROJECT}/_bmad-output/x.md", "content": "# hi"}
        data = _shape("bloodbank.agent.tool.completed", {
            "hook_event_name": "post_tool_call",
            "tool_name": "write_file",
            "tool_input": args,
            "session_id": "s1",
            "cwd": PROJECT,
            "extra": {"result": "{}", "tool_call_id": "c1"},
        })
        self.assertEqual(data["arguments"], args)
        self.assertEqual(data["working_directory"], PROJECT)

    def test_turn_started_reads_user_message(self):
        prompt = "Run the nightly infrastructure health check."
        data = _shape("bloodbank.conversation.turn.started", {
            "hook_event_name": "pre_llm_call",
            "session_id": "s1",
            "cwd": PROJECT,
            "profile": "infra-pm",
            "extra": {
                "is_first_turn": True,
                "model": "claude-opus-4-7",
                "user_message": prompt,
            },
        })
        self.assertEqual(data["prompt_text"], prompt)
        self.assertEqual(data["user_message"], prompt)
        self.assertEqual(data["prompt_length"], len(prompt.encode()))
        self.assertEqual(data["working_directory"], PROJECT)


if __name__ == "__main__":
    unittest.main()
