#!/usr/bin/env python3
"""Disposable SQLite/private runtime/fake-px tests. No live writes or services."""
import copy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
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

    def proof(self, recorded=None):
        recorded = recorded or T0 + timedelta(hours=24)
        state = D.view(self.config, D.load_samples(self.runtime, self.config))
        spans = []
        for handler in D.GRAPH:
            row = next(r for r in state["rows"].values() if r["handler"] == handler and r["status"] == "succeeded")
            iid = "graph-" + handler
            spans.append({"kind": "handler", "name": handler, "component": "hook-hub", "status": "ok",
                          "reason": "handler_completed", "evidence": ["hookhub"],
                          "refs": {"invocation_id": iid, "handler_id": handler},
                          "attrs": {"receipt_status": "succeeded", "finished_at": row["finished_at"],
                                    "exit_code": 0, "selected_at": row["received_at"]}})
        return {"format": "33god.waybill", "version": 1, "recorded_at": D.iso(recorded),
                "recorder": {"name": "waybill", "mode": "capture", "version": "1.0.0"},
                "clock": {"t0": D.iso(T0 + timedelta(hours=23, minutes=30)),
                          "t_end": D.iso(T0 + timedelta(hours=23, minutes=31))},
                "origin": {"session_id": "native-session", "cli": "claude"},
                "sources": [{"id": "hookhub", "status": "ok", "error": None}], "spans": spans,
                "prompt": {"text": "PRIVATE_DO_NOT_EXPOSE"}}

    def provenance(self):
        for cli in ("claude", "codex"):
            D.attest(self.runtime, self.config, cli, "native-session", self.config["start"], self.config["end"])

    def passing_setup(self):
        for handler, native in zip(D.GRAPH, ("UserPromptSubmit", "SessionStart", "PostToolUse")):
            self.add("graph-" + handler, T0 + timedelta(hours=23, minutes=30), handlers=[handler], native=native)
        self.add("notify", T0 + timedelta(hours=23, minutes=30), handlers=["claude-notify"], native="Notification")
        self.add("codex", T0 + timedelta(hours=23, minutes=30), cli="codex", native="Stop", handlers=["codex-turn-notify"])
        self.all_day()
        self.provenance()
        with patch.object(D, "now", return_value=T0 + timedelta(hours=24)):
            raw = self.base / "evidence.json"
            D.immutable(raw, self.proof())
            D.import_waybill(self.runtime, self.config, raw)

    def ticket(self):
        return {"id": "test-ticket", "project": D.BOARD, "ref": "BB-37", "sequence_id": 37,
                "state_name": "In Progress", "state_group": "started", "state": "started-id",
                "is_draft": False, "archived_at": None, "deleted_at": None, "completed_at": None,
                "assignees": [], "label_names": ["lifecycle:triaged", "lifecycle:blocked", "agent:working", "bug"],
                "labels": ["triaged-id", "blocked-id", "working-id", "bug-id"],
                "updated_at": D.iso(T0), "comments": [{"created_at": D.iso(T0 + timedelta(minutes=1)),
                "actor_id": ACTOR, "text": D.hold_text(self.config)}]}

    def test_exact_24h_nonvacuous_pass_and_freshness(self):
        self.passing_setup()
        result = D.report(self.runtime, self.config, T0 + timedelta(hours=24))
        self.assertTrue(result["ac6_ready"], result)
        self.assertFalse(D.report(self.runtime, self.config, T0 + timedelta(hours=23, minutes=59))["ac6_ready"])
        self.assertFalse(D.report(self.runtime, self.config, T0 + timedelta(hours=26))["gates"]["fresh_joined_graph_waybill"])
        self.assertEqual(result["attested_native_terminal"], {h: 1 for h in D.HANDLERS})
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
        with self.assertRaises(D.Refusal):
            D.attest(self.runtime, self.config, "codex", "bb37-fixture", self.config["start"], self.config["end"])

    def test_late_terminal_revisit_and_dedup_after_overlap(self):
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
        self.assertEqual(result["attested_native_terminal"], {"claude-notify": 1})
        self.assertEqual(result["counts"]["claude-notify"], {"succeeded/handler_completed": 1})
        self.assertFalse(D.view(self.config, D.load_samples(self.runtime, self.config))["pending"])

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
        for span in wb["spans"]:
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

        with patch.object(D, "command", isolated_command):
            verdict = D.release_hold(self.runtime, self.config, px, {"ac6_ready": True})
        self.assertIn("px_atomic_label_guard_unavailable", verdict)
        self.assertEqual([a[3] for a in calls if len(a) > 3 and a[1] == "-I"], ["acquire", "held", "release"])
        owners = [a[5] for a in calls if len(a) > 5 and a[1] == "-I"]
        self.assertEqual(len(set(owners)), 1)
        self.assertTrue(all(json.loads(line)[4:] == ["show", "BB-37", "--json"] for line in log.read_text().splitlines()))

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
        with patch.object(D, "command", command), self.assertRaisesRegex(D.Refusal, "concurrent"):
            D.release_hold(self.runtime, self.config, FakePx(), {"ac6_ready": True})
        self.assertEqual(calls[-1][3], "release")

    def test_capture_is_readonly_bounded_and_keeps_raw_private(self):
        self.passing_setup()
        at = T0 + timedelta(hours=24)
        row = {"turn_source": "transcript", "cli": "claude", "session_id": "native-session",
               "received_at": D.iso(T0 + timedelta(hours=23, minutes=30)),
               "prompt": "PRIVATE_CANDIDATE_NOT_FOR_REPORT"}
        calls = []
        def command(argv, **kw):
            calls.append((argv, kw))
            if argv[1] == "list":
                return json.dumps([row]).encode()
            self.assertEqual(argv[1], "capture")
            self.assertEqual(argv[argv.index("--only") + 1], "hookhub")
            self.assertEqual(argv[argv.index("--timeout") + 1], "5")
            self.assertNotIn("--deep", argv)
            self.assertNotIn("publish", argv)
            output = Path(argv[argv.index("-o") + 1])
            D.immutable(output, self.proof())
            return b"not exposed"
        with (patch.object(D, "now", return_value=at), patch.object(D, "command", command),
              patch.dict(os.environ, {"WAYBILL_HOOKHUB_DB": "/foreign/journal", "WAYBILL_PYTHON": "/foreign/python"})):
            result = D.capture_candidate(self.runtime, self.config)
        self.assertEqual(len(calls), 2)
        self.assertEqual([c[1]["timeout"] for c in calls], [15, 25])
        self.assertTrue(all(not any(k.startswith("WAYBILL_") for k in c[1]["env"]) for c in calls))
        self.assertNotIn("PRIVATE_CANDIDATE", json.dumps(result))
        with (patch.object(D, "now", return_value=at), patch.object(D, "command", return_value=json.dumps([
                {**row, "session_id": "unmarked-synthetic-session"}]).encode())):
            with self.assertRaisesRegex(D.Refusal, "no_attested_native_candidate"):
                D.capture_candidate(self.runtime, self.config)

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
        result = D.subprocess.run(["/usr/bin/python3", "-I", str(Path(__file__).with_name("check.py")),
                                   "--runtime", str(empty), "run", "--no-release"],
                                  stdout=D.subprocess.PIPE, stderr=D.subprocess.PIPE, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout), {"ac6_ready": False, "error": "regular_file_required", "release": "none"})
        self.assertFalse((empty / "config.json").exists())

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
