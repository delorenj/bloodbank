"""bin/bb-emit --id and --ack (MOBI-60).

--id fixes an event's envelope id; --ack publishes through JetStream (HPUB with Nats-Msg-Id) and succeeds
only on a PubAck from the stream that holds the kind's subjects. A fake NATS server stands in for the bus:
it answers INFO/PONG and acks each HPUB as the test tells it to, recording what arrived.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
BB_EMIT = REPO / "bin" / "bb-emit"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
HUB = ("--source", "urn:33god:service:mobile-deploy-hub", "--producer", "mobile-deploy-hub",
       "--service", "mobile-deploy-hub")
FACT_ID = "5d0f6e2a-9b1c-5d3e-8f40-a1b2c3d4e5f6"
ENROLLED = {"device_id": "res-pixel-lab", "device_name": "pixel-lab", "platform": "android", "host": "linux",
            "serial": "QAENROLL001", "model": "SM-S948U", "capabilities": ["android_wireless"], "deploy_target": False,
            "verified": True, "timestamp": "2026-12-10T12:00:00Z"}


class FakeNats:
    def __init__(self, answer):
        self.answer = answer  # (subject, headers) -> bytes payload of the reply MSG, or None for silence
        self.seen = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.client, args=(conn,), daemon=True).start()

    def client(self, conn):
        f = conn.makefile("rwb")
        f.write(b'INFO {"headers":true}\r\n')
        f.flush()
        subs = {}
        while True:
            line = f.readline()
            if not line:
                return
            if line.startswith(b"PING"):
                f.write(b"PONG\r\n")
            elif line.startswith(b"SUB "):
                _, subject, sid = line.split()
                subs[subject] = sid
            elif line.startswith(b"HPUB ") or line.startswith(b"PUB "):
                parts = line.split()
                total = int(parts[-1])
                hdr_len = int(parts[-2]) if line.startswith(b"HPUB ") else 0
                raw = f.read(total)
                f.read(2)
                headers, body = raw[:hdr_len].decode(), json.loads(raw[hdr_len:])
                self.seen.append({"op": parts[0].decode(), "subject": parts[1].decode(), "headers": headers, "body": body})
                reply = parts[2] if len(parts) >= (5 if parts[0] == b"HPUB" else 4) else None
                payload = self.answer(parts[1].decode(), headers) if reply is not None else None
                if payload is not None:
                    f.write(b"MSG " + reply + b" " + subs.get(reply, b"1") + b" " + str(len(payload)).encode() + b"\r\n" + payload + b"\r\n")
            f.flush()

    def close(self):
        self.sock.close()


def emit(port, *args, data):
    env = {k: v for k, v in os.environ.items() if k not in ("BLOODBANK_CORRELATION_ID", "BLOODBANK_CAUSATION_ID")}
    return subprocess.run([sys.executable, str(BB_EMIT), "--host", "127.0.0.1", "--port", str(port), "--strict", "--print-ids", *args],
                          input=json.dumps(data), capture_output=True, text=True, timeout=60, env=env)


class BbEmitAck(unittest.TestCase):
    def test_ack_publishes_with_msg_id_and_reports_the_pubAck(self):
        nats = FakeNats(lambda subject, headers: json.dumps({"stream": "BLOODBANK_EVENTS", "seq": 42}).encode())
        try:
            proc = emit(nats.port, "--type", "bloodbank.project.device.enrolled", *HUB, "--id", FACT_ID, "--ack", data=ENROLLED)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ids = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual((ids["id"], ids["stream"], ids["seq"], ids["duplicate"]), (FACT_ID, "BLOODBANK_EVENTS", 42, False))
            [sent] = nats.seen
            self.assertEqual(sent["op"], "HPUB")
            self.assertEqual(sent["subject"], "bloodbank.evt.project.device.enrolled")
            self.assertIn(f"Nats-Msg-Id: {FACT_ID}", sent["headers"])
            self.assertEqual(sent["body"]["id"], FACT_ID)
        finally:
            nats.close()

    def test_a_duplicate_ack_is_success(self):
        nats = FakeNats(lambda s, h: json.dumps({"stream": "BLOODBANK_EVENTS", "seq": 42, "duplicate": True}).encode())
        try:
            proc = emit(nats.port, "--type", "bloodbank.project.device.enrolled", *HUB, "--id", FACT_ID, "--ack", data=ENROLLED)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(proc.stdout.strip().splitlines()[-1])["duplicate"])
            self.assertIn("duplicate", proc.stderr)
        finally:
            nats.close()

    def test_an_error_ack_or_the_wrong_stream_fails_strict(self):
        for payload in ({"error": {"code": 503, "description": "no space"}}, {"stream": "BLOODBANK_COMMANDS", "seq": 1}):
            nats = FakeNats(lambda s, h, p=payload: json.dumps(p).encode())
            try:
                proc = emit(nats.port, "--type", "bloodbank.project.device.enrolled", *HUB, "--ack", data=ENROLLED)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("NOT published", proc.stderr)
            finally:
                nats.close()

    def test_a_reply_acks_from_the_commands_stream_with_its_derived_id(self):
        reply = json.loads((FIXTURES / "project.device.enroll.reply.pending.json").read_text())["data"]
        nats = FakeNats(lambda s, h: json.dumps({"stream": "BLOODBANK_COMMANDS", "seq": 7}).encode())
        try:
            proc = emit(nats.port, "--type", "bloodbank.project.device.enroll", "--kind", "reply", *HUB, "--ack", data=reply)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ids = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertIn(f"Nats-Msg-Id: {ids['id']}", nats.seen[0]["headers"])
        finally:
            nats.close()

    def test_without_ack_it_is_a_core_pub_as_before(self):
        nats = FakeNats(lambda s, h: None)
        try:
            proc = emit(nats.port, "--type", "bloodbank.project.device.enrolled", *HUB, data=ENROLLED)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(nats.seen[0]["op"], "PUB")
            self.assertNotIn("stream", json.loads(proc.stdout.strip().splitlines()[-1]))
        finally:
            nats.close()

    def test_id_is_for_events_only_and_must_be_a_uuid(self):
        reply = json.loads((FIXTURES / "project.device.enroll.reply.pending.json").read_text())["data"]
        nats = FakeNats(lambda s, h: None)
        try:
            self.assertEqual(emit(nats.port, "--type", "bloodbank.project.device.enroll", "--kind", "reply", *HUB, "--id", FACT_ID, data=reply).returncode, 1)
            self.assertEqual(emit(nats.port, "--type", "bloodbank.project.device.enrolled", *HUB, "--id", "nope", data=ENROLLED).returncode, 1)
            self.assertEqual(nats.seen, [])
        finally:
            nats.close()


if __name__ == "__main__":
    unittest.main()
