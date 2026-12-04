"""Tests for ops/live/artifact-parity.py. Stdlib unittest; no network, no docker, no mc.

Run: python3 -m unittest discover -s ops/live -p 'test_artifact_parity.py'
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("artifact_parity", Path(__file__).with_name("artifact-parity.py"))
ap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ap)
REAL_SEND_NTFY = ap.send_ntfy  # other tests monkeypatch ap.send_ntfy

NOW = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.timezone.utc)


def iso(minutes_ago: float) -> str:
    return (NOW - dt.timedelta(minutes=minutes_ago)).isoformat()


class FakeSources(ap.Sources):
    def __init__(self, tmp: Path, mc=None, share=None, videos=None, events=None, created=0, vault_events=None,
                 hook_rows=None, holds=(), outbox=(), vault_holds=(), projections=()):
        self.mc, self.share, self.videos = mc or [], share or [], videos or []
        self.events, self.created = events or [], created
        self.vault_events, self.hook_rows = vault_events or [], hook_rows or []
        self.sidecar, self.vault = tmp / "sidecar.sqlite3", tmp / "vault.sqlite3"
        self.sidecar.unlink(missing_ok=True); self.vault.unlink(missing_ok=True)
        c = sqlite3.connect(self.sidecar)
        c.executescript("""create table artifacts(artifact_id text);
            create table holds(hold_id text primary key, record_json text, held_at text, resolution text);
            create table outbox(event_id text, created_at text, attempts int, published_at text, last_error text);""")
        c.executemany("insert into holds values (?,?,?,?)", holds)
        c.executemany("insert into outbox values (?,?,?,?,?)", outbox)
        c.commit(); c.close()
        v = sqlite3.connect(self.vault)
        v.executescript("""create table projections(event_id text primary key);
            create table holds(event_id text, kind text, reason text, held_at text, resolution text);""")
        v.executemany("insert into projections values (?)", [(p,) for p in projections])
        v.executemany("insert into holds values (?,?,?,?,?)", vault_holds)
        v.commit(); v.close()

    def mc_list(self, bucket):
        return self.mc if bucket == "projects" else self.share

    def r2_videos(self):
        return self.videos

    def psql_rows(self, sql):
        if "agent.tool.requested" in sql:
            return self.hook_rows
        if "count(*)" in sql:
            return [{"n": self.created}]
        if "project.artifact.published" in sql:
            return self.events
        return self.vault_events


def args(tmp: Path, **kw):
    argv = ["--state-dir", str(tmp / "state"), "--metrics-file", str(tmp / "m.prom"),
            "--sidecar-db", str(tmp / "sidecar.sqlite3"), "--vault-db", str(tmp / "vault.sqlite3")]
    a = ap.parse_args(argv)
    for k, v in kw.items():
        setattr(a, k, v)
    return a


class PublishedLeg(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def row(self, key, minutes_ago=600):
        return {"key": key, "mtime": iso(minutes_ago), "size": 10}

    def test_listing_rules_ignore_hubs_legacy_and_shallow_keys(self):
        rows = [self.row("tolt/index-abc123.html"), self.row("tolt/0e583358-6ae5-450a/some/index.html"),
                self.row("tolt/2026-12-01/x.html"), self.row("tolt/2026-12-01/page/index.html"),
                self.row("tolt/2026-12-01/page/a.css")]
        got = ap.minio_artifacts(rows)
        self.assertEqual(list(got), [("tolt", "2026-12-01", "page")])
        self.assertEqual(got[("tolt", "2026-12-01", "page")]["files"], 2)

    def test_missing_matched_pending_and_window(self):
        share_token = "a" * 24
        src = FakeSources(
            self.tmp,
            mc=[self.row("p/2026-12-04/seen/index.html"), self.row("p/2026-12-04/lost/index.html"),
                self.row("p/2026-12-04/fresh/index.html", minutes_ago=5),
                self.row("p/2026-10-01/ancient/index.html", minutes_ago=60 * 24 * 60)],
            share=[self.row(f"{share_token}/secret/index.html")],
            videos=[{"name": "vid", "kind": "video", "updated": iso(900)}],
            events=[{"host": "minio-projects", "project": "p", "url_date": "2026-12-04", "name": "seen"},
                    {"host": "r2-video", "name": "vid"}])
        leg = ap.leg_published(src, NOW, args(self.tmp))
        ids = {m["id"] for m in leg["misses"]}
        self.assertEqual(ids, {"minio-projects:p/2026-12-04/lost", f"minio-share:secret@{hashlib.sha256(share_token.encode()).hexdigest()[:12]}"})
        self.assertEqual(leg["pending_in_grace"], 1)
        self.assertEqual(leg["expected"], 5 - 0)  # seen, lost, fresh, share, video (ancient is out of window)
        self.assertNotIn(share_token, json.dumps(leg))  # bearer token never reported

    def test_republish_after_event_is_a_miss_but_inside_slack_is_not(self):
        ev = lambda name, mins_ago: {"host": "minio-projects", "project": "p", "url_date": "2026-12-04",
                                      "name": name, "time": iso(mins_ago)}
        src = FakeSources(
            self.tmp,
            mc=[self.row("p/2026-12-04/stale/index.html", minutes_ago=120),    # re-uploaded 2h ago
                self.row("p/2026-12-04/ok/index.html", minutes_ago=120),       # event 100 min ago, after upload
                self.row("p/2026-12-04/near/index.html", minutes_ago=120),     # event 10 min before upload: slack
                self.row("p/2026-12-04/young/index.html", minutes_ago=5)],     # republish inside grace: pending
            events=[ev("stale", 600), ev("ok", 100), ev("near", 140), ev("young", 600)])
        leg = ap.leg_published(src, NOW, args(self.tmp))
        self.assertEqual({m["id"] for m in leg["misses"]}, {"minio-projects:p/2026-12-04/stale#republished"})
        self.assertTrue(leg["misses"][0]["republished"])
        self.assertEqual(leg["pending_in_grace"], 1)

    def test_event_without_time_is_trusted(self):
        src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/n/index.html")],
                          events=[{"host": "minio-projects", "project": "p", "url_date": "2026-12-04", "name": "n"}])
        self.assertEqual(ap.leg_published(src, NOW, args(self.tmp))["missing"], 0)

    def test_nonstandard_layout_is_counted_not_hidden(self):
        src = FakeSources(self.tmp, mc=[self.row("pjangler/pjan-200/6d56280/build.log", minutes_ago=60),
                                        self.row("pjangler/index-abc.html", minutes_ago=60),
                                        self.row("pjangler/pjan-1/old/x.log", minutes_ago=60 * 24 * 90)])
        leg = ap.leg_published(src, NOW, args(self.tmp))
        self.assertEqual(leg["detail"]["nonstandard_layout_objects_in_window"], {"pjangler/pjan-200": 1})

    def test_share_matched_by_token_hash(self):
        tok = "b" * 24
        src = FakeSources(self.tmp, share=[self.row(f"{tok}/n/index.html")],
                          events=[{"host": "minio-share", "name": "n", "share_sha": hashlib.sha256(tok.encode()).hexdigest()}])
        self.assertEqual(ap.leg_published(src, NOW, args(self.tmp))["missing"], 0)

    def test_cap_reports_truncated_not_silent(self):
        src = FakeSources(self.tmp, mc=[self.row(f"p/2026-12-04/n{i}/index.html") for i in range(7)])
        leg = ap.leg_published(src, NOW, args(self.tmp, max_list=3))
        self.assertEqual((leg["missing"], len(leg["misses"]), leg["truncated"]), (7, 3, 4))
        self.assertEqual(len(leg["all_miss_ids"]), 7)

    def test_source_failure_is_error_not_zero(self):
        class Boom(FakeSources):
            def r2_videos(self):
                raise ap.SourceError("no creds")
        leg = ap.leg_published(Boom(self.tmp), NOW, args(self.tmp))
        self.assertEqual(leg["status"], "error")


class SidecarVaultHook(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_sidecar_holds_outbox_and_archive_delta(self):
        hold = lambda t: json.dumps({"source_event": {"type": t, "id": "e"}, "title": "T", "reason": "r"})
        src = FakeSources(
            self.tmp,
            holds=[("h1", hold("bloodbank.agent.tool.completed"), iso(3000), None),
                   ("h2", hold("bloodbank.conversation.turn.completed"), iso(2), None),
                   ("h3", hold("bloodbank.agent.tool.completed"), iso(9000), "operator")],
            outbox=[("o1", iso(500), 20, None, "boom"), ("o2", iso(500), 1, None, None),
                    ("o3", iso(500), 0, iso(499), None)],
            created=0)
        leg = ap.leg_sidecar(src, NOW, args(self.tmp))
        ids = {m["id"] for m in leg["misses"]}
        self.assertIn("sidecar-hold:h1", ids)
        self.assertNotIn("sidecar-hold:h2", ids)  # younger than grace
        self.assertNotIn("sidecar-hold:h3", ids)  # resolved
        self.assertEqual(leg["detail"]["outbox_exhausted"], 1)
        self.assertEqual(leg["stages"]["sidecar_outbox_exhausted"]["count"], 1)
        self.assertEqual(leg["stages"]["sidecar_hold_tool_write"]["oldest_age_seconds"], 3000 * 60)
        self.assertTrue(any(i == "sidecar-archive-delta" for i in ids))  # 3 outbox rows, 0 archived

    def test_vault_classifies_unprojected(self):
        src = FakeSources(
            self.tmp,
            vault_events=[{"id": "a", "time": iso(900), "project": "p"}, {"id": "b", "time": iso(900), "project": "phono"},
                          {"id": "c", "time": iso(900)}, {"id": "d", "time": iso(900)}],
            projections=["a"],
            vault_holds=[("b", "unmapped", "no mapping", iso(800), None), ("c", "unmapped", "x", iso(800), "operator")])
        leg = ap.leg_vault(src, NOW, args(self.tmp))
        by_id = {m["id"]: m["class"] for m in leg["misses"]}
        self.assertEqual(by_id, {"vault:b": "unresolved_hold", "vault:c": "resolved_hold_unprojected", "vault:d": "no_trace"})
        self.assertEqual(leg["stages"]["vault_hold_unmapped"]["count"], 1)

    def test_hook_leg_counts_unpaired_per_cli(self):
        src = FakeSources(self.tmp, hook_rows=[
            {"id": "1", "time": iso(600), "cli": "claude", "tool": "Write", "call_id": "t1", "done": True},
            {"id": "2", "time": iso(600), "cli": "claude", "tool": "Edit", "call_id": "t2", "done": False},
            {"id": "3", "time": iso(600), "cli": "hermes", "tool": "patch", "call_id": "t3", "done": True}])
        leg = ap.leg_hook(src, NOW, args(self.tmp))
        self.assertEqual((leg["expected"], leg["missing"]), (3, 1))
        self.assertEqual(leg["detail"]["unpaired_by_cli"], {"claude": 1})


class OutputsAndAlerts(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def report(self, n_published=450):
        src = FakeSources(self.tmp, mc=[{"key": f"p/2026-12-04/n{i}/i.html", "mtime": iso(900), "size": 1}
                                       for i in range(n_published)])
        a = args(self.tmp, legs=["published"], max_list=5)
        return ap.build_report(src, NOW, a), a

    def test_metrics_render(self):
        rep, _ = self.report(3)
        text = ap.render_metrics(rep, NOW)
        self.assertIn('artifact_parity_missing{leg="published"} 3', text)
        self.assertIn('artifact_parity_expected{leg="published"} 3', text)
        self.assertIn('artifact_hold_oldest_age_seconds{stage="sidecar_hold_tool_write"} 0', text)

    def test_first_run_is_one_summary_and_second_run_is_silent(self):
        rep, a = self.report(450)
        sent = []
        ap.send_ntfy = lambda title, msg: sent.append((title, msg)) or True
        a.alert_min_interval_hours = 12
        first = ap.apply_alert(rep, a, NOW)
        self.assertTrue(first["sent"])
        self.assertEqual(len(sent), 1)
        self.assertLess(len(sent[0][1].splitlines()), 10)  # a summary, not 450 lines
        self.assertIn("450 missing", sent[0][1])
        second = ap.apply_alert(rep, a, NOW + dt.timedelta(hours=1))
        self.assertFalse(second["sent"])
        self.assertEqual(len(sent), 1)

    def test_new_miss_alerts_after_interval_and_fixed_ids_are_forgotten(self):
        sent = []
        ap.send_ntfy = lambda title, msg: sent.append(msg) or True
        rep, a = self.report(2)
        ap.apply_alert(rep, a, NOW)
        rep3, _ = self.report(3)
        self.assertFalse(ap.apply_alert(rep3, a, NOW + dt.timedelta(hours=1))["sent"])  # rate limited
        self.assertTrue(ap.apply_alert(rep3, a, NOW + dt.timedelta(hours=13))["sent"])
        rep0, _ = self.report(0)
        ap.apply_alert(rep0, a, NOW + dt.timedelta(hours=14))
        self.assertEqual(ap.load_state(a.state_dir / "state.json")["alerted"]["published"], [])
        self.assertTrue(ap.apply_alert(rep, a, NOW + dt.timedelta(hours=15))["sent"])  # leg was clean: immediate

    def test_ntfy_alert_silent_noop_counts_as_not_sent(self):
        import os, stat
        exe = self.tmp / "ntfy-noop"
        exe.write_text("#!/bin/sh\necho 'ntfy-alert: no NTFY_TOKEN (set x) - not sending: t' >&2\nexit 0\n")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        ok = self.tmp / "ntfy-ok"
        ok.write_text("#!/bin/sh\nexit 0\n")
        ok.chmod(ok.stat().st_mode | stat.S_IXUSR)
        old = os.environ.get("ARTIFACT_PARITY_NTFY_CMD")
        try:
            os.environ["ARTIFACT_PARITY_NTFY_CMD"] = str(exe)
            self.assertFalse(REAL_SEND_NTFY("t", "m"))
            os.environ["ARTIFACT_PARITY_NTFY_CMD"] = str(ok)
            self.assertTrue(REAL_SEND_NTFY("t", "m"))
        finally:
            if old is None:
                os.environ.pop("ARTIFACT_PARITY_NTFY_CMD", None)
            else:
                os.environ["ARTIFACT_PARITY_NTFY_CMD"] = old

    def test_failed_ntfy_does_not_mark_alerted(self):
        ap.send_ntfy = lambda title, msg: False
        rep, a = self.report(2)
        self.assertFalse(ap.apply_alert(rep, a, NOW)["sent"])
        self.assertEqual(ap.load_state(a.state_dir / "state.json")["alerted"]["published"], [])

    def test_exit_codes(self):
        src = FakeSources(self.tmp, mc=[{"key": "p/2026-12-04/n/i.html", "mtime": iso(900), "size": 1}])
        common = ["--legs", "published", "--no-metrics", "--no-state", "--sidecar-db", str(self.tmp / "sidecar.sqlite3")]
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ap.main(common, src), 1)
            self.assertEqual(ap.main(common + ["--soft-exit"], src), 0)
            self.assertEqual(ap.main(common + ["--window-days", "0"], src), 0)  # nothing in window -> clean


if __name__ == "__main__":
    unittest.main()
