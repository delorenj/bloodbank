"""bin/bb-emit --check for bloodbank.project.device.enroll (MOBI-60).

The dry run must derive what the validator demands: a command's envelope id is its command_id and its
idempotency_key is uuid5 over the device identity; a reply is caused by its command and carries the one
id per (command, state). Runs the real script, so what it prints is what a producer author sees.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
BB_EMIT = REPO / "bin" / "bb-emit"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
TYPE = "bloodbank.project.device.enroll"
HUB = ("--source", "urn:33god:service:mobile-deploy-hub", "--producer", "mobile-deploy-hub",
       "--service", "mobile-deploy-hub")


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"project.device.enroll.{name}.json").read_text())


def run(*args: str, data: dict) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("BLOODBANK_CORRELATION_ID", "BLOODBANK_CAUSATION_ID")}
    return subprocess.run([sys.executable, str(BB_EMIT), "--check", "--print-ids", *args],
                          input=json.dumps(data), capture_output=True, text=True, timeout=60, env=env)


def ids(proc: subprocess.CompletedProcess) -> dict:
    return json.loads(proc.stdout.strip().splitlines()[-1])


class BbEmitDeviceEnroll(unittest.TestCase):
    def test_command_derives_id_key_correlation_and_bucket(self):
        for name in ("command.android", "command.ios"):
            cmd = fixture(name)
            proc = run("--type", TYPE, "--kind", "command", "--command-id", cmd["command_id"], data=cmd["data"])
            with self.subTest(name):
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                got = ids(proc)
                self.assertEqual(got["id"], cmd["command_id"])
                self.assertEqual(got["idempotency_key"], cmd["idempotency_key"])
                self.assertEqual(got["correlationid"], cmd["command_id"])
                self.assertEqual(got["ordering_key"], cmd["ordering_key"])
                self.assertEqual(got["subject"], "bloodbank.cmd.project.device.enroll")
                self.assertIn("schema      yes", proc.stdout)

    def test_reply_derives_id_and_causation(self):
        for name in ("reply.pending", "reply.confirmed", "reply.failed", "reply.unavailable"):
            reply = fixture(name)
            proc = run("--type", TYPE, "--kind", "reply", *HUB, "--correlation", reply["correlationid"],
                       data=reply["data"])
            with self.subTest(name):
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                got = ids(proc)
                self.assertEqual(got["id"], reply["id"])
                self.assertEqual(got["subject"], "bloodbank.rpy.project.device.enroll")
                self.assertIn(f"causationid   {reply['data']['command_id']}", proc.stdout)
                self.assertIn("schema      yes", proc.stdout)

    def test_kind_dry_run_keeps_device_identity(self):
        cmd = fixture("command.android")
        for kind in ("phone", "tablet"):
            cmd["data"]["kind"] = kind
            proc = run("--type", TYPE, "--kind", "command", "--command-id", cmd["command_id"], data=cmd["data"])
            with self.subTest(kind=kind):
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertEqual(ids(proc)["idempotency_key"], cmd["idempotency_key"])
                self.assertIn("schema      yes", proc.stdout)

    def test_pairing_material_is_refused(self):
        cmd = fixture("command.android")
        cmd["data"]["pairing_code"] = "123456"
        proc = run("--type", TYPE, "--kind", "command", data=cmd["data"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("pairing", proc.stderr)

    def test_reply_from_another_producer_is_refused(self):
        reply = fixture("reply.confirmed")
        proc = run("--type", TYPE, "--kind", "reply", "--source", "urn:33god:service:holocene",
                   "--producer", "holocene", "--service", "holocene", data=reply["data"])
        self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
