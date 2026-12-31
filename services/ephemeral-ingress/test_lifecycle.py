"""Isolated synthetic coverage for store, ingress and durable journal."""
import copy
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

import core
import journal
import memory
import ownership
import store
import testkit
import wire


class Lifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = tempfile.TemporaryDirectory()
        cls.schemas = testkit.schema_tree(cls.tree.name)
        if not memory.protected():
            memory.protect()

    @classmethod
    def tearDownClass(cls):
        cls.tree.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "journal.db"
        self.effects = testkit.Effects()
        self.contract = self.effects.contract(self.schemas)
        self.j, self.owner, self.c = self.start("instance")

    def start(self, instance):
        j = journal.Journal(self.path, "consumer", {"journal1": testkit.JOURNAL_KEY}, "journal1")
        owner = ownership.OwnerLock(self.temp.name, "consumer")
        c = core.Core("consumer", instance, "host", {"route": ("caller", lambda reply: reply == "private.reply")}, {"signer": ("caller", testkit.SIGNING_KEY)}, j, self.contract, owner=owner, fence=testkit.fence(), max_age_seconds=60, ttl=5)
        c.activate()
        return j, owner, c

    def stop(self):
        self.c.close()
        self.owner.release()
        self.j.close()

    def tearDown(self):
        self.stop()
        self.temp.cleanup()

    def submission(self):
        cid, payload = testkit.request(instance=self.c.instance)
        response = self.c.submit("route", "private.reply", payload)
        self.assertEqual(set(payload), {0})
        self.assertEqual(response["status"], "ok")
        return cid, response["secret_handle"]

    def run_command(self, command):
        return self.c.execute(testkit.SUBJECT, wire.canonical(command))

    def rows(self):
        return self.j.db.execute("SELECT outcome FROM executions").fetchall()

    def test_real_core_round_trip_duplicate_and_journal_scrub(self):
        cid, handle = self.submission()
        command = testkit.command(cid, handle)
        self.assertEqual(self.run_command(command), "success")
        self.assertEqual(self.run_command(command), "success")
        self.assertEqual(self.effects.received, [testkit.SECRET])
        self.j.db.execute("PRAGMA wal_checkpoint(FULL)")
        for file in Path(self.temp.name).iterdir():
            content = file.read_bytes()
            self.assertNotIn(handle.encode(), content)
            self.assertNotIn(testkit.SECRET, content)

    def test_same_id_and_idempotency_conflicts(self):
        cid, handle = self.submission()
        command = testkit.command(cid, handle)
        self.assertEqual(self.run_command(command), "success")
        _, new_handle = self.submission()
        self.assertEqual(self.run_command(testkit.command(cid, new_handle)), "command_conflict")
        cid2, handle2 = self.submission()
        self.assertEqual(self.run_command(testkit.command(cid2, handle2, idem=cid)), "command_conflict")

    def test_many_duplicate_deliveries_only_one_action(self):
        cid, handle = self.submission()
        command = testkit.command(cid, handle)
        with ThreadPoolExecutor(max_workers=12) as pool:
            outcomes = list(pool.map(self.run_command, [command] * 30))
        self.assertTrue(all(x in ("success", None) for x in outcomes))
        self.assertIn("success", outcomes)
        self.assertEqual(self.effects.received, [testkit.SECRET])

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

    def test_inflight_duplicate_remains_unacknowledged_until_terminal(self):
        entered, release = threading.Event(), threading.Event()
        def blocked(scope, secret):
            entered.set()
            release.wait(5)
        self.effects.perform = blocked
        cid, handle = self.submission()
        command = testkit.command(cid, handle)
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
        self.effects.perform = blocked
        cid, handle = self.submission()
        command = testkit.command(cid, handle)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.run_command, command)
                self.assertTrue(entered.wait(2))
                cid2, handle2 = self.submission()
                binding = ("caller", cid2, "consumer", "instance", "host", core.scope_bytes(testkit.SCOPE))
                value = self.c.store.redeem(handle2, binding)
                self.assertIsNotNone(value)
                store.wipe(value)
                with self.assertRaises(ownership.OwnershipError):
                    ownership.OwnerLock(self.temp.name, "consumer")
                release.set()
                self.assertEqual(pending.result(timeout=3), "success")
        finally:
            release.set()

    def test_changed_effect_scope_is_refused_even_when_signed_and_does_not_consume(self):
        cid, handle = self.submission()
        command = testkit.command(cid, handle)
        self.effects.authorize = lambda caller, scope: True  # so only the stored binding can refuse
        for change in (lambda s: s["resource"].update(id="other-device"), lambda s: s["parameters"].update(port=37001),
                       lambda s: s["parameters"].update(address="other.local")):
            bad = copy.deepcopy(command)
            change(bad["data"]["scope"])
            self.assertEqual(self.run_command(testkit.sign(bad)), "secret_unavailable")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.run_command(command), "success")

    def test_unsigned_metadata_changes_are_refused_before_any_claim(self):
        cid, handle = self.submission()
        command = testkit.command(cid, handle)
        for field, value in (("time", "2026-01-01T00:00:00Z"), ("type", "x"), ("subject", "x"), ("source", "urn:other"),
                             ("actor", {"type": "service", "agent_id": "other"}), ("id", "x"), ("command_id", "x"),
                             ("delivery", "x"), ("idempotency_key", "x"), ("correlationid", cid)):
            with self.subTest(field):
                self.assertEqual(self.run_command(dict(command, **{field: value})), "secret_unavailable")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.run_command(command), "success")

    def test_a_refused_command_never_runs_later(self):
        stale, early, unauthorized = (testkit.command(*self.submission()) for _ in range(3))
        stale, early = testkit.sign(dict(stale, time="2020-01-01T00:00:00Z")), testkit.sign(dict(early, time="2100-01-01T00:00:00Z"))
        self.effects.authorize = lambda caller, scope: False
        for command in (stale, early, unauthorized):
            self.assertEqual(self.run_command(command), "secret_unavailable")
        self.assertEqual(self.c.store.records, {})
        # Its time comes, and the target is back: the caller was already told to start again.
        self.effects.authorize = lambda caller, scope: True
        self.c.fresh = lambda value: True
        for command in (stale, early, unauthorized):
            self.assertEqual(self.run_command(command), "secret_unavailable")
        self.assertEqual((self.rows(), self.effects.received), ([("secret_unavailable",)] * 3, []))

    def test_signed_open_and_misaddressed_commands_are_refused(self):
        cid, handle = self.submission()
        command = testkit.command(cid, handle)
        self.assertEqual(self.run_command(testkit.sign(dict(command, unregistered="x"))), "secret_unavailable")
        self.assertEqual(self.c.execute("bloodbank.cmd.project.device.enroll", wire.canonical(command)), "secret_unavailable")
        for junk in (b"", b"[]", b"{}", b"\xff", b'{"command_id":1}'):
            self.assertEqual(self.c.execute(testkit.SUBJECT, junk), "secret_unavailable")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.run_command(command), "success")

    def test_ingress_refuses_foreign_replies_routes_callers_and_open_scopes(self):
        for route, reply in (("route", "foreign"), ("route", ""), ("other", "private.reply")):
            _, payload = testkit.request()
            self.assertIsNone(self.c.submit(route, reply, payload))
            self.assertEqual(set(payload), {0})
        opened = copy.deepcopy(testkit.SCOPE)
        opened["parameters"]["note"] = "x"
        self.effects.authorize = lambda caller, scope: True
        cid, payload = testkit.request(scope=opened)
        self.assertEqual(self.c.submit("route", "private.reply", payload), {"version": wire.VERSION, "status": "error", "code": "ingress_rejected", "retryable": False, "command_id": cid})
        self.effects.authorize = lambda caller, scope: False
        _, payload = testkit.request()
        self.assertEqual(self.c.submit("route", "private.reply", payload)["code"], "ingress_rejected")
        self.assertEqual(self.c.store.records, {})

    def test_not_admitting_is_unavailable_and_stores_nothing(self):
        self.c.admitting = False
        _, payload = testkit.request()
        response = self.c.submit("route", "private.reply", payload)
        self.assertEqual((response["code"], response["retryable"]), ("ingress_unavailable", True))
        self.assertEqual(self.c.store.records, {})

    def test_no_core_without_this_consumers_fence(self):
        for fence in (None, object(), testkit.fence("other")):
            with self.assertRaises(ValueError):
                core.Core("consumer", "x", "host", {}, {}, self.j, self.contract, owner=self.owner, fence=fence, max_age_seconds=60)

    def test_old_instance_ends_without_redemption(self):
        cid, handle = self.submission()
        command = testkit.command(cid, handle, instance="old")
        self.assertEqual(self.run_command(command), "secret_unavailable")
        self.assertEqual(self.run_command(command), "secret_unavailable")
        self.assertEqual(self.rows(), [("secret_unavailable",)])
        self.assertEqual(self.effects.received, [])

    def test_recorded_outcome_outlives_freshness_and_authorization(self):
        done, open_claim, fresh = (testkit.command(*self.submission()) for _ in range(3))
        self.assertEqual(self.run_command(done), "success")
        self.assertEqual(self.j.claim(open_claim["command_id"], open_claim["idempotency_key"], "caller", open_claim), "claimed")
        self.c.fresh = lambda value: False
        self.effects.authorize = lambda caller, scope: False
        self.assertEqual(self.run_command(done), "success")
        self.assertEqual(self.run_command(open_claim), "execution_uncertain")
        self.assertEqual(self.run_command(fresh), "secret_unavailable")
        self.assertEqual(self.run_command(testkit.sign(dict(done, source="urn:changed"))), "command_conflict")
        self.assertEqual(self.effects.received, [testkit.SECRET])

    def test_replacement_owner_honours_every_earlier_record(self):
        done, open_claim, never = (testkit.command(*self.submission()) for _ in range(3))
        self.assertEqual(self.run_command(done), "success")
        self.assertEqual(self.j.claim(open_claim["command_id"], open_claim["idempotency_key"], "caller", open_claim), "claimed")
        self.stop()
        self.j, self.owner, self.c = self.start("instance2")
        self.assertEqual(self.run_command(done), "success")
        self.assertEqual(self.run_command(open_claim), "execution_uncertain")
        self.assertEqual(self.run_command(never), "secret_unavailable")
        self.assertEqual(self.effects.received, [testkit.SECRET])

    def test_journal_refuses_a_superseded_owner_and_a_reused_instance(self):
        cid, handle = self.submission()
        command = testkit.command(cid, handle)
        later = journal.Journal(self.path, "consumer", {"journal1": testkit.JOURNAL_KEY}, "journal1")
        try:
            with self.assertRaises(journal.StaleOwner):
                later.claim(cid, cid, "caller", command)
            with self.assertRaises(ValueError):
                later.activate("instance")

            def superseded_mid_action(scope, secret):
                later.activate("instance2")
            self.effects.perform = superseded_mid_action
            self.assertIsNone(self.run_command(command))
            self.assertEqual(self.rows(), [(None,)])
            self.assertIsNone(self.run_command(testkit.command(*self.submission())))
            self.assertEqual(len(self.rows()), 1)
        finally:
            later.close()

    def test_owner_loss_during_authorize_does_not_issue(self):
        self.effects.authorize = lambda caller, scope: (self.owner.revoke() or True)
        _, payload = testkit.request()
        self.assertIsNone(self.c.submit("route", "private.reply", payload))
        self.assertEqual(self.c.store.records, {})
        self.assertEqual(set(payload), {0})

    def test_owner_loss_before_action_never_acts(self):
        cid, handle = self.submission()
        calls = []

        def authorize(caller, scope):
            calls.append(1)
            if len(calls) == 2:  # the re-check just before the action
                self.owner.revoke()
            return True
        self.effects.authorize = authorize
        self.assertIsNone(self.run_command(testkit.command(cid, handle)))
        self.assertEqual(self.effects.received, [])
        self.assertEqual(self.rows(), [(None,)])

    def test_owner_loss_during_effect_leaves_intent_and_keeps_the_lock(self):
        cid, handle = self.submission()

        def perform(scope, secret):
            self.assertFalse(self.owner.release(timeout=0.05))
            with self.assertRaises(ownership.OwnershipError):
                ownership.OwnerLock(self.temp.name, "consumer")
            self.effects.received.append(b"ran")
        self.effects.perform = perform
        self.assertIsNone(self.run_command(testkit.command(cid, handle)))
        self.assertEqual(self.effects.received, [b"ran"])
        self.assertEqual(self.rows(), [(None,)])

    def test_lost_ownership_refuses_ingress_and_execution(self):
        cid, handle = self.submission()
        self.owner.revoke()
        self.assertIsNone(self.run_command(testkit.command(cid, handle)))
        self.assertEqual(self.rows(), [])
        _, payload = testkit.request()
        self.assertIsNone(self.c.submit("route", "private.reply", payload))
        self.assertEqual(set(payload), {0})

    def test_failed_action_is_uncertain_wiped_and_never_rerun(self):
        kept = []

        def perform(scope, secret):
            kept.append(secret)
            raise RuntimeError(bytes(secret))
        self.effects.perform = perform
        cid, handle = self.submission()
        command = testkit.command(cid, handle)
        with self.assertNoLogs(level=logging.DEBUG):
            self.assertEqual(self.run_command(command), "execution_uncertain")
            self.assertEqual(self.run_command(command), "execution_uncertain")
        self.assertEqual(len(kept), 1)
        self.assertEqual(set(kept[0]), {0})


if __name__ == "__main__":
    unittest.main()
