#!/usr/bin/env python3
"""Disposable SQLite/private runtime/fake-px tests. No live writes or services."""
import copy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("bb37_desk", Path(__file__).with_name("check.py"))
assert SPEC is not None and SPEC.loader is not None
D = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(D)
T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
ACTOR = "12345678-1234-4234-8234-123456789abc"
PIN = {"journal": "test", "source_files": "test", "route": "test"}


class DeskTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bb37-observation-unit-", dir=os.environ["TMPDIR"])
        self.base = Path(self.tmp.name)
        self.runtime = self.base / "runtime"
        self.dbpath = self.base / "receipts.sqlite3"
        self.db = sqlite3.connect(self.dbpath)
        self.db.executescript("""
          CREATE TABLE invocations(invocation_id TEXT PRIMARY KEY, cli TEXT, native TEXT, role TEXT,
            session_id TEXT,identity_kind TEXT,received_at TEXT,status TEXT);
          CREATE INDEX invocation_recent ON invocations(received_at DESC);
          CREATE TABLE executions(invocation_id TEXT,handler_id TEXT,status TEXT,reason TEXT,
            finished_at TEXT,exit_code INTEGER,PRIMARY KEY(invocation_id,handler_id));
        """)
        self.add("anchor", T0 - timedelta(seconds=1), handlers=())
        self.config = D.initialize(self.runtime, self.dbpath, ACTOR, source_pin=PIN, start=T0)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def add(self, iid, received, *, cli="claude", native="PostToolUse", session="native-session",
            handlers=None, status="succeeded", reason="handler_completed", invocation_status="succeeded"):
        handlers = D.HANDLERS if handlers is None else handlers
        self.db.execute("INSERT INTO invocations VALUES(?,?,?,?,?,?,?,?)",
                        (iid, cli, native, "post_tool", session, "generated", D.iso(received), invocation_status))
        for handler in handlers:
            self.db.execute("INSERT INTO executions VALUES(?,?,?,?,?,?)",
                            (iid, handler, status, reason, D.iso(received + timedelta(seconds=1)) if status in D.TERMINAL else None, 0))
        self.db.commit()

    def sample(self, hours: float = 1, **kwargs):
        return D.sample_once(self.runtime, self.config,
                             at=T0 + timedelta(hours=hours, seconds=D.SETTLE_S), source_pin=PIN, **kwargs)

    def all_day(self):
        for hour in range(1, 25):
            self.sample(hour)

    def proof(self, recorded=None, cli="claude"):
        recorded = recorded or T0 + timedelta(hours=24)
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        rows = [r for r in state["rows"].values() if r["cli"] == cli and not r["fixture"]
                and r["session"] == D.identity("native-session") and r["status"] in D.TERMINAL]
        spans, hooks = [], {}
        for row in rows:
            iid = self.db.execute("SELECT invocation_id FROM invocations WHERE rowid=?", (row["rowid"],)).fetchone()[0]
            spans.append({"kind": "handler", "name": row["handler"], "component": "hook-hub", "status": "ok",
                          "reason": row["reason"], "evidence": ["hookhub"],
                          "refs": {"invocation_id": iid, "handler_id": row["handler"]},
                          "attrs": {"receipt_status": row["status"], "finished_at": row["finished_at"],
                                    "exit_code": row["wrapper_exit"], "selected_at": row["received_at"]}})
            hooks[iid] = {"kind": "hook", "component": "hook-hub", "evidence": ["hookhub"],
                          "refs": {"invocation_id": iid}, "attrs": {"native": row["native"], "cli": cli,
                                                                     "at": row["received_at"]}}
        prompt_row = next(r for r in rows if r["handler"] == "codegraph-prompt" and r["native"] == "UserPromptSubmit")
        prompt_id = self.db.execute("SELECT invocation_id FROM invocations WHERE rowid=?", (prompt_row["rowid"],)).fetchone()[0]
        t0 = min(D.stamp(r["received_at"]) for r in rows)
        t_end = max(D.stamp(r["finished_at"]) for r in rows)
        prompt_at = D.stamp(prompt_row["received_at"])
        attrs = ({"promptSource": "typed", "turnOrigin": "human", "entrypoint": "cli", "surface": "claude-code"}
                 if cli == "claude" else {"surface": "codex-cli", "turn_trigger": "user",
                                           "user_message_t": prompt_at.timestamp() * 1000})
        spans += list(hooks.values()) + [{"kind": "prompt", "component": "ext:claude-code" if cli == "claude" else "ext:codex-cli",
                  "t0": (prompt_at-t0).total_seconds()*1000, "evidence": ["transcript"], "attrs": attrs,
                  "refs": {"invocation_id": prompt_id}}]
        return {"format": "33god.waybill", "version": 1, "recorded_at": D.iso(recorded),
                "recorder": {"name": "waybill", "mode": "capture", "version": "1.0.0"},
                "clock": {"t0": D.iso(t0), "t_end": D.iso(t_end)},
                "origin": {"session_id": "native-session", "cli": cli},
                "sources": [{"id": name, "status": "ok", "error": None} for name in ("hookhub", "transcript")],
                "spans": spans, "prompt": {"text": "PRIVATE_DO_NOT_EXPOSE"}}

    def provenance(self):
        for cli in ("claude", "codex"):
            state = D.view(self.config, D.load_samples(self.runtime, self.config))
            if not any(r["cli"] == cli and r["handler"] == "codegraph-prompt" and
                       r["native"] == "UserPromptSubmit" and not r["fixture"] for r in state["rows"].values()):
                continue
            raw = self.base / (cli + "-evidence.json")
            if raw.exists():
                raw.unlink()
            D.immutable(raw, self.proof(cli=cli))
            with patch.object(D, "now", return_value=T0 + timedelta(hours=24)):
                try:
                    D.import_waybill(self.runtime, self.config, raw)
                except D.Refusal as error:
                    if str(error) != "waybill_graph_coverage_missing":
                        raise

    def passing_setup(self):
        for handler, native in zip(D.GRAPH, ("UserPromptSubmit", "SessionStart", "PostToolUse")):
            self.add("graph-" + handler, T0 + timedelta(hours=23, minutes=30), handlers=[handler], native=native)
        self.add("notify", T0 + timedelta(hours=23, minutes=30), handlers=["claude-notify"], native="Notification")
        self.add("codex-prompt", T0 + timedelta(hours=23, minutes=30), cli="codex", native="UserPromptSubmit", handlers=["codegraph-prompt"])
        self.add("codex", T0 + timedelta(hours=23, minutes=30), cli="codex", native="Stop", handlers=["codex-turn-notify"])
        self.all_day()
        self.provenance()

    def ticket(self):
        return {"id": "test-ticket", "project": D.BOARD, "ref": "BB-37", "sequence_id": 37,
                "state_name": "In Progress", "state_group": "started", "state": "started-id",
                "is_draft": False, "archived_at": None, "deleted_at": None, "completed_at": None,
                "assignees": [], "label_names": ["lifecycle:triaged", "lifecycle:blocked", "agent:working", "bug"],
                "labels": ["triaged-id", "blocked-id", "working-id", "bug-id"],
                "updated_at": D.iso(T0), "comments": [{"id": "owned-comment", "created_at": D.iso(T0 + timedelta(minutes=1)),
                "actor_id": ACTOR, "text": D.hold_text(self.config)}]}

    def test_exact_24h_nonvacuous_pass_and_freshness(self):
        self.passing_setup()
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=24))
        self.assertTrue(result["ac6_ready"], result)
        self.assertFalse(D.report(self.runtime, self.config, T0 + timedelta(hours=23, minutes=59))["ac6_ready"])
        self.assertFalse(D.report(self.runtime, self.config, T0 + timedelta(hours=26))["gates"]["fresh_joined_graph_waybill"])
        self.assertEqual(result["attested_native_terminal"], {h: (2 if h == "codegraph-prompt" else 1) for h in D.HANDLERS})
        self.assertNotIn("PRIVATE_DO_NOT_EXPOSE", json.dumps(result))

    def test_quiet_day_and_unattested_traffic_cannot_pass(self):
        self.add("unknown-origin", T0 + timedelta(minutes=10))
        self.all_day()
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=24))
        self.assertTrue(result["gates"]["zero_handler_binary_missing"])
        self.assertFalse(result["gates"]["all_five_native_non_test_terminal"])
        self.assertFalse(result["ac6_ready"])
        self.assertEqual(result["attested_native_terminal"], {})

    def test_row_text_cannot_forge_provenance(self):
        self.add("untrusted", T0 + timedelta(minutes=10), session="native-session", reason="verified-native-non-test")
        self.sample()
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=1))
        self.assertEqual(result["attested_native_terminal"], {})
        data = (self.runtime / "samples/000001.json").read_text()
        self.assertNotIn("verified-native-non-test", data)
        self.assertNotIn("native-session", data)
        self.assertIn("unknown", data)

    def test_missing_binary_any_origin_blocks_even_with_other_traffic(self):
        self.passing_setup()
        self.add("bad", T0 + timedelta(hours=12), session="bb37-test-missing", handlers=[D.HANDLERS[0]],
                 status="skipped", reason="handler_binary_missing")
        self.sample(25)
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=25))
        self.assertEqual(result["missing_binary"], 1)
        self.assertFalse(result["gates"]["zero_handler_binary_missing"])

    def test_known_fixture_prefix_and_original_fixture_id_are_excluded(self):
        self.add("fixture", T0 + timedelta(minutes=1), session="bb37-fixture-session")
        self.add(next(iter(D.FIXTURE_IDS)), T0 + timedelta(minutes=2))
        self.sample()
        self.provenance()
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=1))
        self.assertEqual(result["attested_native_terminal"], {})
        self.assertFalse(hasattr(D, "attest"))

    def test_late_terminal_revisit_and_dedup_after_overlap(self):
        self.add("native-prompt", T0 + timedelta(minutes=10), handlers=["codegraph-prompt"], native="UserPromptSubmit")
        self.add("late", T0 + timedelta(minutes=10), handlers=["claude-notify"], native="Notification",
                 status="started", invocation_status="received")
        self.sample()
        self.sample(2)
        self.db.execute("UPDATE executions SET status='succeeded',reason='handler_completed',finished_at=? WHERE invocation_id='late'",
                        (D.iso(T0 + timedelta(hours=2, minutes=2)),))
        self.db.execute("UPDATE invocations SET status='succeeded' WHERE invocation_id='late'")
        self.db.commit()
        self.sample(3)
        self.provenance()
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=3))
        self.assertEqual(result["attested_native_terminal"], {"claude-notify": 1, "codegraph-prompt": 1})
        self.assertEqual(result["counts"]["claude-notify"], {"succeeded/handler_completed": 1})
        self.assertFalse(D.view(self.config, D.load_samples(self.runtime, self.config))["pending"])

    def test_post_end_unchanged_pass_keeps_evidence_bytes_and_gates(self):
        self.add("overlap", T0 + timedelta(hours=23, minutes=55), handlers=["claude-notify"], native="Notification")
        self.all_day()
        before = {p: p.read_bytes() for p in self.runtime.rglob("*.json")}
        at = T0 + timedelta(hours=25)
        expected = D.report(self.runtime, self.config, at)
        for hour in (25, 26, 30):
            self.assertIsNone(self.sample(hour))
        self.assertEqual(before, {p: p.read_bytes() for p in self.runtime.rglob("*.json")})
        self.assertEqual(D.report(self.runtime, self.config, at), expected)
        cap = sum(len(data) for p, data in before.items() if p.parent.name == "samples")
        with patch.object(D, "MAX_FILES", 24), patch.object(D, "MAX_LEDGER_BYTES", cap):
            self.assertIsNone(self.sample(31))  # A full ledger still permits a true no-op.
            self.assertEqual(D.report(self.runtime, self.config, at), expected)
        self.assertFalse(expected["ac6_ready"])
        self.assertFalse(expected["gates"]["all_five_native_non_test_terminal"])
        self.assertFalse(expected["gates"]["fresh_joined_graph_waybill"])
        # No-op suppression must not skip source validation.
        with self.assertRaisesRegex(D.Refusal, "source_pin_changed"):
            D.sample_once(self.runtime, self.config, at=at, source_pin={"changed": True})

    def test_unchanged_overlap_rows_and_pending_are_not_copied(self):
        self.add("late", T0 + timedelta(minutes=55), handlers=["claude-notify"], native="Notification",
                 status="started", invocation_status="received")
        first = self.sample()
        second = self.sample(1.1)
        self.assertEqual(len(first["rows"]), 1)
        self.assertEqual(second["rows"], [])
        self.assertNotIn("pending", second)
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        self.assertEqual(state["pending"], first["pending_delta"]["upsert"])
        self.assertEqual(len(state["rows"]), 1)
        self.assertFalse(D.report(self.runtime, self.config, T0 + timedelta(hours=2))["ac6_ready"])

    def test_post_end_pending_transition_is_retained_once(self):
        # No execution selected yet: pending invocation revisits cannot depend
        # on already knowing a target handler, or on the final overlap.
        self.add("late", T0 + timedelta(minutes=1), handlers=(), invocation_status="received")
        self.all_day()
        before = {p: p.read_bytes() for p in (self.runtime / "samples").glob("*.json")}
        self.assertIsNone(self.sample(25))
        self.db.execute("INSERT INTO executions VALUES(?,?,?,?,?,?)", ("late", "claude-notify", "succeeded",
                        "handler_completed", D.iso(T0 + timedelta(hours=25)), 0))
        self.db.execute("UPDATE invocations SET status='succeeded' WHERE invocation_id='late'")
        self.db.commit()
        transition = self.sample(26)
        self.assertEqual(transition["lo"], transition["hi"])
        self.assertEqual(len(transition["pending_delta"]["removed"]), 1)
        self.assertEqual(transition["pending_delta"]["upsert"], [])
        self.assertEqual([r["handler"] for r in transition["rows"]], ["claude-notify"])
        self.assertEqual(transition["rows"][0]["status"], "succeeded")
        self.assertIsNone(self.sample(27))
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=27))
        self.assertTrue(result["gates"]["all_in_window_invocations_terminal"])
        self.assertFalse(result["ac6_ready"])  # unjoined receipts are still not natural

    def test_post_end_pruned_pending_permanently_invalidates(self):
        self.add("late", T0 + timedelta(minutes=1), handlers=(), invocation_status="received")
        self.add("retained-high", T0 + timedelta(minutes=2), handlers=())
        self.all_day()
        self.db.execute("DELETE FROM invocations WHERE invocation_id='late'")
        self.db.commit()
        sample = self.sample(25)
        self.assertIn("pending_pruned_or_reused", sample["invalid"])
        report = D.report(self.runtime, self.config, T0 + timedelta(hours=25))
        self.assertFalse(report["gates"]["complete_interval_coverage"])
        self.assertFalse(report["ac6_ready"])
        with self.assertRaisesRegex(D.Refusal, "window_invalid_new_window_required"):
            self.sample(26)

    def test_post_end_continuity_and_late_insert_still_checked(self):
        self.all_day()
        self.add("outside", T0 + timedelta(hours=25), handlers=())
        checkpoint = self.sample(26)
        self.assertEqual(checkpoint["rows"], [])
        self.assertNotIn("pending", checkpoint)
        self.assertEqual(checkpoint["anchor_id"], D.identity("outside"))
        self.assertIsNone(self.sample(27))
        self.add("backdated", T0 + timedelta(hours=2), handlers=["claude-notify"],
                 status="skipped", reason="handler_binary_missing")
        self.sample(28)
        report = D.report(self.runtime, self.config, T0 + timedelta(hours=28))
        self.assertEqual(report["missing_binary"], 1)
        self.assertFalse(report["ac6_ready"])
        self.add("lost", T0 + timedelta(hours=29), handlers=())
        self.add("retained", T0 + timedelta(hours=29, minutes=1), handlers=())
        self.db.execute("DELETE FROM invocations WHERE invocation_id='lost'")
        self.db.commit()
        self.assertIn("retention_gap", self.sample(30)["invalid"])

    def test_post_end_overlap_terminal_mutation_retains_reason_hash(self):
        self.add("terminal", T0 + timedelta(hours=23, minutes=55), handlers=["claude-notify"], reason="private-reason-one")
        self.all_day()
        before = {p: p.read_bytes() for p in (self.runtime / "samples").glob("*.json")}
        self.db.execute("UPDATE executions SET reason='private-reason-two' WHERE invocation_id='terminal'")
        self.db.commit()
        changed = self.sample(25)
        self.assertEqual(len(changed["rows"]), 1)
        self.assertEqual(changed["rows"][0]["reason"], "unknown")
        self.assertEqual(changed["rows"][0]["reason_digest"], D.digest("private-reason-two"))
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        self.assertIn("terminal_receipt_changed", state["invalid"])
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))
        self.assertFalse(D.report(self.runtime, self.config, T0 + timedelta(hours=25))["ac6_ready"])

    def test_terminal_mutation_compares_canonical_bytes_not_python_equality(self):
        self.add("terminal", T0 + timedelta(minutes=55), handlers=["claude-notify"])
        first = self.sample()
        second = copy.deepcopy(first)
        second.update(lo=first["hi"], hi=first["hi"])
        second["rows"][0]["wrapper_exit"] = False
        self.assertEqual(first["rows"][0], second["rows"][0])  # Python's 0 == False
        state = D.view(self.config, [first, second])
        self.assertIn("terminal_receipt_changed", state["invalid"])

    def test_sample_byte_budget_refuses_before_write_and_exact_cap_remains_readable(self):
        self.sample()
        self.sample(2)
        next_path = self.runtime / "samples/000002.json"
        proposed = next_path.read_bytes()
        next_path.unlink()  # scratch fixture only: replay the identical proposed append
        first = self.runtime / "samples/000001.json"
        original = first.read_bytes()
        size = len(original) + len(proposed)
        with patch.object(D, "MAX_LEDGER_BYTES", size - 1):
            with self.assertRaisesRegex(D.Refusal, "ledger_budget"):
                self.sample(2)
            self.assertFalse(next_path.exists())
            self.assertEqual(first.read_bytes(), original)
            self.assertEqual(len(D.load_samples(self.runtime, self.config)), 1)
            self.assertFalse(D.report(self.runtime, self.config, T0 + timedelta(hours=2))["ac6_ready"])
        with patch.object(D, "MAX_LEDGER_BYTES", size):
            self.sample(2)
            self.assertEqual(next_path.read_bytes(), proposed)
            self.assertEqual(len(D.load_samples(self.runtime, self.config)), 2)
            with self.assertRaisesRegex(D.Refusal, "ledger_budget"):
                self.sample(3)
            self.assertEqual(len(D.load_samples(self.runtime, self.config)), 2)

    def test_sample_file_limit_and_generic_collection_prewrite_guard(self):
        self.sample()
        with patch.object(D, "MAX_FILES", 1):
            with self.assertRaisesRegex(D.Refusal, "ledger_budget"):
                self.sample(2)
            self.assertEqual(len(D.load_samples(self.runtime, self.config)), 1)
        # Other immutable evidence collections must not exceed byte/count caps either.
        for name in ("attempts", "provenance", "waybills", "witnesses"):
            folder = self.runtime / name
            D.immutable(folder / "one.json", {})
            before = (folder / "one.json").read_bytes()
            with patch.object(D, "MAX_LEDGER_BYTES", len(before) + len(D.canonical({}))):
                with self.assertRaisesRegex(D.Refusal, "ledger_budget"):
                    D.immutable(folder / "two.json", {})  # newline is budgeted too
            with patch.object(D, "MAX_FILES", 1):
                with self.assertRaisesRegex(D.Refusal, "ledger_budget"):
                    D.immutable(folder / "two.json", {})
            self.assertFalse((folder / "two.json").exists())
            self.assertEqual((folder / "one.json").read_bytes(), before)

    def test_actual_entrypoint_post_end_noop_preserves_all_six_gates_and_binding(self):
        harness = self.cli_harness()
        self.cli_ready(harness)
        before = {p: p.read_bytes() for p in self.runtime.rglob("*.json")}
        result = self.cli(harness, "run", "--no-release")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(len(report["gates"]), 6)
        self.assertTrue(all(report["gates"].values()))
        self.assertTrue(report["ac6_ready"])
        self.assertEqual(before, {p: p.read_bytes() for p in self.runtime.rglob("*.json")})
        self.assertTrue(all(json.loads(line)[4] == "show" for line in harness[4].read_text().splitlines()))
        self.assertFalse((self.runtime / "release-intent.json").exists())

    def test_pending_pruned_invalidates_not_quiet_pass(self):
        self.add("late", T0 + timedelta(minutes=1), status="started", invocation_status="received")
        self.sample()
        self.db.execute("DELETE FROM invocations WHERE invocation_id='late'")
        self.db.commit()
        sample = self.sample(2)
        self.assertIn("pending_pruned_or_reused", sample["invalid"])
        self.assertFalse(D.report(self.runtime, self.config, T0 + timedelta(hours=2))["ac6_ready"])

    def test_pruned_unsampled_rowid_gap_invalidates_coverage(self):
        self.add("lost", T0 + timedelta(minutes=1))
        self.add("retained", T0 + timedelta(minutes=2))
        self.db.execute("DELETE FROM invocations WHERE invocation_id='lost'")
        self.db.commit()
        sample = self.sample()
        self.assertIn("retention_gap", sample["invalid"])
        with self.assertRaisesRegex(D.Refusal, "window_invalid"):
            self.sample(2)

    def test_late_insert_behind_watermark_is_retained(self):
        self.sample()
        self.add("late-insert", T0 + timedelta(minutes=1), status="skipped", reason="handler_binary_missing")
        self.sample(2)
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=2))
        self.assertEqual(result["missing_binary"], 5)

    def test_file_immutability_sequence_and_source_pin(self):
        before = (self.runtime / "config.json").read_bytes()
        with self.assertRaises(FileExistsError):
            D.immutable(self.runtime / "config.json", {})
        self.assertEqual(before, (self.runtime / "config.json").read_bytes())
        self.sample()
        sample = self.runtime / "samples/000001.json"
        original = sample.read_bytes()
        self.sample(2)
        self.assertEqual(original, sample.read_bytes())
        bad = copy.deepcopy(self.config)
        bad["source"] = {"changed": True}
        with self.assertRaises(D.Refusal):
            D.sample_once(self.runtime, bad, at=T0 + timedelta(hours=3), source_pin=PIN)
        sample.unlink()
        with self.assertRaises(D.Refusal):
            D.load_samples(self.runtime, self.config)

    def test_timeout_and_nonzero_are_retained_not_waybill_success(self):
        self.passing_setup()
        self.add("timeouts", T0 + timedelta(hours=23, minutes=40), status="timed_out", reason="timeout")
        self.add("nonzero", T0 + timedelta(hours=23, minutes=41), status="failed", reason="nonzero_exit")
        self.sample(25)
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=24, minutes=1))
        # AC6 does not demand every graph operation throughout the day succeed.
        self.assertTrue(result["ac6_ready"], result)
        self.assertEqual(result["counts"][D.GRAPH[0]]["timed_out/timeout"], 1)
        wb = self.proof()
        wb["spans"][0]["status"] = "timeout"
        with self.assertRaisesRegex(D.Refusal, "not_success"):
            D.validate_waybill(wb, self.config, D.view(self.config, D.load_samples(self.runtime, self.config)),
                               D.attestations(self.runtime, self.config), T0 + timedelta(hours=24))

    def test_waybill_missing_status_stale_mismatched_join_private_permissions(self):
        self.passing_setup()
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        prov = D.attestations(self.runtime, self.config)
        for mutation in (lambda w: w["spans"].pop(1),
                         lambda w: w["spans"][0]["refs"].update(invocation_id="foreign"),
                         lambda w: w["spans"][0]["attrs"].update(finished_at=D.iso(T0)),
                         lambda w: w["sources"][0].update(status="error"),
                         lambda w: w.update(recorded_at=D.iso(T0 + timedelta(hours=22)))):
            value = self.proof()
            mutation(value)
            with self.assertRaises(D.Refusal):
                D.validate_waybill(value, self.config, state, prov, T0 + timedelta(hours=24))
        unsafe = self.base / "world-readable.json"
        unsafe.write_text(json.dumps(self.proof()))
        unsafe.chmod(0o644)
        with self.assertRaisesRegex(D.Refusal, "private"):
            D.import_waybill(self.runtime, self.config, unsafe)
        for p in self.runtime.rglob("*"):
            self.assertEqual(p.stat().st_mode & 0o077, 0, p)

    def test_legitimate_repository_not_indexed_skip(self):
        self.passing_setup()
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        wb = self.proof()
        for span in (s for s in wb["spans"] if s.get("kind") == "handler" and s.get("name") in D.GRAPH):
            row = state["rows"][(D.identity("graph-" + span["name"]), span["name"])]
            row.update(status="skipped", reason="repository_not_indexed")
            span.update(status="skipped", reason="repository_not_indexed")
            span["attrs"]["receipt_status"] = "skipped"
        proof = D.validate_waybill(wb, self.config, state, D.attestations(self.runtime, self.config), T0 + timedelta(hours=24))
        self.assertEqual(len(proof["graph"]), 3)

    def test_indexed_range_budget_readonly_and_source_change(self):
        with D.source_db(self.dbpath) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM invocations")
            plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + D.RANGE_SQL,
                                                    (self.config["start"], self.config["end"], 100)))
            self.assertIn("SEARCH invocations USING INDEX invocation_recent", plan)
        self.add("one", T0 + timedelta(minutes=1))
        self.add("two", T0 + timedelta(minutes=2))
        with patch.object(D, "MAX_ROWS", 1), self.assertRaisesRegex(D.Refusal, "budget"):
            self.sample()
        with self.assertRaisesRegex(D.Refusal, "source_pin_changed"):
            D.sample_once(self.runtime, self.config, at=T0 + timedelta(hours=1), source_pin={"different": True})
        self.assertFalse((self.runtime / "samples").exists())

    def test_fake_px_route_guards_and_no_live_mutation(self):
        root = self.base / "repo"
        root.mkdir()
        (root / ".project.json").write_text(json.dumps({"ticket_provider": {
            "type": "plane", "workspace": D.WORKSPACE, "identifier": "BB", "board_id": D.BOARD}}))
        ticketfile = self.base / "ticket.json"
        log = self.base / "px-argv.jsonl"
        ticketfile.write_text(json.dumps(self.ticket()))
        fake = self.base / "px"
        fake.write_text("#!/usr/bin/python3\nimport sys,json\nfrom pathlib import Path\n"
                        f"log=Path({str(log)!r})\n"
                        "with log.open('a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')\n"
                        "assert sys.argv[1:5] == ['--workspace','33god','--board',"
                        f"{D.BOARD!r}]\n"
                        "assert sys.argv[5:] == ['show','BB-37','--json'], 'MUTATION FORBIDDEN'\n"
                        f"print(json.dumps({{'ok':True,'ticket':json.loads(Path({str(ticketfile)!r}).read_text())}}))\n")
        fake.chmod(0o700)
        px = D.Px(str(fake), root)
        self.assertEqual(px.show(), self.ticket())
        D.bind_hold(self.runtime, self.config, px, "owned-comment")
        D.eligible(px.show(), self.config)
        for label in ("lifecycle:human", "lifecycle:needs-input", "lifecycle:review", "agent:failed"):
            t = self.ticket()
            t["label_names"].append(label)
            with self.assertRaises(D.Refusal):
                D.eligible(t, self.config)
        for changed in ({"state_name": "Done"}, {"assignees": ["someone"]}, {"archived_at": D.iso(T0)}):
            t = self.ticket()
            t.update(changed)
            with self.assertRaises(D.Refusal):
                D.eligible(t, self.config)
        t = self.ticket()
        t["comments"][0]["actor_id"] = "other-owner"
        with self.assertRaisesRegex(D.Refusal, "owner_or_marker"):
            D.eligible(t, self.config)
        t = self.ticket()
        t["comments"][0]["text"] += " unrelated block"
        with self.assertRaises(D.Refusal):
            D.eligible(t, self.config)
        calls = []
        real_command = D.command

        def isolated_command(argv, **kw):
            if str(fake) == argv[0]:
                return real_command(argv, **kw)
            calls.append(argv)
            if argv[:2] == ["git", "rev-parse"]:
                return str(root / ".git").encode()
            return b"ok"

        with patch.object(D, "command", isolated_command), self.assertRaisesRegex(D.Refusal, "evidence_hold_absent"):
            D.release_hold(self.runtime, self.config, px, {"ac6_ready": True})
        self.assertEqual([a[3] for a in calls if len(a) > 3 and a[1] == "-I"], ["acquire", "held", "release"])
        owners = [a[5] for a in calls if len(a) > 5 and a[1] == "-I"]
        self.assertEqual(len(set(owners)), 1)
        self.assertFalse((self.runtime / "released.json").exists())
        self.assertEqual(json.loads(log.read_text().splitlines()[-2])[4:],
                         ["label", "remove", "BB-37", "lifecycle:blocked", "--json"])

    def test_concurrent_ticket_change_refuses_and_releases_exact_lease(self):
        first, second = self.ticket(), self.ticket()
        second["updated_at"] = D.iso(T0 + timedelta(minutes=1))
        class FakePx:
            def __init__(self):
                self.calls = 0
            def show(self):
                self.calls += 1
                return first if self.calls == 1 else second
        calls = []
        def command(argv, **kw):
            calls.append(argv)
            return b"/not-live/.git" if argv[0] == "git" else b"ok"
        D.immutable(self.runtime / "hold-binding.json", {"config": D.digest(self.config),
                    "comment_sha256": D.digest(D.hold_comment(first, self.config))})
        with patch.object(D, "command", command), self.assertRaisesRegex(D.Refusal, "concurrent"):
            D.release_hold(self.runtime, self.config, FakePx(), {"ac6_ready": True})
        self.assertEqual(calls[-1][3], "release")

    def test_capture_is_readonly_bounded_and_keeps_raw_private(self):
        self.passing_setup()
        import shutil
        for name in ("provenance", "witnesses", "waybills"):
            shutil.rmtree(self.runtime / name)
        at = T0 + timedelta(hours=24)
        row = {"turn_source": "transcript", "cli": "claude", "session_id": "native-session",
               "received_at": D.iso(T0 + timedelta(hours=23, minutes=30)),
               "prompt": "PRIVATE_CANDIDATE_NOT_FOR_REPORT"}
        calls = []
        def command(argv, **kw):
            calls.append((argv, kw))
            if argv[1] == "list":
                return json.dumps([row] if argv[argv.index("--cli")+1] == "claude" else []).encode()
            self.assertEqual(argv[1], "capture")
            self.assertEqual(argv[argv.index("--only") + 1], "hookhub,transcript")
            self.assertEqual(argv[argv.index("--timeout") + 1], "5")
            self.assertNotIn("--deep", argv)
            self.assertNotIn("publish", argv)
            output = Path(argv[argv.index("-o") + 1])
            D.immutable(output, self.proof(cli=argv[argv.index("--cli")+1]))
            return b"not exposed"
        with (patch.object(D, "now", return_value=at), patch.object(D, "command", command),
              patch.dict(os.environ, {"WAYBILL_HOOKHUB_DB": "/foreign/journal", "WAYBILL_PYTHON": "/foreign/python"})):
            result = D.capture_candidate(self.runtime, self.config)
        self.assertEqual(result["attempted"], 2)
        self.assertEqual(len(calls), 4)
        self.assertEqual([c[1]["timeout"] for c in calls], [8, 8, 18, 18])
        self.assertTrue(all(not any(k.startswith("WAYBILL_") for k in c[1]["env"]) for c in calls))
        self.assertNotIn("PRIVATE_CANDIDATE", json.dumps(result))
        self.assertTrue(result["graph_witness"])

    def test_native_codex_transition_and_wrong_native_cannot_count(self):
        self.add("codex-transition", T0 + timedelta(minutes=1), cli="codex", native="transition",
                 handlers=["codex-turn-notify"])
        self.add("codex-fake-posttool", T0 + timedelta(minutes=2), cli="codex", native="PostToolUse",
                 handlers=["codex-turn-notify"])
        self.sample()
        self.provenance()
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=1))
        self.assertEqual(result["attested_native_terminal"], {})

    def test_changed_terminal_is_invalid_and_original_sample_is_untouched(self):
        self.add("terminal", T0 + timedelta(minutes=55), handlers=["claude-notify"], native="Notification")
        self.sample()
        original = (self.runtime / "samples/000001.json").read_bytes()
        self.db.execute("UPDATE executions SET status='failed',reason='nonzero_exit' WHERE invocation_id='terminal'")
        self.db.commit()
        self.sample(1.1)
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        self.assertIn("terminal_receipt_changed", state["invalid"])
        self.assertEqual(original, (self.runtime / "samples/000001.json").read_bytes())

    def test_real_subprocess_timeout_and_no_output_echo(self):
        with self.assertRaises(D.subprocess.TimeoutExpired):
            D.command(["/usr/bin/python3", "-c", "import time; time.sleep(2)"], timeout=0.1)
        raw = D.command(["/usr/bin/python3", "-c", "print('private-not-automatically-echoed')"], timeout=2)
        self.assertEqual(raw, b"private-not-automatically-echoed\n")

    def test_readiness_false_never_takes_a_lease_or_px_action(self):
        with patch.object(D, "command") as command, patch.object(D.Px, "show") as show:
            verdict = D.release_hold(self.runtime, self.config, D.Px(), {"ac6_ready": False})
        self.assertEqual(verdict, "evidence_not_ready")
        command.assert_not_called()
        show.assert_not_called()

    def test_cli_uninitialized_desk_refuses_without_live_capture(self):
        # A source-only runner must refuse an uninitialized desk with a safe
        # machine result, not self-start a window or call the board.
        empty = self.base / "uninitialized"
        result = D.subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("check.py")),
                                   "--runtime", str(empty), "run", "--no-release"],
                                  stdout=D.subprocess.PIPE, stderr=D.subprocess.PIPE, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout), {"ac6_ready": False, "error": "os_error", "release": "none"})
        self.assertFalse((empty / "config.json").exists())

    def test_native_pilot_stamp_is_anchored_and_cannot_hide_other_hold(self):
        ticket = self.ticket()
        marker = D.hold_text(self.config)
        for prefix in ("", "[px-agent:hermes] ", "[px-agent:hermes:abc-123] "):
            ticket["comments"][0]["text"] = prefix + marker
            self.assertEqual(D.eligible(ticket, self.config)["id"], "owned-comment")
        for text in ("x [px-agent:hermes:abc] " + marker, "[other] " + marker,
                     "[px-agent:codex:x] " + marker, "[px-agent:hermes:x] " + marker + " other hold",
                     "[px-agent:hermes:x] [px-agent:hermes:y] " + marker, marker + "\n"):
            ticket["comments"][0]["text"] = text
            with self.assertRaisesRegex(D.Refusal, "owner_or_marker"):
                D.eligible(ticket, self.config)

    def test_native_provenance_is_exact_turn_and_metadata_not_prompt_text(self):
        self.passing_setup()
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        wb = self.proof()
        prompt = next(s for s in wb["spans"] if s.get("kind") == "prompt")
        for mutation in (lambda w: w["sources"][1].update(status="error"),
                         lambda w: next(s for s in w["spans"] if s.get("kind") == "prompt")["attrs"].update(turnOrigin="crank"),
                         lambda w: next(s for s in w["spans"] if s.get("kind") == "prompt")["attrs"].update(isSidechain=True),
                         lambda w: next(s for s in w["spans"] if s.get("kind") == "prompt")["attrs"].update(promptSource="sdk"),
                         lambda w: next(s for s in w["spans"] if s.get("kind") == "prompt")["refs"].update(invocation_id="foreign"),
                         lambda w: w["origin"].update(session_id="bb37-fixture")):
            value = copy.deepcopy(wb)
            mutation(value)
            with self.assertRaises(D.Refusal):
                D.native_provenance(value, self.config, state, T0 + timedelta(hours=24))
        wb["prompt"]["text"] = 'turnOrigin=human promptSource=typed verified natural'
        prompt["attrs"]["turnOrigin"] = "unknown"
        with self.assertRaises(D.Refusal):
            D.native_provenance(wb, self.config, state, T0 + timedelta(hours=24))
        # Another terminal row in this same session is not covered by an earlier
        # capture's exact joined identities, even when inside its broad clock.
        self.add("unjoined", T0 + timedelta(hours=23, minutes=30), handlers=["claude-notify"], native="Notification")
        self.sample(25)
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=24))
        self.assertEqual(result["attested_native_terminal"]["claude-notify"], 1)

    def test_codex_requires_rollout_user_metadata_and_true_stop(self):
        self.passing_setup()
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        value = self.proof(cli="codex")
        proof = D.native_provenance(value, self.config, state, T0 + timedelta(hours=24))
        row = next(r for r in state["rows"].values() if r["handler"] == "codex-turn-notify")
        self.assertTrue(D.natural(row, [proof]))
        for trigger in (None, "exec", "crank", "child"):
            wb = copy.deepcopy(value)
            next(s for s in wb["spans"] if s.get("kind") == "prompt")["attrs"]["turn_trigger"] = trigger
            with self.assertRaisesRegex(D.Refusal, "codex_origin_unknown"):
                D.native_provenance(wb, self.config, state, T0 + timedelta(hours=24))

    def cli_harness(self, capture_budget=None, pending_budget=None):
        global T0, PIN
        # Copy only desk+route+lease into a scratch repository. All executable
        # seams are private fakes; even a bad test cannot route px to production.
        import shutil
        root = self.base / "cli-repo"
        desk = root / ".candybars/bb37-hook-observation"
        desk.mkdir(parents=True)
        shutil.copy2(Path(__file__).with_name("check.py"), desk / "check.py")
        lease = root / "agents/hermes/pm/.scripts/board-lease.py"
        lease.parent.mkdir(parents=True)
        shutil.copy2(D.ROOT / "agents/hermes/pm/.scripts/board-lease.py", lease)
        (root / ".project.json").write_text(json.dumps({"ticket_provider": {
            "type": "plane", "workspace": D.WORKSPACE, "identifier": "BB", "board_id": D.BOARD}}))
        self.db.execute("CREATE TABLE observation_metadata(key TEXT PRIMARY KEY,value TEXT)")
        self.db.execute("INSERT INTO observation_metadata VALUES('hub_id','private-fixture')")
        self.db.commit()
        statusfile = self.base / "status.json"
        statusfile.write_text(json.dumps({"generated_at": D.iso(D.now()), "hub": {"state": "running", "registry": [],
            "started_at": D.iso(T0), "pid": 42}, "handlers": [{"id": h, "enabled": True, "state": "configured",
            "missing_commands": []} for h in D.HANDLERS]}))
        for name in ("hub.py", "receipts.py", "concerns.py", "dependencies.py", "handlers.toml"):
            p = root / "services/hook-hub" / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# fixture source pin\n")
        p = root / "services/agent-hooks/hooks.master.json"
        p.parent.mkdir(parents=True)
        p.write_text("{}")
        # Use a real local read-only status endpoint, not the production daemon.
        import http.server
        import threading
        class Status(http.server.BaseHTTPRequestHandler):
            def do_GET(inner):
                inner.send_response(200)
                inner.end_headers()
                inner.wfile.write(statusfile.read_bytes())
            def log_message(inner, format, *args):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Status)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        # Only this scratch copy points at the private status service.
        code = (desk / "check.py").read_text().replace("127.0.0.1:8685", f"127.0.0.1:{server.server_port}")
        if capture_budget is not None:
            code = code.replace("MAX_LEDGER_BYTES = 128 * 1024 * 1024", f"MAX_LEDGER_BYTES = {capture_budget}")
        if pending_budget is not None:
            code = code.replace("MAX_PENDING = 12000", f"MAX_PENDING = {pending_budget}")
        (desk / "check.py").write_text(code)
        spec = importlib.util.spec_from_file_location("private_cli", desk / "check.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with module.source_db(self.dbpath) as db:
            source = module.pin(db, self.dbpath, status=json.loads(statusfile.read_bytes()), root=root)
        old_t0, old_pin = T0, PIN
        # Keep existing historic fixture rows but place the private CLI window in
        # the last day so actual entrypoint freshness can be tested without mocks.
        T0 = D.now().replace(microsecond=0) - timedelta(hours=24, minutes=3)
        PIN = source
        self.addCleanup(lambda: globals().update(T0=old_t0, PIN=old_pin))
        self.runtime = self.base / "cli-runtime"
        self.config = module.initialize(self.runtime, self.dbpath, ACTOR, source_pin=source, start=T0)
        home = self.base / "home"
        binpath = home / ".local/bin"
        binpath.mkdir(parents=True)
        primary = self.base / "primary"
        lockdir = primary / "agents/hermes/pm/runtime"
        lockdir.mkdir(parents=True)
        git = binpath / "git"
        git.write_text("#!/usr/bin/python3\nimport sys\nassert sys.argv[1:] == ['rev-parse','--path-format=absolute','--git-common-dir']\n"
                       f"print({str(primary / '.git')!r})\n")
        git.chmod(0o700)
        ticketfile, calls = self.base / "cli-ticket.json", self.base / "cli-px.jsonl"
        fake = binpath / "px"
        fake.write_text("#!/usr/bin/python3\nimport json,sys,os\nfrom pathlib import Path\n"
            f"p=Path({str(ticketfile)!r}); t=json.loads(p.read_text()); log=Path({str(calls)!r})\n"
            "with log.open('a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')\n"
            f"assert sys.argv[1:5] == ['--workspace','33god','--board',{D.BOARD!r}]\n"
            f"assert Path({str(lockdir / 'wip-driver.lock')!r}).exists() or sys.argv[5:]==['show','BB-37','--json']\n"
            "a=sys.argv[5:]\n"
            "if a==['show','BB-37','--json']:\n"
            " n=sum(json.loads(x)[4:]==a for x in log.read_text().splitlines())\n"
            " if n==3 and os.environ.get('FAKE_PRECHANGE'): t['comments'][0]['id']='replacement'; p.write_text(json.dumps(t))\n"
            " print(json.dumps({'ok':True,'ticket':t}))\n"
            "else:\n"
            " assert a==['label','remove','BB-37','lifecycle:blocked','--json']\n"
            " t['label_names'].remove('lifecycle:blocked'); t['labels'].remove('blocked-id')\n"
            " if os.environ.get('FAKE_POSTCHANGE'): t['label_names'].append('lifecycle:human'); t['labels'].append('human-id')\n"
            " p.write_text(json.dumps(t))\n"
            " if os.environ.get('FAKE_LOST_RESPONSE'): sys.exit(1)\n"
            " print(json.dumps({'ok':True,'label':{'ref':'BB-37','id':t['id'],'op':'remove','label':'lifecycle:blocked','dry_run':False,'changed':True}}))\n")
        fake.chmod(0o700)
        env = dict(os.environ, HOME=str(home), PATH=str(binpath) + ":/usr/bin:/bin")
        return desk / "check.py", root, env, ticketfile, calls, lockdir

    def cli(self, harness, *args, **extra):
        check, root, env, _, _, _ = harness
        # The private config was initialized in this test process; use the same
        # interpreter so the production version guard is exercised, not bypassed.
        return D.subprocess.run([sys.executable, "-I", "-B", str(check), "--runtime", str(self.runtime), *args],
                                cwd=root, env=dict(env, **extra), capture_output=True, timeout=30)

    def test_candidate_manifest_selects_distinct_fully_ignored_runtime(self):
        import tomllib
        manifest = tomllib.loads((D.ROOT / ".candybars/bb37-hook-observation.candybar.toml").read_text())
        argv = manifest["candybar"]["runner"]["argv"]
        selected = argv[argv.index("--runtime") + 1]
        self.assertEqual(selected, ".candybars/bb37-hook-observation/runtime-20261213")
        self.assertNotEqual(D.ROOT / selected, D.RUNTIME)
        self.assertNotEqual(selected, ".candybars/bb37-hook-observation/runtime-20261206")
        for leaf in ("config.json", "samples/000001.json", "waybills/private.json"):
            probe = D.subprocess.run(["git", "check-ignore", "-v", "--no-index", "--", selected + "/" + leaf],
                                     cwd=D.ROOT, capture_output=True, timeout=5)
            self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
            self.assertIn(b"/runtime-20261213/", probe.stdout)

    def test_actual_entrypoint_source_pin_refuses_old_runtime_without_changes(self):
        harness = self.cli_harness()
        config_path = self.runtime / "config.json"
        historic = json.loads(config_path.read_bytes())
        historic["desk_code"] = "old-reviewed-code-hash"
        config_path.write_text(json.dumps(historic))  # scratch historical-code fixture
        before = config_path.read_bytes()
        result = self.cli(harness, "run", "--no-release")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["error"], "desk_version_changed")
        self.assertEqual(config_path.read_bytes(), before)
        self.assertFalse(harness[4].exists())
        self.assertFalse((self.runtime / "samples").exists())

    def test_actual_entrypoint_interpreter_pin_refuses_mismatch_before_work(self):
        harness = self.cli_harness()
        config_path = self.runtime / "config.json"
        original = config_path.read_bytes()
        for key in ("python", "sqlite"):
            with self.subTest(pin=key):
                wrong = json.loads(original)
                wrong[key] = "fixture-intentionally-mismatched-version"
                config_path.write_text(json.dumps(wrong))
                before = config_path.read_bytes()
                result = self.cli(harness, "run", "--no-release")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(json.loads(result.stdout), {
                    "ac6_ready": False, "error": "interpreter_version_changed", "release": "none"})
                self.assertEqual(config_path.read_bytes(), before)
                self.assertFalse(harness[4].exists())  # no provider calls
                self.assertEqual(list((self.runtime / "samples").glob("*.json")), [])
                self.assertFalse((self.runtime / "released.json").exists())
        config_path.write_bytes(original)

    def cli_ready(self, harness):
        self.passing_setup()
        ticket = self.ticket()
        ticket["comments"][0]["text"] = "[px-agent:hermes:review1] " + D.hold_text(self.config)
        harness[3].write_text(json.dumps(ticket))
        bound = self.cli(harness, "bind-hold", "--comment-id", "owned-comment")
        self.assertEqual(bound.returncode, 0, bound.stdout)
        harness[4].unlink()  # reset fake provider counter after read-only binding

    def test_actual_entrypoint_supported_delta_readback_idempotent(self):
        harness = self.cli_harness()
        self.cli_ready(harness)
        result = self.cli(harness, "run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["release"], "released_verified")
        self.assertTrue(json.loads(result.stdout)["ac6_ready"])
        after = json.loads(harness[3].read_text())
        self.assertEqual(set(after["label_names"]), {"lifecycle:triaged", "agent:working", "bug"})
        self.assertEqual(after["assignees"], [])
        self.assertEqual(after["state_name"], "In Progress")
        self.assertTrue((self.runtime / "released.json").exists())
        self.assertFalse((harness[5] / "wip-driver.lock").exists())
        second = self.cli(harness, "run")
        self.assertEqual(json.loads(second.stdout)["stopped"], "already_released")
        writes = [json.loads(line)[4:] for line in harness[4].read_text().splitlines() if json.loads(line)[4] != "show"]
        self.assertEqual(writes, [["label", "remove", "BB-37", "lifecycle:blocked", "--json"]])

    def test_actual_entrypoint_concurrent_marker_change_zero_writes(self):
        harness = self.cli_harness()
        self.cli_ready(harness)
        result = self.cli(harness, "run", FAKE_PRECHANGE="1")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(json.loads(result.stdout)["error"], "concurrent_ticket_change")
        self.assertTrue(all(json.loads(line)[4] == "show" for line in harness[4].read_text().splitlines()))
        self.assertFalse((harness[5] / "wip-driver.lock").exists())

    def test_actual_entrypoint_postwrite_human_change_no_success_or_retry(self):
        harness = self.cli_harness()
        self.cli_ready(harness)
        result = self.cli(harness, "run", FAKE_POSTCHANGE="1")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["error"], "human_hold")
        self.assertFalse((self.runtime / "released.json").exists())
        self.assertFalse((harness[5] / "wip-driver.lock").exists())
        second = self.cli(harness, "run")
        self.assertEqual(json.loads(second.stdout)["stopped"], "human_hold")
        self.assertEqual(sum(json.loads(line)[4] == "label" for line in harness[4].read_text().splitlines()), 1)

    def test_actual_entrypoint_lost_response_reconciled_by_exact_readback(self):
        harness = self.cli_harness()
        self.cli_ready(harness)
        result = self.cli(harness, "run", FAKE_LOST_RESPONSE="1")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(json.loads(result.stdout)["release"], "released_verified_reconciled")

    def test_actual_entrypoint_false_hold_guards_and_no_release_make_zero_writes(self):
        harness = self.cli_harness()
        self.cli_ready(harness)
        original = json.loads(harness[3].read_text())
        changes = [{"state_name": "Done", "state_group": "completed"}, {"assignees": ["person"]},
                   {"archived_at": D.iso(D.now())}, {"project": "foreign-board"}]
        for label in ("lifecycle:human", "lifecycle:needs-input", "lifecycle:review", "agent:failed", "lifecycle:another-hold"):
            changes.append({"label_names": original["label_names"] + [label], "labels": original["labels"] + ["hold-id"]})
        for comment_change in ({"actor_id": "foreign-actor"}, {"id": "copied-marker"},
                               {"text": original["comments"][0]["text"] + " other hold"}):
            comments = copy.deepcopy(original["comments"])
            comments[0].update(comment_change)
            changes.append({"comments": comments})
        for change in changes:
            with self.subTest(change=tuple(change)):
                # Each guard is independent; discard only the private synthetic
                # diagnostic latch from the preceding fixture case.
                import shutil
                shutil.rmtree(self.runtime.parent / ".bb37-diagnostics", ignore_errors=True)
                D.diagnostic_initialize(self.runtime)
                harness[3].write_text(json.dumps({**original, **change}))
                result = self.cli(harness, "run")
                value = json.loads(result.stdout)
                self.assertTrue(value.get("error") or value.get("stopped"), value)
                self.assertFalse((self.runtime / "released.json").exists())
                self.assertFalse((harness[5] / "wip-driver.lock").exists())
        shutil.rmtree(self.runtime.parent / ".bb37-diagnostics", ignore_errors=True)
        D.diagnostic_initialize(self.runtime)
        harness[3].write_text(json.dumps(original))
        result = self.cli(harness, "run", "--no-release")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(json.loads(result.stdout)["ac6_ready"])
        self.assertTrue(all(json.loads(line)[4] == "show" for line in harness[4].read_text().splitlines()))

    def test_actual_entrypoint_lease_contention_does_not_write(self):
        harness = self.cli_harness()
        self.cli_ready(harness)
        lock = harness[5] / "wip-driver.lock"
        D.immutable(lock, {"owner": "private-other-driver", "heartbeat_at": D.time.time(), "ttl": 120})
        result = self.cli(harness, "run")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(lock.read_text())["owner"], "private-other-driver")
        self.assertTrue(all(json.loads(line)[4] == "show" for line in harness[4].read_text().splitlines()))

    def test_actual_entrypoint_fresh_capture_of_hour_one_turn_is_valid(self):
        harness = self.cli_harness()
        for h, native in zip(D.GRAPH, ("UserPromptSubmit", "SessionStart", "PostToolUse")):
            self.add("graph-" + h, T0 + timedelta(hours=1), handlers=[h], native=native)
        self.all_day()
        wb = self.proof(recorded=D.now())
        raw = self.base / "early-turn.json"
        D.immutable(raw, wb)
        result = self.cli(harness, "import-waybill", str(raw))
        self.assertEqual(result.returncode, 0, result.stdout)
        report = json.loads(self.cli(harness, "report").stdout)
        self.assertTrue(report["gates"]["fresh_joined_graph_waybill"])
        self.assertFalse(report["ac6_ready"])

    def test_actual_entrypoint_rotates_three_candidates_and_retains_rejections(self):
        harness = self.cli_harness()
        self.cli_ready(harness)
        # Remove earlier proofs so only the actual capture entrypoint can create
        # natural provenance. A malformed first candidate must not starve good.
        import shutil
        for name in ("provenance", "witnesses", "waybills"):
            shutil.rmtree(self.runtime / name)
        good = self.proof(recorded=D.now())
        bad = copy.deepcopy(good)
        bad["spans"] = [s for s in bad["spans"] if s.get("name") != "code-review-graph-status"]
        early = T0 + timedelta(hours=23, minutes=29)
        self.add("incomplete-prompt", early, native="UserPromptSubmit", handlers=["codegraph-prompt"])
        self.sample(25)
        bad["clock"]["t0"] = D.iso(early)
        for span in bad["spans"]:
            if span.get("refs", {}).get("invocation_id") == "graph-codegraph-prompt":
                span["refs"]["invocation_id"] = "incomplete-prompt"
                if span.get("kind") == "handler":
                    span["attrs"].update(selected_at=D.iso(early), finished_at=D.iso(early+timedelta(seconds=1)))
                if span.get("kind") == "hook":
                    span["attrs"]["at"] = D.iso(early)
        source = self.base / "captures.json"
        source.write_text(json.dumps({"good": good, "bad": bad, "codex": self.proof(recorded=D.now(), cli="codex")}))
        log = self.base / "waybill.jsonl"
        fake = Path(harness[2]["HOME"]) / ".local/bin/waybill"
        fake.write_text("#!/usr/bin/python3\nimport sys,json,os\nfrom pathlib import Path\n"
            f"d=json.loads(Path({str(source)!r}).read_text()); log=Path({str(log)!r})\n"
            "with log.open('a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')\n"
            "a=sys.argv[1:]; cli=a[a.index('--cli')+1]\n"
            "if a[0]=='list':\n"
            f" c=[{{'cli':cli,'session_id':'native-session','turn_source':'transcript','received_at':{D.iso(T0+timedelta(hours=23,minutes=30))!r}}}]\n"
            f" if cli=='claude': c=[{{**c[0],'received_at':{D.iso(T0+timedelta(hours=23,minutes=28))!r}}},{{**c[0],'received_at':{D.iso(T0+timedelta(hours=23,minutes=29))!r}}}]+c\n"
            " print(json.dumps(c))\n"
            "else:\n"
            " assert a[0]=='capture' and a[a.index('--only')+1]=='hookhub,transcript'\n"
            " assert not any(k.startswith('WAYBILL_') for k in os.environ)\n"
            f" key='codex' if cli=='codex' else ('bad' if a[a.index('--at')+1]=={D.iso(T0+timedelta(hours=23,minutes=29))!r} else 'good')\n"
            " p=Path(a[a.index('-o')+1]); p.write_text(json.dumps(d[key])); p.chmod(0o600)\n")
        fake.chmod(0o700)
        result = self.cli(harness, "capture")
        self.assertEqual(result.returncode, 0, result.stdout)
        value = json.loads(result.stdout)
        self.assertEqual(value["attempted"], 3)
        report = json.loads(self.cli(harness, "report").stdout)
        self.assertTrue(report["gates"]["all_five_native_non_test_terminal"], report)
        first = [json.loads(line) for line in log.read_text().splitlines() if json.loads(line)[0] == "capture"]
        second = self.cli(harness, "capture")
        self.assertEqual(second.returncode, 0, second.stdout)
        self.assertEqual(json.loads(second.stdout)["attempted"], 0)
        self.assertTrue(json.loads(self.cli(harness, "report").stdout)["ac6_ready"])
        self.assertEqual(len(first), 3)
        self.assertEqual(len(list((self.runtime / "attempts").glob("*.json"))), 1)
        self.assertTrue(all(p.stat().st_mode & 0o077 == 0 for p in (self.runtime / "waybills").glob("*.json")))

    def test_actual_entrypoint_waits_for_missing_codex_then_refreshes_graph(self):
        harness = self.cli_harness()
        for handler, native in zip(D.GRAPH, ("UserPromptSubmit", "SessionStart", "PostToolUse")):
            self.add("graph-" + handler, T0 + timedelta(hours=23, minutes=30), handlers=[handler], native=native)
        self.all_day()
        self.provenance()
        # Discard only the scratch witness to model stale graph freshness.
        for path in (self.runtime / "witnesses").glob("*.json"):
            path.unlink()
        harness[3].write_text(json.dumps(self.ticket()))
        source = self.base / "fake-captures.json"
        source.write_text(json.dumps({"claude": self.proof(recorded=D.now())}))
        log = self.base / "fake-waybill.jsonl"
        fake = Path(harness[2]["HOME"]) / ".local/bin/waybill"
        fake.write_text("#!/usr/bin/python3\nimport sys,json\nfrom pathlib import Path\n"
            f"d=json.loads(Path({str(source)!r}).read_text()); log=Path({str(log)!r})\n"
            "a=sys.argv[1:]; log.open('a').write(json.dumps(a)+'\\n')\n"
            "if a[0]=='list': print('[]')\n"
            "else:\n"
            " p=Path(a[a.index('-o')+1]); p.write_text(json.dumps(d[a[a.index('--cli')+1]])); p.chmod(0o600)\n")
        fake.chmod(0o700)
        before = {p: p.read_bytes() for p in (self.runtime / "waybills").glob("*.json")}
        for _ in range(3):
            result = self.cli(harness, "run", "--no-release")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(json.loads(result.stdout)["ac6_ready"])
        self.assertEqual(before, {p: p.read_bytes() for p in (self.runtime / "waybills").glob("*.json")})
        self.assertFalse(any(json.loads(line)[0] == "capture" for line in log.read_text().splitlines()))
        self.add("notify", T0 + timedelta(hours=23, minutes=30, seconds=5),
                 handlers=["claude-notify"], native="Notification")
        self.sample(25)
        source.write_text(json.dumps({"claude": self.proof(recorded=D.now())}))
        result = self.cli(harness, "run", "--no-release")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["attested_native_terminal"]["claude-notify"], 1)
        self.assertFalse(json.loads(result.stdout)["gates"]["all_five_native_non_test_terminal"])
        for path in (self.runtime / "witnesses").glob("*.json"):
            path.unlink()  # scratch only: simulate a witness expiring before the next useful turn
        self.add("codex-prompt", T0 + timedelta(hours=23, minutes=31), cli="codex",
                 native="UserPromptSubmit", handlers=["codegraph-prompt"])
        self.add("codex-stop", T0 + timedelta(hours=23, minutes=31), cli="codex",
                 native="Stop", handlers=["codex-turn-notify"])
        self.sample(25)
        source.write_text(json.dumps({"claude": self.proof(recorded=D.now()),
                                      "codex": self.proof(recorded=D.now(), cli="codex")}))
        result = self.cli(harness, "run", "--no-release")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout)["gates"]["all_five_native_non_test_terminal"])
        self.assertFalse(json.loads(result.stdout)["gates"]["fresh_joined_graph_waybill"])
        result = self.cli(harness, "run", "--no-release")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout)["ac6_ready"], result.stdout)
        captured = [json.loads(line) for line in log.read_text().splitlines() if json.loads(line)[0] == "capture"]
        self.assertEqual([a[a.index("--cli") + 1] for a in captured], ["claude", "codex", "claude"])
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))
        self.assertFalse((self.runtime / "release-intent.json").exists())

    def test_actual_entrypoint_rejected_candidates_cannot_starve_later_turn(self):
        harness = self.cli_harness()
        for n in range(4):
            self.add(f"bad-prompt-{n}", T0 + timedelta(minutes=10 + n),
                     session=f"unverified-{n}", native="UserPromptSubmit", handlers=["codegraph-prompt"])
        self.sample()
        harness[3].write_text(json.dumps(self.ticket()))
        source = self.base / "good-turn.json"
        log = self.base / "candidate-captures.jsonl"
        fake = Path(harness[2]["HOME"]) / ".local/bin/waybill"
        fake.write_text("#!/usr/bin/python3\nimport sys,json\nfrom pathlib import Path\n"
            f"source=Path({str(source)!r}); log=Path({str(log)!r}); a=sys.argv[1:]\n"
            "if a[0]=='list': print('[]')\n"
            "else:\n"
            " log.open('a').write(json.dumps(a)+'\\n')\n"
            " p=Path(a[a.index('-o')+1]); p.write_text(source.read_text() if a[a.index('--session')+1]=='native-session' else '{}'); p.chmod(0o600)\n")
        fake.chmod(0o700)
        first = self.cli(harness, "run", "--no-release")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(json.loads(first.stdout)["capture"]["attempted"], 3)
        for handler, native in zip(D.GRAPH, ("UserPromptSubmit", "SessionStart", "PostToolUse")):
            self.add("graph-" + handler, T0 + timedelta(minutes=30), handlers=[handler], native=native)
        self.add("notify", T0 + timedelta(minutes=30), handlers=["claude-notify"], native="Notification")
        self.sample(2)
        source.write_text(json.dumps(self.proof(recorded=D.now())))
        second = self.cli(harness, "run", "--no-release")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(json.loads(second.stdout)["attested_native_terminal"]["claude-notify"], 1)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertTrue(any(a[a.index("--session") + 1] == "native-session" for a in calls[3:]))
        self.assertFalse(json.loads(second.stdout)["ac6_ready"])

    def test_actual_entrypoint_capture_reservation_refuses_before_external_write(self):
        harness = self.cli_harness(capture_budget=2 * D.MAX_FILE_BYTES - 1)
        self.add("prompt", T0 + timedelta(minutes=10), native="UserPromptSubmit", handlers=["codegraph-prompt"])
        self.sample()
        harness[3].write_text(json.dumps(self.ticket()))
        log = self.base / "budget-waybill.jsonl"
        fake = Path(harness[2]["HOME"]) / ".local/bin/waybill"
        fake.write_text("#!/usr/bin/python3\nimport sys,json\nfrom pathlib import Path\n"
                        f"Path({str(log)!r}).open('a').write(json.dumps(sys.argv[1:])+'\\n')\n"
                        "assert sys.argv[1]=='list'\nprint('[]')\n")
        fake.chmod(0o700)
        result = self.cli(harness, "run", "--no-release")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual(value["capture"], "private_capture_budget")
        self.assertFalse(value["ac6_ready"])
        self.assertEqual(list((self.runtime / "waybills").glob("*.json")), [])
        self.assertTrue(all(json.loads(line)[0] == "list" for line in log.read_text().splitlines()))

    def test_actual_entrypoint_native_clock_preroll_and_next_prompt_settle(self):
        harness = self.cli_harness()
        at = T0 + timedelta(hours=23, minutes=30)
        self.add("prompt", at, native="UserPromptSubmit", handlers=["codegraph-prompt"])
        self.sample(24)
        self.provenance()
        self.add("session-start", at - timedelta(seconds=31), native="SessionStart",
                 handlers=["code-review-graph-status"])
        self.add("next-prompt", at + timedelta(seconds=20), native="UserPromptSubmit", handlers=["codegraph-prompt"])
        self.add("settled-notify", at + timedelta(seconds=25), native="Notification", handlers=["claude-notify"])
        self.sample(25)
        proof = self.proof(recorded=D.now())
        proof["clock"]["t0"] = D.iso(at - timedelta(seconds=1))
        next(s for s in proof["spans"] if s.get("kind") == "prompt")["t0"] = 1000
        source = self.base / "window-proof.json"
        source.write_text(json.dumps(proof))
        log = self.base / "window-log.jsonl"
        fake = Path(harness[2]["HOME"]) / ".local/bin/waybill"
        fake.write_text("#!/usr/bin/python3\nimport sys,json\nfrom pathlib import Path\n"
            f"a=sys.argv[1:]; Path({str(log)!r}).open('a').write(json.dumps(a)+'\\n')\n"
            "if a[0]=='list': print('[]')\n"
            f"else: p=Path(a[a.index('-o')+1]); p.write_text(Path({str(source)!r}).read_text()); p.chmod(0o600)\n")
        fake.chmod(0o700)
        harness[3].write_text(json.dumps(self.ticket()))
        result = self.cli(harness, "capture")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertGreaterEqual(json.loads(result.stdout)["attempted"], 1)
        report = json.loads(self.cli(harness, "report").stdout)
        self.assertEqual(report["attested_native_terminal"]["code-review-graph-status"], 1)
        self.assertEqual(report["attested_native_terminal"]["claude-notify"], 1)
        self.assertFalse(report["ac6_ready"])

    def test_actual_entrypoint_rejection_does_not_retry_with_time_but_new_evidence_does(self):
        harness = self.cli_harness()
        at = T0 + timedelta(minutes=10)
        self.add("prompt", at, native="UserPromptSubmit", handlers=["codegraph-prompt"])
        self.sample()
        harness[3].write_text(json.dumps(self.ticket()))
        log = self.base / "rejection-log.jsonl"
        fake = Path(harness[2]["HOME"]) / ".local/bin/waybill"
        fake.write_text("#!/usr/bin/python3\nimport sys,json\nfrom pathlib import Path\n"
            f"a=sys.argv[1:]; Path({str(log)!r}).open('a').write(json.dumps(a)+'\\n')\n"
            "if a[0]=='list': print('[]')\n"
            "else: p=Path(a[a.index('-o')+1]); p.write_text('{}'); p.chmod(0o600)\n")
        fake.chmod(0o700)
        first = json.loads(self.cli(harness, "capture").stdout)
        self.assertEqual(first["attempted"], 1)
        before = {p: p.read_bytes() for p in (self.runtime / "waybills").glob("*.json")}
        attempt = next((self.runtime / "attempts").glob("*.json"))
        historical = json.loads(attempt.read_text())
        historical["attempts"][0]["at"] = D.iso(D.now() - timedelta(days=5))
        attempt.write_text(json.dumps(historical))  # scratch-only time progression
        for _ in range(4):
            self.assertEqual(json.loads(self.cli(harness, "capture").stdout)["attempted"], 0)
        self.assertEqual(before, {p: p.read_bytes() for p in (self.runtime / "waybills").glob("*.json")})
        self.add("new-notify", at + timedelta(seconds=10), native="Notification", handlers=["claude-notify"])
        self.sample(2)
        self.assertEqual(json.loads(self.cli(harness, "capture").stdout)["attempted"], 1)
        self.assertEqual(sum(json.loads(line)[0] == "capture" for line in log.read_text().splitlines()), 2)
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["ac6_ready"])

    def test_actual_entrypoint_repeated_guard_diagnostics_are_private_and_durable(self):
        harness = self.cli_harness()
        config = self.runtime / "config.json"
        original = json.loads(config.read_bytes())
        original["desk_code"] = "wrong-private-fixture"
        config.write_text(json.dumps(original))
        before = config.read_bytes()
        for _ in range(3):
            result = self.cli(harness, "report")
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stderr)["collector_error"], "desk_version_changed")
            self.assertEqual(json.loads(result.stdout)["error"], "desk_version_changed")
        self.assertEqual(config.read_bytes(), before)
        folder = self.runtime.parent / ".bb37-diagnostics" / D.digest(str(self.runtime))
        counts = folder / "counts.json"
        self.assertEqual(json.loads(counts.read_bytes()), {"desk_version_changed": 3, "run_failed": 0})
        self.assertEqual(counts.stat().st_mode & 0o077, 0)
        self.assertEqual(folder.stat().st_mode & 0o077, 0)
        self.assertNotIn("wrong-private-fixture", counts.read_text())
        self.assertEqual(D.error_code(D.Refusal("secret-private-value")), "unknown_refusal")
        self.assertEqual(D.error_code(ValueError("secret-private-value")), "invalid_data")

    def test_actual_entrypoint_stale_complete_view_blocked_after_run_failure(self):
        harness = self.cli_harness()
        self.cli_ready(harness)
        self.assertTrue(json.loads(self.cli(harness, "report").stdout)["ac6_ready"])
        config = self.runtime / "config.json"
        old = config.read_bytes()
        wrong = json.loads(old)
        wrong["desk_code"] = "wrong-private-fixture"
        config.write_text(json.dumps(wrong))
        failed = self.cli(harness, "run", "--no-release")
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(json.loads(failed.stderr)["collector_error"], "desk_version_changed")
        config.write_bytes(old)  # scratch-only restore for this counterfactual
        value = json.loads(self.cli(harness, "report").stdout)
        self.assertEqual(value["failed_runs"], 1)
        self.assertFalse(value["gates"]["complete_interval_coverage"])
        self.assertFalse(value["ac6_ready"])

    def test_actual_entrypoint_pending_limit_refuses_without_overwriting_checkpoint(self):
        harness = self.cli_harness(pending_budget=2)
        harness[3].write_text(json.dumps(self.ticket()))
        fake = Path(harness[2]["HOME"]) / ".local/bin/waybill"
        fake.write_text("#!/usr/bin/python3\nprint('[]')\n")
        fake.chmod(0o700)
        for n in range(2):
            self.add(f"pending-{n}", T0 + timedelta(minutes=1), handlers=(), invocation_status="received")
        first = self.cli(harness, "run", "--no-release")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        before = {p: p.read_bytes() for p in (self.runtime / "samples").glob("*.json")}
        self.add("pending-over-limit", T0 + timedelta(minutes=2), handlers=(), invocation_status="received")
        for _ in range(2):
            failed = self.cli(harness, "run", "--no-release")
            self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
            self.assertEqual(json.loads(failed.stderr)["collector_error"], "pending_budget")
        self.assertEqual(before, {p: p.read_bytes() for p in (self.runtime / "samples").glob("*.json")})
        counts = self.runtime.parent / ".bb37-diagnostics" / D.digest(str(self.runtime)) / "counts.json"
        self.assertEqual(json.loads(counts.read_bytes())["pending_budget"], 2)
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["ac6_ready"])

    def test_actual_entrypoint_daily_peak_pending_delta_and_prune(self):
        # 24,000 invocations/day, 1,000 per hour, 50/hour stuck pending. This is
        # an explicit synthetic capacity assumption, not a measured live peak.
        harness = self.cli_harness()
        harness[3].write_text(json.dumps(self.ticket()))
        fake = Path(harness[2]["HOME"]) / ".local/bin/waybill"
        fake.write_text("#!/usr/bin/python3\nprint('[]')\n")
        fake.chmod(0o700)
        for hour in range(24):
            received = D.iso(T0 + timedelta(hours=hour, minutes=1))
            invs = [(f"peak-{hour}-{n}", "claude", "PostToolUse", "post_tool", "fixture-session",
                     "generated", received, "received" if n < 50 else "succeeded") for n in range(1000)]
            executions = [(v[0], "code-review-graph-update", "started" if n < 50 else "succeeded",
                           "" if n < 50 else "handler_completed", None if n < 50 else received, 0)
                          for n, v in enumerate(invs)]
            self.db.executemany("INSERT INTO invocations VALUES(?,?,?,?,?,?,?,?)", invs)
            self.db.executemany("INSERT INTO executions VALUES(?,?,?,?,?,?)", executions)
            self.db.commit()
            status = self.base / "status.json"
            data = json.loads(status.read_bytes())
            data["generated_at"] = D.iso(D.now())
            status.write_text(json.dumps(data))
            result = self.cli(harness, "run", "--no-release")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = self.cli(harness, "report")
        self.assertEqual(report.returncode, 0, report.stderr)
        value = json.loads(report.stdout)
        self.assertFalse(value["gates"]["all_in_window_invocations_terminal"])
        self.assertFalse(value["ac6_ready"])
        samples = D.load_samples(self.runtime, self.config)
        state = D.view(self.config, samples)
        self.assertEqual(len(state["pending"]), 1200)
        self.assertEqual(len(state["rows"]), 24000)
        self.assertTrue(all(len(s.get("pending_delta", {}).get("upsert", [])) <= 50 for s in samples))
        size = sum(p.stat().st_size for p in (self.runtime / "samples").glob("*.json"))
        self.assertLess(size, D.MAX_LEDGER_BYTES)
        before = {p: p.read_bytes() for p in (self.runtime / "samples").glob("*.json")}
        self.db.execute("DELETE FROM invocations WHERE invocation_id='peak-0-0'")
        self.db.commit()
        result = self.cli(harness, "run", "--no-release")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        self.assertIn("pending_pruned_or_reused", state["invalid"])
        self.assertEqual(len(state["pending"]), 1200)
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))
        again = self.cli(harness, "run", "--no-release")
        self.assertEqual(again.returncode, 1)
        self.assertEqual(json.loads(again.stderr)["collector_error"], "window_invalid_new_window_required")
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["ac6_ready"])

    def test_cli_reused_and_pruned_pending_identity_roundtrip(self):
        harness = self.cli_harness()
        harness[3].write_text(json.dumps(self.ticket()))
        fake = Path(harness[2]["HOME"]) / ".local/bin/waybill"
        fake.write_text("#!/usr/bin/python3\nprint('[]')\n")
        fake.chmod(0o700)
        for i in range(3):
            self.add(f"original-{i}", T0 + timedelta(minutes=1), handlers=(), invocation_status="received")
        self.assertEqual(self.cli(harness, "run", "--no-release").returncode, 0)
        old = D.view(self.config, D.load_samples(self.runtime, self.config))["pending"]
        ids = [self.db.execute("SELECT rowid FROM invocations WHERE invocation_id=?", (f"original-{i}",)).fetchone()[0] for i in range(3)]
        for i, row in enumerate(ids):
            self.db.execute("DELETE FROM invocations WHERE rowid=?", (row,))
            if i < 2:
                self.db.execute("INSERT INTO invocations(rowid,invocation_id,cli,native,role,session_id,identity_kind,received_at,status) VALUES(?,?,?,?,?,?,?,?,?)",
                    (row, f"replacement-{i}", "claude", "PostToolUse", "post_tool", "fixture", "generated", D.iso(T0 + timedelta(hours=1, minutes=1)), "received" if i == 0 else "succeeded"))
        self.db.commit()
        result = self.cli(harness, "run", "--no-release")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        self.assertTrue({(p["rowid"], p["invocation"]) for p in old} <= {(p["rowid"], p["invocation"]) for p in state["pending"]})
        self.assertIn(D.identity("replacement-0"), {p["invocation"] for p in state["pending"]})
        self.assertIn("pending_pruned_or_reused", state["invalid"])
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["ac6_ready"])

    def test_cli_stopped_and_distinct_repeated_failure_counters(self):
        harness = self.cli_harness()
        self.cli_ready(harness)
        ticket = json.loads(harness[3].read_text())
        ticket["label_names"].append("lifecycle:human")
        ticket["labels"].append("human-fixture")
        harness[3].write_text(json.dumps(ticket))
        r = self.cli(harness, "run", "--no-release")
        self.assertEqual(json.loads(r.stdout)["stopped"], "human_hold")
        cfg = self.runtime / "config.json"
        original = cfg.read_bytes()
        for key in ("desk_code", "python", "desk_code", "python"):
            wrong = json.loads(original); wrong[key] = "private-value"
            cfg.write_text(json.dumps(wrong))
            self.assertEqual(self.cli(harness, "run", "--no-release").returncode, 1)
        cfg.write_bytes(original)
        counts = json.loads((D.diagnostic_folder(self.runtime) / "counts.json").read_text())
        self.assertEqual((counts["missed_pass"], counts["human_hold"], counts["desk_version_changed"], counts["interpreter_version_changed"], counts["run_failed"]), (1, 1, 2, 2, 5))
        report = json.loads(self.cli(harness, "report").stdout)
        self.assertFalse(report["ac6_ready"])
        self.assertFalse((self.runtime / "released.json").exists())

    def test_cli_diagnostic_validation_is_fail_closed(self):
        harness = self.cli_harness(); self.cli_ready(harness)
        path = D.diagnostic_folder(self.runtime) / "counts.json"
        baseline = path.read_bytes()
        samples = {p: p.read_bytes() for p in (self.runtime / "samples").glob("*.json")}
        cases = [b'{}', b'{"run_failed":-1}', b'{"run_failed":true}', b'{"run_failed":1000000001}',
                 b'{"run_failed":0,"PRIVATE_UNKNOWN":0}', b'{', b' ' * 65537]
        for payload in cases:
            path.write_bytes(payload)
            result = self.cli(harness, "report")
            self.assertEqual(result.returncode, 0, result.stderr)
            value = json.loads(result.stdout)
            self.assertFalse(value["diagnostics_ok"]); self.assertIsNone(value["failed_runs"])
            self.assertFalse(value["ac6_ready"])
            self.assertNotIn(b"PRIVATE_UNKNOWN", result.stdout + result.stderr)
        path.write_bytes(baseline)
        path.chmod(0o644)
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["diagnostics_ok"])
        path.chmod(0o600)
        path.unlink()
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["diagnostics_ok"])
        path.symlink_to(self.runtime / "config.json")
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["diagnostics_ok"])
        path.unlink(); path.write_bytes(baseline); path.chmod(0o600)
        folder = path.parent
        folder.chmod(0o755)
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["diagnostics_ok"])
        folder.chmod(0o700)
        self.assertTrue(json.loads(self.cli(harness, "report").stdout)["diagnostics_ok"])
        self.assertEqual(samples, {p: p.read_bytes() for p in (self.runtime / "samples").glob("*.json")})
        self.assertEqual(D.error_code(D.Refusal("invalid_data")), "invalid_data")

    def test_cli_unavailable_diagnostics_preserve_unknown_after_recovery(self):
        import fcntl
        harness = self.cli_harness(); self.cli_ready(harness)
        folder = D.diagnostic_folder(self.runtime)
        cfg = self.runtime / "config.json"; original = cfg.read_bytes()
        wrong = json.loads(original); wrong["desk_code"] = "private-value"; cfg.write_text(json.dumps(wrong))
        lock = os.open(folder / "lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            failed = self.cli(harness, "run", "--no-release")
            self.assertEqual(failed.returncode, 1)
            self.assertIn(b'diagnostic_unavailable', failed.stderr)
        finally:
            os.close(lock)
        cfg.write_bytes(original)
        report = json.loads(self.cli(harness, "report").stdout)
        self.assertFalse(report["diagnostics_ok"]); self.assertFalse(report["ac6_ready"])
        self.assertTrue(D.attempt_path(self.runtime).exists())

    def test_cli_missing_and_write_failed_diagnostics_latch_unknown(self):
        harness = self.cli_harness(); self.cli_ready(harness)
        folder = D.diagnostic_folder(self.runtime)
        saved = folder.with_name("saved-fixture")
        folder.rename(saved)
        folder.write_text("private synthetic blocker")
        failed = self.cli(harness, "run", "--no-release")
        self.assertEqual(failed.returncode, 1)
        self.assertIn(b"diagnostic_unavailable", failed.stderr)
        folder.unlink(); saved.rename(folder)
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["diagnostics_ok"])
        D.attempt_path(self.runtime).unlink()  # independent synthetic failure case
        check = harness[0]
        source = check.read_text().replace('if __name__ == "__main__":',
            'def fail_replace(*args):\n    raise OSError("SYNTHETIC_PRIVATE_WRITE")\nos.replace = fail_replace\n\nif __name__ == "__main__":')
        check.write_text(source)
        failed = self.cli(harness, "run", "--no-release")
        self.assertEqual(failed.returncode, 1)
        self.assertIn(b"diagnostic_unavailable", failed.stderr)
        self.assertNotIn(b"SYNTHETIC_PRIVATE_WRITE", failed.stderr + failed.stdout)
        # Restore only the fake runner to its pinned bytes.
        check.write_text(source.replace('def fail_replace(*args):\n    raise OSError("SYNTHETIC_PRIVATE_WRITE")\nos.replace = fail_replace\n\n', ''))
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["ac6_ready"])

    def test_cli_serializes_duplicate_against_release(self):
        import subprocess
        import time
        harness = self.cli_harness(); self.cli_ready(harness)
        gate, proceed = self.base / "git-blocked", self.base / "proceed"
        git = Path(harness[2]["HOME"]) / ".local/bin/git"
        first, rest = git.read_text().split("\n", 1)
        git.write_text(first + "\nimport time\nfrom pathlib import Path\n" +
            f"gate=Path({str(gate)!r}); proceed=Path({str(proceed)!r})\n" +
            "gate.write_text('blocked')\nfor _ in range(300):\n if proceed.exists(): break\n time.sleep(.05)\nelse: raise RuntimeError('fixture timeout')\n" + rest)
        git.chmod(0o700)
        proc = subprocess.Popen([sys.executable, "-I", "-B", str(harness[0]), "--runtime", str(self.runtime), "run"],
                                cwd=harness[1], env=harness[2], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 15
            while not gate.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(gate.exists(), "first collector did not reach pre-lease")
            counts = D.diagnostic_folder(self.runtime) / "counts.json"
            before = counts.read_bytes()
            duplicate = self.cli(harness, "run", "--no-release")
            self.assertEqual(duplicate.returncode, 1)
            self.assertEqual(json.loads(duplicate.stdout)["error"], "collector_active")
            self.assertEqual(counts.read_bytes(), before)
            self.assertTrue(D.attempt_path(self.runtime).exists())
            proceed.write_text("go")
            stdout, stderr = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout)["release"], "released_verified")
            self.assertEqual(counts.read_bytes(), before)
            self.assertFalse(D.attempt_path(self.runtime).exists())
        finally:
            if proc.poll() is None:
                proc.kill(); proc.communicate(timeout=5)

    def test_cli_interrupted_owned_attempt_prevents_release(self):
        harness = self.cli_harness(); self.cli_ready(harness)
        check = harness[0]; original = check.read_text()
        marker = "            ATTEMPT_ACTIVE = True\n            diagnostic_read(runtime)"
        injected = original.replace(marker, "            ATTEMPT_ACTIVE = True\n            os._exit(73)\n            diagnostic_read(runtime)")
        self.assertNotEqual(original, injected); check.write_text(injected)
        self.assertEqual(self.cli(harness, "run").returncode, 73)
        check.write_text(original)
        self.assertTrue(D.attempt_path(self.runtime).exists())
        result = self.cli(harness, "run")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["ac6_ready"])
        self.assertFalse((self.runtime / "released.json").exists())

    def test_cli_repeated_distinct_stops_durable_without_stdout(self):
        harness = self.cli_harness(); self.cli_ready(harness)
        original = json.loads(harness[3].read_text())
        human = copy.deepcopy(original); human["label_names"].append("lifecycle:human"); human["labels"].append("human-fixture")
        assigned = copy.deepcopy(original); assigned["assignees"] = ["private-fixture"]
        protected = copy.deepcopy(original); protected["label_names"].append("lifecycle:review"); protected["labels"].append("review-fixture")
        for ticket in (human, assigned, protected, human, assigned, protected):
            harness[3].write_text(json.dumps(ticket))
            result = self.cli(harness, "run", "--no-release")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(b"private-fixture", result.stderr)
        counts = json.loads((D.diagnostic_folder(self.runtime) / "counts.json").read_text())
        self.assertEqual({key: counts[key] for key in ("human_hold", "assignment_changed", "protected_label", "missed_pass", "run_failed")},
                         {"human_hold": 2, "assignment_changed": 2, "protected_label": 2, "missed_pass": 6, "run_failed": 6})
        self.assertTrue(all(json.loads(line)[4] == "show" for line in harness[4].read_text().splitlines()))
        self.assertFalse((self.runtime / "released.json").exists())
        self.assertFalse(json.loads(self.cli(harness, "report").stdout)["ac6_ready"])

    def test_cli_unknown_exception_does_not_leak(self):
        harness = self.cli_harness()
        check = harness[0]
        text = check.read_text().replace('config = config_at(runtime)\n            if args.action == "run":',
            'raise RuntimeError("SYNTHETIC_PRIVATE_EXCEPTION")\n            config = config_at(runtime)\n            if args.action == "run":')
        check.write_text(text)
        result = self.cli(harness, "report")
        self.assertEqual(json.loads(result.stdout)["error"], "unexpected_error")
        self.assertNotIn(b"SYNTHETIC_PRIVATE_EXCEPTION", result.stdout + result.stderr)

    @unittest.skipUnless(os.environ.get("BB37_HEAVY_PEAK") == "1", "isolated heavy peak gate")
    def test_cli_peak_five_handlers_ten_minute_cadence(self):
        harness = self.cli_harness()
        harness[3].write_text(json.dumps(self.ticket()))
        fake = Path(harness[2]["HOME"]) / ".local/bin/waybill"
        fake.write_text("#!/usr/bin/python3\nprint('[]')\n"); fake.chmod(0o700)
        check = harness[0]
        code = check.read_text().replace("return datetime.now(UTC)",
            "return datetime.fromisoformat(os.environ['BB37_FIXTURE_NOW']).astimezone(UTC)")
        check.write_text(code)
        # This scratch-only source is pinned anew, never a live window.
        config_path = self.runtime / "config.json"
        cfg = json.loads(config_path.read_text()); cfg["desk_code"] = D.digest(check.read_bytes())
        config_path.write_text(json.dumps(cfg)); self.config = cfg
        for tick in range(144):
            count = 167 if tick < 96 else 166  # 24,000 invocations/day
            received = D.iso(T0 + timedelta(minutes=10*tick, seconds=1))
            invs = [(f"cadence-{tick}-{n}", "claude", "PostToolUse", "post_tool", "fixture-session",
                     "generated", received, "received" if n < (9 if tick < 48 else 8) else "succeeded") for n in range(count)]
            executions = [(v[0], h, "started" if v[-1] == "received" else "succeeded",
                           "" if v[-1] == "received" else "handler_completed", None if v[-1] == "received" else received, 0)
                          for v in invs for h in D.HANDLERS]
            self.db.executemany("INSERT INTO invocations VALUES(?,?,?,?,?,?,?,?)", invs)
            self.db.executemany("INSERT INTO executions VALUES(?,?,?,?,?,?)", executions); self.db.commit()
            at = T0 + timedelta(minutes=10*(tick+1), seconds=D.SETTLE_S)
            statusfile = self.base / "status.json"
            status = json.loads(statusfile.read_bytes()); status["generated_at"] = D.iso(at)
            statusfile.write_text(json.dumps(status))
            result = self.cli(harness, "run", "--no-release", BB37_FIXTURE_NOW=at.isoformat())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        self.assertEqual(len(state["pending"]), 1200)
        self.assertEqual(len(state["rows"]), 120000)
        self.assertLess(sum(p.stat().st_size for p in (self.runtime / "samples").glob("*.json")), D.MAX_LEDGER_BYTES)
        self.db.execute("UPDATE invocations SET status='succeeded' WHERE invocation_id='cadence-0-0'")
        self.db.execute("UPDATE executions SET status='succeeded',reason='handler_completed',finished_at=? WHERE invocation_id='cadence-0-0'", (D.iso(T0 + timedelta(hours=24)),))
        self.db.execute("DELETE FROM invocations WHERE invocation_id='cadence-0-1'"); self.db.commit()
        at = T0 + timedelta(hours=24, minutes=3)
        statusfile = self.base / "status.json"
        status = json.loads(statusfile.read_bytes()); status["generated_at"] = D.iso(at)
        statusfile.write_text(json.dumps(status))
        r = self.cli(harness, "run", "--no-release", BB37_FIXTURE_NOW=at.isoformat())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        self.assertEqual(len(state["pending"]), 1199)
        self.assertIn("pending_pruned_or_reused", state["invalid"])

    def test_human_hold_stops_before_sampling_capture_and_lease(self):
        ticket = self.ticket()
        ticket["label_names"].append("lifecycle:human")
        with (patch.object(D.Px, "show", return_value=ticket), patch.object(D, "sample_once") as sample,
              patch.object(D, "capture_candidate") as capture, patch.object(D, "release_hold") as release):
            result = D.run(self.runtime)
        self.assertEqual(result["stopped"], "human_hold")
        sample.assert_not_called()
        capture.assert_not_called()
        release.assert_not_called()


if __name__ == "__main__":
    unittest.main()
