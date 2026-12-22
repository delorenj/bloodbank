"""Disposable tests for the isolated native intake execution guard."""
import multiprocessing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from intake_execution import Finding, IntakeExecution, Lookup


def until(seconds=2):
    return time.monotonic() + seconds


def unknown(_id, _generation):
    return Lookup(Finding.UNKNOWN)


def child_attempt(db, locks, entered, release, out):
    guard = IntakeExecution(db, locks)
    def effect(operation_id, generation):
        entered.set()
        release.wait(5)
        return "child"
    result = guard.run("same", until(4), effect, unknown)
    out.put((result.status, result.value))


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "state.sqlite")
        self.locks = str(Path(self.tmp.name) / "locks")
        self.guard = IntakeExecution(self.db, self.locks)

    def run_guard(self, op, effect, lookup=unknown, seconds=2):
        return self.guard.run(op, until(seconds), effect, lookup)

    def test_identity_pending_before_effect_and_terminal_replay(self):
        seen = []
        def effect(op, gen):
            with closing(sqlite3.connect(self.db)) as db:
                seen.append(db.execute("select operation_id,generation,status from intake_attempts where operation_id=?", (op,)).fetchone())
            return {"ticket": "same text"}
        for op in ("first", "second"):
            self.assertEqual(self.run_guard(op, effect).status, "done")
        self.assertEqual(seen, [("first", 1, "pending"), ("second", 1, "pending")])
        self.assertEqual(self.run_guard("first", lambda *_: self.fail("replayed effect")).value, {"ticket": "same text"})
        for missing in (None, "", 123):
            self.assertEqual(self.run_guard(missing, lambda *_: self.fail("missing id effect")).status, "skipped")

    def test_timeout_unknown_restart_and_late_success(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        def effect(*_):
            entered.set()
            release.wait(3)
            finished.set()
            return "created"
        try:
            result = self.run_guard("one", effect, seconds=.3)
            self.assertEqual(result.status, "pending")
            self.assertTrue(entered.is_set())
            reopened = IntakeExecution(self.db, self.locks)
            lookups = []
            def lookup(op, gen):
                lookups.append((op, gen))
                return Lookup(Finding.UNKNOWN)
            self.assertEqual(reopened.run("one", until(), lambda *_: self.fail("duplicate"), lookup).status, "pending")
            self.assertEqual(lookups, [("one", 1)])
            release.set()
            self.assertTrue(finished.wait(1))
            # Observe the worker's durable write without contending through the
            # guard's schema initialization on every poll.
            end = until()
            while time.monotonic() < end:
                with closing(sqlite3.connect(self.db)) as db:
                    row = db.execute("select status from intake_attempts where operation_id='one'").fetchone()
                if row[0] == "done":
                    break
                time.sleep(.01)
            self.assertEqual(row[0], "done")
            result = reopened.run("one", until(), lambda *_: self.fail("duplicate"), unknown)
            self.assertEqual((result.status, result.value), ("done", "created"))
        finally:
            release.set()

    def test_fenced_retry_and_late_old_result_cannot_overwrite(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        def old(*_):
            entered.set()
            release.wait(3)
            finished.set()
            return "old"
        try:
            self.assertEqual(self.run_guard("one", old, seconds=.3).status, "pending")
            self.assertTrue(entered.is_set())
            # This fake asserts an external fence; a mere absence is not sufficient.
            r = self.run_guard("one", lambda op, gen: [op, gen], lambda *_: Lookup(Finding.RETRY_SAFE))
            self.assertEqual((r.status, r.value, r.generation), ("done", ["one", 2], 2))
            release.set()
            self.assertTrue(finished.wait(1))
            time.sleep(.05)
            r = self.run_guard("one", lambda *_: self.fail("duplicate"))
            self.assertEqual((r.status, r.value, r.generation), ("done", ["one", 2], 2))
        finally:
            release.set()

    def test_lookup_commit_races_late_effect_and_cannot_report_stale_value(self):
        effect_entered, effect_release = threading.Event(), threading.Event()
        lookup_entered, lookup_release = threading.Event(), threading.Event()
        def effect(*_):
            effect_entered.set()
            effect_release.wait(3)
            return "actual"
        def lookup(*_):
            lookup_entered.set()
            lookup_release.wait(3)
            return Lookup(Finding.COMMITTED, "stale")
        box = []
        try:
            self.assertEqual(self.run_guard("one", effect, seconds=.3).status, "pending")
            self.assertTrue(effect_entered.is_set())
            thread = threading.Thread(target=lambda: box.append(self.run_guard("one", lambda *_: self.fail("duplicate"), lookup)))
            thread.start()
            self.assertTrue(lookup_entered.wait(2))
            effect_release.set()
            end = until()
            while time.monotonic() < end:
                with closing(sqlite3.connect(self.db)) as db:
                    row = db.execute("select status from intake_attempts where operation_id='one'").fetchone()
                if row[0] == "done":
                    break
                time.sleep(.005)
            self.assertEqual(row[0], "done")
            lookup_release.set()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(box[0].status, "pending")
            self.assertEqual(self.run_guard("one", lambda *_: self.fail("duplicate")).value, "actual")
        finally:
            effect_release.set()
            lookup_release.set()

    def test_reconcile_committed_and_callback_exception_remains_pending(self):
        def fails(*_):
            raise RuntimeError("lost reply")
        self.assertEqual(self.run_guard("one", fails).status, "unavailable")
        r = self.run_guard("one", lambda *_: self.fail("duplicate"), lambda *_: Lookup(Finding.COMMITTED, "found"))
        self.assertEqual((r.status, r.value), ("done", "found"))
        self.assertEqual(self.run_guard("one", fails).value, "found")

    def test_lookup_stall_competitor_and_sqlite_contention_are_bounded(self):
        self.run_guard("one", lambda *_: (_ for _ in ()).throw(RuntimeError()))
        entered, release = threading.Event(), threading.Event()
        def lookup(*_):
            entered.set()
            release.wait(3)
            return Lookup(Finding.UNKNOWN)
        try:
            start = time.monotonic()
            self.assertEqual(self.run_guard("one", lambda *_: self.fail("effect"), lookup, .07).status, "pending")
            self.assertLess(time.monotonic() - start, .5)
            self.assertTrue(entered.is_set())
            start = time.monotonic()
            self.assertEqual(self.run_guard("one", lambda *_: self.fail("effect"), seconds=.1).status, "pending")
            self.assertLess(time.monotonic() - start, .5)
        finally:
            release.set()
        with closing(sqlite3.connect(self.db, timeout=0)) as db:
            db.execute("begin exclusive")
            result = self.run_guard("locked", lambda *_: self.fail("effect under contention"), seconds=.2)
            self.assertIn(result.status, ("unavailable", "pending"))
        self.assertEqual(self.run_guard("locked", lambda *_: "ok").status, "done")

    def test_process_concurrency_interruption_and_restart(self):
        ctx = multiprocessing.get_context("spawn")
        entered, release, out = ctx.Event(), ctx.Event(), ctx.Queue()
        child = ctx.Process(target=child_attempt, args=(self.db, self.locks, entered, release, out))
        child.start()
        try:
            self.assertTrue(entered.wait(5))
            looked = []
            def look(op, gen):
                looked.append((op, gen))
                return Lookup(Finding.UNKNOWN)
            r = self.run_guard("same", lambda *_: self.fail("duplicate"), look)
            self.assertEqual(r.status, "pending")
            self.assertEqual(looked, [("same", 1)])
            child.terminate()
            child.join(3)
            self.assertFalse(child.is_alive())
            reopened = IntakeExecution(self.db, self.locks)
            self.assertEqual(reopened.run("same", until(), lambda *_: self.fail("duplicate"), look).status, "pending")
            r = reopened.run("same", until(), lambda *_: self.fail("duplicate"), lambda *_: Lookup(Finding.COMMITTED, "recovered"))
            self.assertEqual((r.status, r.value), ("done", "recovered"))
        finally:
            if child.is_alive():
                child.terminate()
                child.join(3)
            out.close()

    def test_thread_start_and_construction_fail_open_preserve_pending(self):
        calls = []
        def lost(op, generation):
            calls.append((op, generation))
            raise RuntimeError("lost response")
        self.assertEqual(self.run_guard("one", lost).status, "unavailable")
        with closing(sqlite3.connect(self.db)) as db:
            before = db.execute("SELECT * FROM intake_attempts").fetchall()
        self.assertEqual(before, [("one", 1, "pending", None)])
        effect = mock.Mock()
        lookup = mock.Mock(return_value=Lookup(Finding.RETRY_SAFE))
        with mock.patch("threading.Thread.start", side_effect=RuntimeError("can't start new thread")):
            self.assertEqual(self.run_guard("one", effect, lookup).status, "unavailable")
            self.assertEqual(self.run_guard("new", effect, lookup).status, "unavailable")
        with mock.patch("threading.Thread", side_effect=RuntimeError("construction failed")):
            self.assertEqual(self.run_guard("one", effect, lookup).status, "unavailable")
        with mock.patch("threading.Thread.start", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_guard("one", effect, lookup)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT * FROM intake_attempts").fetchall(), before)
        effect.assert_not_called()
        lookup.assert_not_called()
        seen = []
        def reconcile(op, generation):
            seen.append((op, generation))
            return Lookup(Finding.UNKNOWN)
        reopened = IntakeExecution(self.db, self.locks)
        self.assertEqual(reopened.run("one", until(), effect, reconcile).status, "pending")
        self.assertEqual(seen, [("one", 1)])
        effect.assert_not_called()
        self.assertEqual(calls, [("one", 1)])

    def test_expired_deadline_and_persistence_failure_do_not_effect(self):
        self.assertEqual(self.guard.run("x", time.monotonic()-1, lambda *_: self.fail("effect"), unknown).status, "pending")
        bad = IntakeExecution(str(Path(self.tmp.name) / "missing" / "db"), self.locks)
        self.assertEqual(bad.run("x", until(), lambda *_: self.fail("effect"), unknown).status, "unavailable")
        self.assertFalse(os.path.exists(self.db))


if __name__ == "__main__":
    unittest.main()
