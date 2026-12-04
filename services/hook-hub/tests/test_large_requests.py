"""Requests bigger than one socket chunk must reach the dispatcher.

Regression for the 2026-12 audit: hub.py read the request with a single
StreamReader.read(MAX + 1), which returns only the first buffered chunk
(~200-220 KB). A bigger request failed json.loads, was logged as a bare
exception class and answered exit 0, so its tool.completed event vanished
(~1.7% of claude tool calls, almost all of them successful Read/Edit/Write).

These tests use a real hub process on a real unix socket.
"""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from test_hub import CLIENT, HubHarness, echo_handler

MASTER = Path(__file__).resolve().parents[2] / "agent-hooks" / "hooks.master.json"
POST_TOOL = echo_handler("big", "SAW", on='["post_tool"]')


def _frame(h: HubHarness, payload: dict, native: str = "PostToolUse") -> bytes:
    return json.dumps({"v": 1, "cli": "claude", "native": native, "cwd": str(h.tmp),
                       "env": {}, "payload": payload, "extra": []}).encode() + b"\n"


def _exchange(h: HubHarness, blob: bytes, *, half_close: bool = True, chunk: int | None = None,
              pause: float = 0.0) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(15)
    try:
        s.connect(h.sock)
        if chunk:
            for i in range(0, len(blob), chunk):
                s.sendall(blob[i:i + chunk])
                time.sleep(pause)
        else:
            s.sendall(blob)
        if half_close:
            s.shutdown(socket.SHUT_WR)
        buf = bytearray()
        while b"\n" not in buf:
            block = s.recv(65536)
            if not block:
                break
            buf.extend(block)
        return json.loads(bytes(buf).split(b"\n", 1)[0])
    finally:
        s.close()


def _failures(h: HubHarness) -> dict:
    return _exchange(h, b'{"v":1,"op":"status"}\n')["hub"]["request_failures"]


class TestLargeRequests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_one_megabyte_request_over_a_real_socket_is_parsed(self):
        with HubHarness(self.tmp, POST_TOOL) as h:
            payload = {"session_id": "big", "tool_name": "Write", "tool_use_id": "t1",
                       "tool_input": {"file_path": "/tmp/x", "content": "x" * (1 << 20)}}
            blob = _frame(h, payload)
            self.assertGreater(len(blob), 1 << 20)
            reply = _exchange(h, blob)
            self.assertEqual(reply["stdout"].strip(), "SAW")
            self.assertEqual(_failures(h)["since_start"], 0)

    def test_request_split_across_many_slow_chunks_is_parsed(self):
        with HubHarness(self.tmp, POST_TOOL) as h:
            blob = _frame(h, {"session_id": "slow", "tool_input": {"content": "y" * 900_000}})
            reply = _exchange(h, blob, chunk=100_000, pause=0.02)
            self.assertEqual(reply["stdout"].strip(), "SAW")

    def test_newline_terminated_frame_without_half_close_is_parsed(self):
        with HubHarness(self.tmp, POST_TOOL) as h:
            blob = _frame(h, {"session_id": "nohalf", "tool_input": {"content": "z" * 600_000}})
            reply = _exchange(h, blob, half_close=False)
            self.assertEqual(reply["stdout"].strip(), "SAW")

    def test_four_mebibyte_limit_is_enforced_and_recorded(self):
        with HubHarness(self.tmp, POST_TOOL) as h:
            blob = _frame(h, {"session_id": "huge", "tool_input": {"content": "h" * (5 << 20)}})
            try:
                reply = _exchange(h, blob)
            except (BrokenPipeError, ConnectionResetError):
                reply = {}
            self.assertEqual(reply.get("exit_code", 0), 0)
            deadline = time.monotonic() + 5
            summary = _failures(h)
            while summary["since_start"] < 1 and time.monotonic() < deadline:
                time.sleep(0.1)
                summary = _failures(h)
            self.assertEqual(summary["by_reason"], {"too_large": 1})
            self.assertEqual(summary["by_cli"], {"claude": 1})
            last = summary["last"]
            self.assertEqual((last["cli"], last["native"], last["role"]), ("claude", "PostToolUse", "post_tool"))
            self.assertGreater(last["bytes"], 4 << 20)
            self.assertNotIn("hhhh", json.dumps(summary))          # payload-free

    def test_unparseable_request_leaves_a_trace_and_persists(self):
        with HubHarness(self.tmp, POST_TOOL) as h:
            reply = _exchange(h, b'{"v":1,"cli":"codex","native":"PostToolUse","payload":{"a":')
            self.assertEqual(reply["exit_code"], 0)
            summary = _failures(h)
            self.assertEqual(summary["by_reason"], {"invalid_json": 1})
            self.assertEqual(summary["last"]["cli"], "codex")
            rows = [json.loads(line) for line in (self.tmp / "request-failures.jsonl").read_text().splitlines()]
            self.assertEqual([r["reason"] for r in rows], ["invalid_json"])
            self.assertEqual(set(rows[0]), {"at", "reason", "cli", "native", "role", "bytes"})

    def test_failures_survive_a_restart(self):
        with HubHarness(self.tmp, POST_TOOL) as h:
            _exchange(h, b"not json at all")
        with HubHarness(self.tmp, POST_TOOL) as h:
            summary = _failures(h)
            self.assertEqual(summary["since_start"], 0)
            self.assertEqual(summary["recorded"], 1)

    def test_client_end_to_end_with_a_megabyte_result(self):
        """bb-hook trims the heavy body, the hub still gets and dispatches the call."""
        with HubHarness(self.tmp, POST_TOOL) as h:
            payload = {"session_id": "e2e", "tool_name": "Read", "tool_use_id": "t9",
                       "tool_input": {"file_path": "/tmp/f"},
                       "tool_response": {"file": {"content": "r" * (1 << 20)}}}
            p = subprocess.run([str(CLIENT), "claude", "PostToolUse"], input=json.dumps(payload).encode(),
                               capture_output=True, env=dict(os.environ, BB_HOOK_SOCKET=h.sock), timeout=15)
            self.assertEqual(p.returncode, 0)
            self.assertEqual(p.stdout.strip(), b"SAW")
            self.assertEqual(_failures(h)["since_start"], 0)

    def test_client_end_to_end_with_a_result_over_the_frame_limit(self):
        """A 6 MiB result used to be cut mid-JSON by the client and refused as too_large."""
        with HubHarness(self.tmp, POST_TOOL) as h:
            payload = {"session_id": "e2e3", "tool_name": "Edit", "tool_use_id": "t11",
                       "tool_input": {"file_path": "/tmp/f"},
                       "tool_response": {"originalFile": "o" * (6 << 20)}}
            p = subprocess.run([str(CLIENT), "claude", "PostToolUse"], input=json.dumps(payload).encode(),
                               capture_output=True, env=dict(os.environ, BB_HOOK_SOCKET=h.sock), timeout=15)
            self.assertEqual(p.stdout.strip(), b"SAW")
            self.assertEqual(_failures(h)["since_start"], 0)

    def test_client_end_to_end_with_a_large_untrimmable_input(self):
        """tool_input (the Write content) is never trimmed, so it must survive whole."""
        with HubHarness(self.tmp, POST_TOOL) as h:
            payload = {"session_id": "e2e2", "tool_name": "Write", "tool_use_id": "t10",
                       "tool_input": {"file_path": "/tmp/f", "content": "w" * 2_500_000},
                       "tool_response": {"type": "create"}}
            p = subprocess.run([str(CLIENT), "claude", "PostToolUse"], input=json.dumps(payload).encode(),
                               capture_output=True, env=dict(os.environ, BB_HOOK_SOCKET=h.sock), timeout=15)
            self.assertEqual(p.stdout.strip(), b"SAW")
            self.assertEqual(_failures(h)["since_start"], 0)


def _client_module():
    loader = importlib.machinery.SourceFileLoader("bb_hook_under_test", str(CLIENT))
    spec = importlib.util.spec_from_loader("bb_hook_under_test", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class TestResponseTrimming(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bb = _client_module()

    def test_post_tool_natives_match_the_hooks_master(self):
        master = json.loads(MASTER.read_text())
        natives = {b["native"] for agent in master["agents"].values() for b in agent["bindings"]
                   if b.get("role") == "post_tool"}
        self.assertEqual(set(self.bb.POST_TOOL_NATIVES), natives)

    def test_small_result_is_untouched(self):
        payload = {"tool_name": "Bash", "tool_input": {"command": "ls"},
                   "tool_response": {"stdout": "a\nb\n", "exit_code": 0}}
        before = json.dumps(payload)
        self.assertEqual(json.dumps(self.bb.trim_payload("PostToolUse", payload)), before)

    def test_large_result_keeps_its_shape_and_accounts_for_the_body(self):
        body = {"error": "boom: file not found", "is_error": True, "success": False,
                "stdout": "o" * 500_000, "content": [{"type": "text", "text": "t" * 400_000}] * 50}
        expected = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
        payload = {"tool_name": "Bash", "tool_input": {"command": "x" * 5000}, "tool_response": dict(body)}
        out = self.bb.trim_payload("PostToolUseFailure", payload)
        self.assertEqual(out["tool_input"], {"command": "x" * 5000})        # sidecar input intact
        resp = out["tool_response"]
        self.assertEqual((resp["error"], resp["is_error"], resp["success"]), ("boom: file not found", True, False))
        self.assertLess(len(json.dumps(out)), 100_000)
        self.assertTrue(resp["stdout"].startswith("o" * 2048))
        self.assertEqual(resp["_bb_trimmed"], {"bytes": len(expected), "sha256": hashlib.sha256(expected).hexdigest()})
        self.assertLessEqual(len(resp["content"]), 20)

    def test_claude_adapter_still_sees_outcome_and_error_text(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent-hooks"))
        from clients.claude import _tool_error_text, _tool_outcome
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                   "tool_response": {"error": "exploded", "stdout": "s" * 300_000}}
        trimmed = self.bb.trim_payload("PostToolUse", json.loads(json.dumps(payload)))
        self.assertEqual(_tool_outcome(trimmed), _tool_outcome(payload))
        self.assertEqual(_tool_error_text(trimmed), _tool_error_text(payload))

    def test_non_post_tool_natives_and_other_keys_are_never_touched(self):
        payload = {"tool_input": {"content": "p" * 100_000}, "tool_response": "r" * 100_000, "prompt": "q" * 100_000}
        self.assertEqual(self.bb.trim_payload("PreToolUse", dict(payload)), payload)
        out = self.bb.trim_payload("PostToolUse", dict(payload))
        self.assertEqual(out["tool_input"], payload["tool_input"])
        self.assertEqual(out["prompt"], payload["prompt"])
        self.assertIsInstance(out["tool_response"], str)
        self.assertTrue(out["tool_response"].startswith("r" * 2048 + "...[+97952 chars trimmed]"))

    def test_string_and_list_responses_are_trimmed(self):
        out = self.bb.trim_payload("tool.post", {"result": ["a" * 40_000, "b" * 40_000]})
        self.assertIn("_bb_trimmed", out["result"][-1])
        self.assertEqual(len(out["result"][0]), 2048 + len("...[+37952 chars trimmed]"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
