"""Hermes adapter: the native shell-hook wire -> bus event data.

Pins the real field names Hermes' shell_hooks bridge sends (hermes-agent
agent/shell_hooks.py _payload_fields + turn_finalizer on_session_end), so a
rename on either side fails here and not in a silent artifact-capture gap:
on_session_end carries the reply as `final_response` (under `extra`), the
session cwd as top-level `cwd`, and post_tool_call the call args as
top-level `tool_input`.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))

from clients import get_adapter          # noqa: E402
from core.session import SessionState    # noqa: E402

PROJECT = "/home/delorenj/code/33GOD/bloodbank"


def _shape(ce_type: str, payload: dict) -> dict:
    session = SessionState(path=Path("/tmp/hermes-adapter-test-session.json"))
    return get_adapter("hermes").shape_data(session, ce_type, "hook", payload, [])


class HermesNativeWireTest(unittest.TestCase):
    def test_the_producer_names_the_profile_and_the_home_itself_is_the_default_one(self):
        for home, producer in (
            ("/home/test/.hermes/profiles/example-pm/", "hermes-agent:example-pm"),
            ("/home/test/.hermes", "hermes-agent:default"),
            ("", "hermes-agent"),
        ):
            with self.subTest(home=home), mock.patch.dict(os.environ, {"HERMES_HOME": home}):
                self.assertEqual(get_adapter("hermes").producer, producer)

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


def _tool_event(ce_type: str, hook: str, tool_call_id: str, tool_input: dict) -> dict:
    """The shell-hooks wire for a tool hook: Hermes puts its call id under `extra`."""
    extra = {"task_id": "t1", "tool_call_id": tool_call_id, "api_request_id": "req-1", "turn_id": "turn-1"}
    if hook == "post_tool_call":
        extra["result"] = '{"bytes_written": 5}'
    return _shape(ce_type, {"hook_event_name": hook, "tool_name": "write_file", "tool_input": tool_input,
                            "session_id": "20261205_200000_abcdef", "cwd": PROJECT, "profile": "p",
                            "extra": extra})


class HermesNestedToolCallIdTest(unittest.TestCase):
    """DW-56: a call an execute_code script makes now carries Hermes' own `<outer id>#nested-<n>`
    id on BOTH hooks; before, pre_tool_call sent "" and the adapter synthesized an input hash that
    collided for identical calls (and post_tool_call never fired)."""

    ARGS = {"path": "/tmp/x.txt", "content": "same"}

    def both(self, call_id):
        return (_tool_event("bloodbank.agent.tool.requested", "pre_tool_call", call_id, self.ARGS),
                _tool_event("bloodbank.agent.tool.completed", "post_tool_call", call_id, self.ARGS))

    def test_nested_id_is_used_verbatim_on_requested_and_completed(self):
        requested, completed = self.both("call_ab12#nested-1")
        self.assertEqual(requested["tool_call_id"], "call_ab12#nested-1")
        self.assertEqual(completed["tool_call_id"], "call_ab12#nested-1")
        self.assertEqual(requested["invocation_id"], completed["invocation_id"])

    def test_identical_nested_calls_do_not_collide(self):
        first, _ = self.both("call_ab12#nested-1")
        second, _ = self.both("call_ab12#nested-2")
        self.assertNotEqual(first["tool_call_id"], second["tool_call_id"])

    def test_derived_ids_name_their_parent_call(self):
        for call_id, parent in (("call_ab12#nested-3", "call_ab12"), ("tc1#0", "tc1"),  # connector batch entry
                                ("call_ab12#nested-1#nested-2", "call_ab12#nested-1")):
            for data in self.both(call_id):
                self.assertEqual(data.get("parent_tool_call_id"), parent, call_id)
        for call_id in ("call_ab12", "toolu_01AEw4", "functions.write_file:0"):
            for data in self.both(call_id):
                self.assertNotIn("parent_tool_call_id", data, call_id)

    def test_an_id_less_call_still_gets_the_synthesized_fallback(self):
        # Older Hermes, or a caller with no enclosing call: requested and completed still agree.
        requested, completed = self.both("")
        self.assertRegex(requested["tool_call_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(requested["tool_call_id"], completed["tool_call_id"])
        self.assertNotIn("parent_tool_call_id", requested)


if __name__ == "__main__":
    unittest.main()
