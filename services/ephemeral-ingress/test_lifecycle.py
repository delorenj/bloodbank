"""Isolated synthetic coverage for store, ingress and durable journal."""
import copy
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

import core
import journal
import store
import wire


class Policy:
    def __init__(self):
        self.received = []

    def authorize(self, caller, scope):
        return caller == "caller" and scope == {"operation": "test", "resource": {"kind": "none", "id": "none"}, "parameters": {}}

    def validate_command(self, envelope, actual_subject):
        return True

    def still_fresh(self, envelope):
        return True

    def perform(self, scope, secret):
        self.received.append(bytes(secret))


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"])
        self.path = Path(self.temp.name) / "journal.db"
        self.key = bytes(range(32))
        self.jkey = bytes(range(32, 64))
        self.j = journal.Journal(self.path, "consumer", {"journal1": self.jkey}, "journal1")
        self.policy = Policy()
        self.c = core.Core("consumer", "instance", "host", {"route": ("caller", lambda reply: reply == "private.reply")}, {"signer": ("caller", self.key)}, self.j, self.policy, ttl=1)
        self.c.active = True
        self.scope = {"operation": "test", "resource": {"kind": "none", "id": "none"}, "parameters": {}}

    def tearDown(self):
        self.c.close()
        self.j.close()
        self.temp.cleanup()

    def submission(self):
        cid = str(uuid.uuid4())
        payload = bytearray(wire.canonical({"version": wire.VERSION, "command_id": cid, "consumer": "consumer", "instance": "instance", "host": "host", "scope": self.scope, "secret_b64": wire.b64encode(b"synthetic-test-input")}))
        response = self.c.submit("route", "private.reply", payload)
        self.assertEqual(set(payload), {0})
        self.assertEqual(response["status"], "ok")
        return cid, response["secret_handle"]

    def command(self, cid, handle, idem=None):
        envelope = {"id": cid, "command_id": cid, "subject": "synthetic.command", "idempotency_key": idem or cid, "data": {"scope": copy.deepcopy(self.scope), "secret_ref": {"version": wire.VERSION, "consumer": "consumer", "instance": "instance", "host": "host", "secret_handle": handle}}, "ephemeralproof": {"version": wire.VERSION, "key_id": "signer"}}
        mac = wire._digest(self.key, wire.COMMAND_DOMAIN, envelope)
        envelope["ephemeralproof"]["mac"] = wire.b64encode(mac)
        return envelope

    def run_command(self, command):
        return self.c.execute("synthetic.command", wire.canonical(command))

    def test_real_core_round_trip_duplicate_and_journal_scrub(self):
        cid, handle = self.submission()
        command = self.command(cid, handle)
        self.assertEqual(self.run_command(command), "success")
        self.assertEqual(self.run_command(command), "success")
        self.assertEqual(self.policy.received, [b"synthetic-test-input"])
        self.j.db.execute("PRAGMA wal_checkpoint(FULL)")
        for file in Path(self.temp.name).iterdir():
            content = file.read_bytes()
            self.assertNotIn(handle.encode(), content)
            self.assertNotIn(b"synthetic-test-input", content)

    def test_invalid_binding_does_not_consume(self):
        cid, handle = self.submission()
        command = self.command(cid, handle)
        bad = copy.deepcopy(command)
        bad["data"]["scope"]["resource"]["id"] = "changed"
        del bad["ephemeralproof"]["mac"]
        bad["ephemeralproof"]["mac"] = wire.b64encode(wire._digest(self.key, wire.COMMAND_DOMAIN, bad))
        self.assertEqual(self.run_command(bad), "secret_unavailable")
        self.assertEqual(self.run_command(command), "success")

    def test_same_id_and_idempotency_conflicts(self):
        cid, handle = self.submission()
        command = self.command(cid, handle)
        self.assertEqual(self.run_command(command), "success")
        _, new_handle = self.submission()
        self.assertEqual(self.run_command(self.command(cid, new_handle)), "command_conflict")
        cid2, handle2 = self.submission()
        self.assertEqual(self.run_command(self.command(cid2, handle2, cid)), "command_conflict")

    def test_many_duplicate_deliveries_only_one_action(self):
        cid, handle = self.submission()
        command = self.command(cid, handle)
        with ThreadPoolExecutor(max_workers=12) as pool:
            outcomes = list(pool.map(self.run_command, [command] * 30))
        self.assertTrue(all(x in ("success", "execution_uncertain") for x in outcomes))
        self.assertEqual(self.policy.received, [b"synthetic-test-input"])

    def test_wrong_instance_no_claim_and_old_instance_after_fence(self):
        cid, handle = self.submission()
        command = self.command(cid, handle)
        command["data"]["secret_ref"]["instance"] = "old"
        del command["ephemeralproof"]["mac"]
        command["ephemeralproof"]["mac"] = wire.b64encode(wire._digest(self.key, wire.COMMAND_DOMAIN, command))
        self.assertIsNone(self.run_command(command))
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM executions").fetchone()[0], 0)
        self.assertEqual(self.c.execute("synthetic.command", wire.canonical(command), fenced_old=True), "secret_unavailable")

    def test_active_idle_expiry_and_atomic_store(self):
        s = store.Store(0.1, sweep_interval=0.02)
        try:
            value = bytearray(b"synthetic")
            handle, _ = s.put(value, ("correct",))
            self.assertIsNone(s.redeem(handle, ("wrong",)))
            time.sleep(0.2)
            self.assertEqual(value, bytearray(len(value)))
            self.assertIsNone(s.redeem(handle, ("correct",)))
            value = bytearray(b"synthetic")
            handle, _ = s.put(value, ("correct",))
            with ThreadPoolExecutor(max_workers=16) as pool:
                results = list(pool.map(lambda _: s.redeem(handle, ("correct",)), range(32)))
            self.assertEqual(sum(v is not None for v in results), 1)
        finally:
            s.close()

    def test_missing_reply_and_forged_signature(self):
        payload = bytearray(b"{}")
        self.assertIsNone(self.c.submit("route", "foreign", payload))
        cid, handle = self.submission()
        command = self.command(cid, handle)
        command["subject"] = "forged"
        self.assertEqual(self.run_command(command), "secret_unavailable")
        self.assertEqual(self.run_command(self.command(cid, handle)), "success")


if __name__ == "__main__":
    unittest.main()
