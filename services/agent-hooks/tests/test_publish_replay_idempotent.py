"""A publisher the hub replays after a restart repeats none of its side effects (DW-55 review defect 2).

hook-hub hands every publisher BB_HOOK_EVENT_ID (uuid5 of the invocation id). A stopping hub spools a
publisher that was running and the next hub runs it AGAIN with the same id. Candystore stores an id once, but
JetStream and every other consumer, the session turn counter and the post-publish bookkeeping did not: the
replay of a publisher that had already begun its turn counted the turn twice and sent the event twice.

The session state now keeps a ledger of the steps one event id has applied (turn begun, before-publish,
published, post-publish), and a replay skips what is recorded. The wire carries Nats-Msg-Id so JetStream
drops what a kill between PUB and the ledger write sent twice.

Each test runs the real claude publisher as a subprocess against a fake NATS server that records frames.
"""
from __future__ import annotations

import base64
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
PUBLISH = HERE / "claude" / "publish.py"
EVENT_ID = "11111111-2222-5333-8444-555555555555"


class FakeNats:
    def __init__(self, headers: bool = True):
        self.frames: list[bytes] = []
        self.headers = headers
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            info = {"server_id": "x", "max_payload": 1048576, "headers": self.headers}
            conn.sendall(b"INFO " + json.dumps(info).encode() + b"\r\n")
            buf = b""
            while b"PING\r\n" not in buf:
                data = conn.recv(65536)
                if not data:
                    break
                buf += data
            else:
                self.frames.append(buf)
                if b"SUB " in buf:
                    inbox = buf.split(b"SUB ", 1)[1].split(b" ", 1)[0]
                    ack = b'{"stream":"BLOODBANK_EVENTS","seq":1}'
                    conn.sendall(b"MSG " + inbox + b" 1 " + str(len(ack)).encode() + b"\r\n" + ack + b"\r\n")
                else:
                    conn.sendall(b"PONG\r\n")
            conn.close()

    def published(self) -> list[bytes]:
        return [f for f in self.frames if b"\r\nPUB " in b"\r\n" + f or b"\r\nHPUB " in b"\r\n" + f]

    def close(self) -> None:
        self.sock.close()


def dead_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class ReplayIdempotent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.nats = FakeNats()
        self.addCleanup(self.nats.close)

    def run_publisher(self, hook="UserPromptSubmit", *, event_id=EVENT_ID, port=None, payload=None, env=None):
        payload = payload or {"session_id": "s1", "prompt": "hi", "hook_event_name": hook, "cwd": self.home}
        full = {**os.environ, "HOME": self.home, "XDG_STATE_HOME": self.home + "/st",
                "BLOODBANK_NATS_HOST": "127.0.0.1", "BLOODBANK_NATS_PORT": str(port or self.nats.port),
                "BB_HOOK_HUB": "off", "BB_HOOK_OWNERSHIP": self.home + "/none", "REDIS_URL": "redis://127.0.0.1:1",
                "BLOODBANK_ENABLED": "true", "BLOODBANK_ASM": "false", **(env or {})}
        full.pop("BB_HOOK_EVENT_ID", None)
        if event_id:
            full["BB_HOOK_EVENT_ID"] = event_id
        r = subprocess.run([sys.executable, str(PUBLISH), hook], input=json.dumps(payload).encode(), env=full,
                           capture_output=True, timeout=60, stdin=None)
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        return r

    def session(self) -> dict:
        files = list(Path(self.home, "st/33god/agent-hooks/claude/sessions").glob("*.json"))
        self.assertEqual(len(files), 1, files)
        return json.loads(files[0].read_text())

    def ids(self) -> list[bytes]:
        import re
        return [m.group(1) for f in self.nats.published() for m in [re.search(rb'"id": ?"([0-9a-f-]{36})"', f)] if m]

    def test_replay_of_a_completed_publisher_neither_recounts_the_turn_nor_resends(self):
        self.run_publisher()
        self.run_publisher()  # the replay of a publisher the stop interrupted just after it finished
        state = self.session()
        self.assertEqual(state["conversation_turn_number"], 1)
        self.assertEqual(state["current_turn_id"], "s1:turn:1")
        self.assertEqual(self.ids(), [EVENT_ID.encode()], "the replay must not send the event again")

    def test_replay_of_a_publisher_killed_after_its_turn_began_counts_once_and_publishes_once(self):
        self.run_publisher(port=dead_port())  # begin_turn ran, the transport failed: the kill window
        self.assertEqual(self.session()["conversation_turn_number"], 1)
        self.assertEqual(self.ids(), [])
        self.run_publisher()  # the replay reaches the broker
        self.assertEqual(self.session()["conversation_turn_number"], 1)
        self.assertEqual(self.ids(), [EVENT_ID.encode()])

    def test_agent_retry_reuses_complete_envelope_after_workspace_changes(self):
        payload = {"session_id": "s1", "tool_name": "Bash", "tool_input": {},
                   "hook_event_name": "PostToolUse", "cwd": self.home}
        self.run_publisher("PostToolUse", port=dead_port(), payload=payload)
        prepared = self.session()["prepared_publication"]["envelope"]
        self.assertEqual(prepared["project_kind"], "directory")
        expected = subprocess.run(["git", "-C", self.home, "rev-parse", "--show-toplevel"],
                                  capture_output=True, text=True)
        self.assertEqual(prepared["project"], expected.stdout.strip() if expected.returncode == 0 else self.home)
        payload["cwd"] = "/"
        self.run_publisher("PostToolUse", payload=payload)
        self.assertEqual(self.session()["prepared_publication"]["envelope"], prepared)
        frame, = self.nats.published()
        self.assertIn(json.dumps(prepared).encode(), frame)

    def test_old_producer_incomplete_ledger_is_durably_held(self):
        # Execute the actual BB-39 base producer, then model the older-format
        # missing-prepared crash state from its recorded output.
        import tarfile
        root = HERE.parents[1]
        archive = subprocess.run(["git", "archive", "602bad966f0a301c844ab96f706fe1d3ae5654d9",
                                  "services/agent-hooks"], cwd=root, capture_output=True, check=True).stdout
        old = Path(self.home, "old")
        old.mkdir()
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(old, filter="data")
        payload = {"session_id": "s1", "prompt": "hi", "hook_event_name": "UserPromptSubmit", "cwd": self.home}
        env = {**os.environ, "HOME": self.home, "XDG_STATE_HOME": self.home + "/st",
               "BLOODBANK_NATS_HOST": "127.0.0.1", "BLOODBANK_NATS_PORT": str(self.nats.port),
               "BB_HOOK_HUB": "off", "BB_HOOK_OWNERSHIP": self.home + "/none",
               "REDIS_URL": "redis://127.0.0.1:1", "BLOODBANK_ENABLED": "true",
               "BLOODBANK_ASM": "false", "BB_HOOK_EVENT_ID": EVENT_ID, "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run([sys.executable, str(old / "services/agent-hooks/claude/publish.py"), "UserPromptSubmit"],
                                input=json.dumps(payload).encode(), env=env, cwd=self.home, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        frame, = self.nats.published()
        prior, = [json.loads(line) for line in frame.split(b"\r\n") if line.startswith(b'{') and b'"specversion"' in line]
        self.assertEqual(prior["id"], EVENT_ID)
        self.assertEqual(prior["traceparent"], "00-00000000000000000000000000000000-0000000000000000-00")
        self.assertIn(f"Nats-Msg-Id: {EVENT_ID}".encode(), frame)
        path, = Path(self.home, "st/33god/agent-hooks/claude/sessions").glob("*.json")
        state = json.loads(path.read_text())
        state.pop("prepared_publication")
        state["replay_ledger"]["steps"] = [s for s in state["replay_ledger"]["steps"] if s not in ("published", "post")]
        state["last_event_id"] = ""
        legacy_bytes = json.dumps(state).encode()
        path.write_bytes(legacy_bytes)
        # The canonical report is what the hub journals; no reconstructed send.
        command = [sys.executable, str(HERE / "publish.py"), "--client", "claude", "--hook", "UserPromptSubmit", "--report"]
        def attempt():
            result = subprocess.run(command, input=json.dumps(payload).encode(), env=env, cwd=self.home,
                                    capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        report = attempt()
        self.assertEqual((report["status"], report["reason"], report["publish_status"], report["event_id"]),
                         ("failed", "legacy_envelope_unknown", "unknown", EVENT_ID))
        self.assertEqual(path.read_bytes(), legacy_bytes)
        hold = path.parent / "publication-holds" / f"{EVENT_ID}.json"
        held = hold.read_bytes()
        self.assertEqual(base64.b64decode(json.loads(held)["session_state_base64"]), legacy_bytes)
        self.assertEqual(len(self.nats.published()), 1)
        # A later healthy fact can advance the session without destroying the hold;
        # retrying the old ID must still refuse after the single-slot ledger moves.
        new_id = "22222222-2222-5333-8444-555555555555"
        self.run_publisher(event_id=new_id, payload=payload)
        self.assertEqual(len(self.nats.published()), 2)
        new_frame = self.nats.published()[1]
        new_event, = [json.loads(line) for line in new_frame.split(b"\r\n") if line.startswith(b'{') and b'"specversion"' in line]
        self.assertEqual(new_event["id"], new_id)
        self.assertNotIn("traceparent", new_event)
        self.assertEqual(attempt()["reason"], "legacy_envelope_unknown")
        self.assertEqual(len(self.nats.published()), 2)
        self.assertEqual(hold.read_bytes(), held)

    def test_new_fact_first_retains_other_incomplete_legacy_ledger(self):
        self.run_publisher(port=dead_port())
        path, = Path(self.home, "st/33god/agent-hooks/claude/sessions").glob("*.json")
        state = json.loads(path.read_text())
        state.pop("prepared_publication")
        original = json.dumps(state).encode()
        path.write_bytes(original)
        new_id = "22222222-2222-5333-8444-555555555555"
        self.run_publisher(event_id=new_id)
        hold = path.parent / "publication-holds" / f"{EVENT_ID}.json"
        self.assertEqual(base64.b64decode(json.loads(hold.read_text())["session_state_base64"]), original)
        self.run_publisher(event_id=EVENT_ID)
        self.assertEqual(self.ids(), [new_id.encode()])

    def test_prepared_legacy_envelope_retry_preserves_traceparent(self):
        payload = {"session_id": "s1", "tool_name": "Bash", "tool_input": {},
                   "hook_event_name": "PostToolUse", "cwd": self.home}
        self.run_publisher("PostToolUse", port=dead_port(), payload=payload)
        path, = Path(self.home, "st/33god/agent-hooks/claude/sessions").glob("*.json")
        state = json.loads(path.read_text())
        prepared = state["prepared_publication"]["envelope"]
        prepared["traceparent"] = "00-00000000000000000000000000000000-0000000000000000-00"
        path.write_text(json.dumps(state))
        self.run_publisher("PostToolUse", payload=payload)
        frame, = self.nats.published()
        wire = next(line for line in frame.split(b"\r\n") if line.startswith(b'{') and b'"specversion"' in line)
        self.assertEqual(wire, json.dumps(prepared).encode())
        self.assertEqual(self.session()["prepared_publication"]["envelope"], prepared)

    def test_new_stop_wire_reaches_turn_enricher_without_traceparent(self):
        import asyncio
        import importlib.util
        payload = {"session_id": "s1", "hook_event_name": "Stop", "cwd": self.home,
                   "last_assistant_message": "Completed the isolated task."}
        self.run_publisher("Stop", payload=payload)
        frame, = self.nats.published()
        source, = [json.loads(line) for line in frame.split(b"\r\n")
                   if line.startswith(b'{') and b'"specversion"' in line]
        self.assertEqual(source["type"], "bloodbank.conversation.turn.completed")
        self.assertNotIn("traceparent", source)
        spec = importlib.util.spec_from_file_location("bb40_turn_wire", HERE.parent / "turn-enricher" / "main.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        captured = []
        async def gate(_):
            return 200, {"answers": {"signal": {"noul": 0.9}}}, None
        async def publish(subject, body):
            captured.append((subject, json.loads(body)))
        worker = module.TurnEnricher(gate=gate, extract=None, publish=publish)
        self.assertEqual(asyncio.run(worker.handle(source)), "annotated")
        subject, derived = captured[0]
        self.assertEqual(subject, module.PUBLISH_SUBJECT)
        self.assertNotIn("traceparent", derived)
        self.assertEqual(derived["causationid"], source["id"])
        self.assertEqual(derived["correlationid"], source["correlationid"])

    def test_a_next_event_with_its_own_id_still_counts_its_own_turn(self):
        self.run_publisher()
        self.run_publisher(event_id="22222222-2222-5333-8444-555555555555")
        self.assertEqual(self.session()["conversation_turn_number"], 2)
        self.assertEqual(len(self.ids()), 2)

    def test_without_a_pinned_id_every_run_is_a_new_event(self):
        self.run_publisher(event_id=None)
        self.run_publisher(event_id=None)
        self.assertEqual(self.session()["conversation_turn_number"], 2)
        self.assertEqual(len(self.ids()), 2)

    def test_post_publish_bookkeeping_runs_once_on_a_replay(self):
        payload = {"session_id": "s1", "tool_name": "Bash", "tool_input": {}, "hook_event_name": "PostToolUse",
                   "cwd": self.home}
        self.run_publisher("PostToolUse", payload=payload)
        first = self.session()
        self.run_publisher("PostToolUse", payload=payload)
        second = self.session()
        self.assertEqual(second["tools_used"], first["tools_used"])
        self.assertEqual(second["turn_number"], first["turn_number"])
        self.assertEqual(len(self.ids()), 1)

    def test_the_wire_carries_the_event_id_as_nats_msg_id_when_the_server_has_headers(self):
        self.run_publisher()
        (frame,) = self.nats.published()
        self.assertIn(b"HPUB ", frame)
        self.assertIn(f"Nats-Msg-Id: {EVENT_ID}\r\n".encode(), frame)
        # the declared header and total sizes match what is on the wire
        line = next(l for l in frame.split(b"\r\n") if l.startswith(b"HPUB "))
        _, _, reply, hdr_len, total = line.split()
        self.assertTrue(reply.startswith(b"_INBOX."))
        body = frame.split(line + b"\r\n", 1)[1]
        raw = body.split(b"\r\nPING")[0]
        self.assertEqual(len(raw), int(total))
        self.assertTrue(raw[:int(hdr_len)].endswith(b"\r\n\r\n"))
        self.assertTrue(raw[int(hdr_len):].startswith(b"{"))

    def test_a_server_without_headers_gets_a_plain_pub(self):
        self.nats.close()
        self.nats = FakeNats(headers=False)
        self.addCleanup(self.nats.close)
        self.run_publisher()
        (frame,) = self.nats.published()
        self.assertNotIn(b"HPUB", frame)
        self.assertNotIn(b"Nats-Msg-Id", frame)

    def test_a_publisher_with_no_pinned_id_sends_a_plain_pub(self):
        self.run_publisher(event_id=None)
        (frame,) = self.nats.published()
        self.assertNotIn(b"HPUB", frame)

    def alert(self, **kw):
        payload = {"session_id": "s1", "hook_event_name": "Notification", "message": "needs you", "cwd": self.home}
        return self.run_publisher("Notification", payload=payload,
                                  env={"ZELLIJ_PANE_ID": "3", "ZELLIJ_SESSION_NAME": "z"}, **kw)

    def test_an_attention_alert_carries_the_pinned_id_and_a_replay_does_not_ring_twice(self):
        self.alert()
        self.alert()
        self.assertEqual(self.ids(), [EVENT_ID.encode()], "one alert, under the hub's id")

    def test_an_alert_without_a_pinned_id_keeps_a_fresh_id(self):
        self.alert(event_id=None)
        self.alert(event_id=None)
        ids = self.ids()
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])


if __name__ == "__main__":
    unittest.main()
