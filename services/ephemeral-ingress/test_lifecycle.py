"""Isolated synthetic coverage for store, ingress and durable journal."""
import copy
import datetime as dt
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
import memory
import ownership
import store
import wire


class Policy:
    def __init__(self):
        self.received = []

    def authorize(self, caller, scope):
        return caller == "caller" and scope == {"operation": "test", "resource": {"kind": "none", "id": "none"}, "parameters": {}}

    def validate_command(self, envelope, actual_subject):
        return (type(envelope) is dict
                and set(envelope) == {"specversion", "id", "command_id", "subject", "type", "source", "time", "kind", "delivery", "actor", "idempotency_key", "data", "ephemeralproof"}
                and envelope["specversion"] == "1.0"
                and envelope["subject"] == actual_subject == "synthetic.command"
                and envelope["type"] == "synthetic.command"
                and envelope["source"] == "urn:synthetic:caller"
                and envelope["kind"] == "command"
                and envelope["delivery"] == "single_consumer"
                and envelope["actor"] == {"type": "service"}
                and type(envelope["idempotency_key"]) is str
                and 1 <= len(envelope["idempotency_key"]) <= 128)

    def still_fresh(self, envelope):
        return True

    def perform(self, scope, secret):
        self.received.append(bytes(secret))


class Lifecycle(unittest.TestCase):
    def setUp(self):
        if not memory.protected():
            memory.protect()
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"])
        self.path = Path(self.temp.name) / "journal.db"
        self.key = bytes(range(32))
        self.jkey = bytes(range(32, 64))
        self.j = journal.Journal(self.path, "consumer", {"journal1": self.jkey}, "journal1")
        self.policy = Policy()
        self.owner = ownership.OwnerLock(self.temp.name, "consumer")
        self.c = core.Core("consumer", "instance", "host", {"route": ("caller", lambda reply: reply == "private.reply")}, {"signer": ("caller", self.key)}, self.j, self.policy, owner=self.owner, max_age_seconds=60, ttl=1)
        self.c.active = True
        self.scope = {"operation": "test", "resource": {"kind": "none", "id": "none"}, "parameters": {}}

    def tearDown(self):
        self.c.close()
        self.j.close()
        self.owner.close()
        self.temp.cleanup()

    def submission(self):
        cid = str(uuid.uuid4())
        payload = bytearray(wire.canonical({"version": wire.VERSION, "command_id": cid, "consumer": "consumer", "instance": "instance", "host": "host", "scope": self.scope, "secret_b64": wire.b64encode(b"synthetic-test-input")}))
        response = self.c.submit("route", "private.reply", payload)
        self.assertEqual(set(payload), {0})
        self.assertEqual(response["status"], "ok")
        return cid, response["secret_handle"]

    def command(self, cid, handle, idem=None):
        envelope = {"specversion": "1.0", "type": "synthetic.command", "source": "urn:synthetic:caller", "time": dt.datetime.now(dt.timezone.utc).isoformat(), "kind": "command", "delivery": "single_consumer", "actor": {"type": "service"}, "id": cid, "command_id": cid, "subject": "synthetic.command", "idempotency_key": idem or cid, "data": {"scope": copy.deepcopy(self.scope), "secret_ref": {"version": wire.VERSION, "consumer": "consumer", "instance": "instance", "host": "host", "secret_handle": handle}}, "ephemeralproof": {"version": wire.VERSION, "key_id": "signer"}}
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
        self.assertTrue(all(x in ("success", None) for x in outcomes))
        self.assertIn("success", outcomes)
        self.assertEqual(self.policy.received, [b"synthetic-test-input"])

    def test_wrong_instance_no_claim_until_fencing_is_implemented(self):
        cid, handle = self.submission()
        command = self.command(cid, handle)
        command["data"]["secret_ref"]["instance"] = "old"
        del command["ephemeralproof"]["mac"]
        command["ephemeralproof"]["mac"] = wire.b64encode(wire._digest(self.key, wire.COMMAND_DOMAIN, command))
        self.assertIsNone(self.run_command(command))
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM executions").fetchone()[0], 0)
        self.assertIsNone(self.run_command(command))

    def test_fenced_owner_old_instance_records_unavailable_without_redemption(self):
        cid, handle = self.submission()
        command = self.command(cid, handle)
        self.owner.previous_fenced = lambda: True
        command["data"]["secret_ref"]["instance"] = "old"
        del command["ephemeralproof"]["mac"]
        command["ephemeralproof"]["mac"] = wire.b64encode(wire._digest(self.key, wire.COMMAND_DOMAIN, command))
        self.assertEqual(self.run_command(command), "secret_unavailable")
        self.assertEqual(self.run_command(command), "secret_unavailable")
        self.assertEqual(self.policy.received, [])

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

    def test_owner_loss_during_authorize_does_not_issue(self):
        self.policy.authorize = lambda caller, scope: (self.owner.close() or True)
        cid = str(uuid.uuid4())
        payload = bytearray(wire.canonical({"version": wire.VERSION, "command_id": cid, "consumer": "consumer", "instance": "instance", "host": "host", "scope": self.scope, "secret_b64": wire.b64encode(b"synthetic-test-input")}))
        self.assertIsNone(self.c.submit("route", "private.reply", payload))
        self.assertEqual(self.c.store.records, {})
        self.assertEqual(set(payload), {0})

    def test_owner_loss_during_effect_leaves_intent_unfinished(self):
        cid, handle = self.submission()
        command = self.command(cid, handle)
        self.policy.perform = lambda scope, secret: self.owner.close()
        self.assertIsNone(self.run_command(command))
        self.assertIsNone(self.j.db.execute("SELECT outcome FROM executions").fetchone()[0])

    def test_lost_lock_refuses_ingress_and_execution(self):
        cid, handle = self.submission()
        command = self.command(cid, handle)
        self.owner.close()
        self.assertIsNone(self.run_command(command))
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM executions").fetchone()[0], 0)
        payload = bytearray(b"{}")
        self.assertIsNone(self.c.submit("route", "private.reply", payload))
        self.assertEqual(set(payload), {0})

    def test_unfinished_journal_claim_survives_reopen(self):
        cid, handle = self.submission()
        command = self.command(cid, handle)
        self.assertEqual(self.j.claim(cid, cid, "caller", command), "claimed")
        self.j.close()
        self.j = journal.Journal(self.path, "consumer", {"journal1": self.jkey}, "journal1")
        self.c.journal = self.j
        self.assertEqual(self.run_command(command), "execution_uncertain")
        self.assertEqual(self.policy.received, [])

    def test_inflight_duplicate_remains_unacknowledged_until_terminal(self):
        entered, release = threading.Event(), threading.Event()
        def blocked(scope, secret):
            entered.set()
            release.wait(5)
        self.policy.perform = blocked
        cid, handle = self.submission()
        command = self.command(cid, handle)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.run_command, command)
                self.assertTrue(entered.wait(2))
                self.assertIsNone(self.run_command(command))
                self.assertIsNone(self.j.db.execute("SELECT outcome FROM executions").fetchone()[0])
                release.set()
                self.assertEqual(pending.result(timeout=3), "success")
                self.assertEqual(self.run_command(command), "success")
        finally:
            release.set()

    def test_blocked_action_does_not_block_store(self):
        entered, release = threading.Event(), threading.Event()
        def blocked(scope, secret):
            entered.set()
            release.wait(5)
        self.policy.perform = blocked
        cid, handle = self.submission()
        command = self.command(cid, handle)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.run_command, command)
                self.assertTrue(entered.wait(2))
                cid2, handle2 = self.submission()
                binding = ("caller", cid2, "consumer", "instance", "host", core.scope_bytes(self.scope))
                value = self.c.store.redeem(handle2, binding)
                self.assertIsNotNone(value)
                store.wipe(value)
                with self.assertRaises(ownership.OwnershipError):
                    ownership.OwnerLock(self.temp.name, "consumer")
                release.set()
                self.assertEqual(pending.result(timeout=3), "success")
        finally:
            release.set()

    def test_resigned_expired_and_open_envelope_rejected(self):
        cid, handle = self.submission()
        command = self.command(cid, handle)
        stale = copy.deepcopy(command)
        stale["time"] = "2020-01-01T00:00:00Z"
        del stale["ephemeralproof"]["mac"]
        stale["ephemeralproof"]["mac"] = wire.b64encode(wire._digest(self.key, wire.COMMAND_DOMAIN, stale))
        self.assertEqual(self.run_command(stale), "secret_unavailable")
        unknown = copy.deepcopy(command)
        unknown["unregistered"] = "x"
        del unknown["ephemeralproof"]["mac"]
        unknown["ephemeralproof"]["mac"] = wire.b64encode(wire._digest(self.key, wire.COMMAND_DOMAIN, unknown))
        self.assertEqual(self.run_command(unknown), "secret_unavailable")
        self.assertEqual(self.run_command(command), "success")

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
