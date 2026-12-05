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
from unittest import mock

SPEC = importlib.util.spec_from_file_location("artifact_parity", Path(__file__).with_name("artifact-parity.py"))
ap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ap)
REAL_SEND_NTFY = ap.send_ntfy  # other tests monkeypatch ap.send_ntfy

# The command-leg fixture db is built from the service's own schema, so a column rename there fails here.
_LEDGER_SPEC = importlib.util.spec_from_file_location(
    "artifact_service_ledger",
    Path(__file__).resolve().parents[2] / "services/artifact-service/artifact_service/ledger.py")
service_ledger = importlib.util.module_from_spec(_LEDGER_SPEC)
_LEDGER_SPEC.loader.exec_module(service_ledger)
# The client spool writer, when the skillex checkout is present (bus.py's own layout, not a hand copy).
BUS_PY = Path.home() / "code/skillex/all-skills/artifacts/scripts/bus.py"

NOW = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.timezone.utc)


def iso(minutes_ago: float) -> str:
    return (NOW - dt.timedelta(minutes=minutes_ago)).isoformat()


class FakeSources(ap.Sources):
    def __init__(self, tmp: Path, mc=None, share=None, videos=None, events=None, created=0, vault_events=None,
                 hook_rows=None, holds=(), outbox=(), vault_holds=(), projections=(), created_events=None,
                 artifacts=(), ledger=(), premigration=False):
        self.mc, self.share, self.videos = mc or [], share or [], videos or []
        self.events, self.created = events or [], created
        self.vault_events, self.hook_rows = vault_events or [], hook_rows or []
        self.created_events = created_events or []
        self.sidecar, self.vault = tmp / "sidecar.sqlite3", tmp / "vault.sqlite3"
        self.sidecar.unlink(missing_ok=True); self.vault.unlink(missing_ok=True)
        c = sqlite3.connect(self.sidecar)
        # outbox rows: (event_id, created_at, attempts, published_at, last_error, command_id, reply_state,
        # artifact_id, revision). `premigration` drops the story 5.2 columns (the old table, all legacy).
        outbox_cols = ("event_id text, created_at text, attempts int, published_at text, last_error text, "
                       "artifact_id text, revision int")
        if not premigration:
            outbox_cols += ", command_id text, reply_state text, replied_at text, fact_id text"
        c.executescript(f"""create table artifacts(artifact_id text, revision int, created_at text);
            create table holds(hold_id text primary key, record_json text, held_at text, resolution text);
            create table outbox({outbox_cols});""")
        c.executemany("insert into holds values (?,?,?,?)", holds)
        c.executemany("insert into artifacts values (?,?,?)", artifacts)
        for ev, created, attempts, published, err, cmd, state, aid, rev in outbox:
            if premigration:
                c.execute("insert into outbox values (?,?,?,?,?,?,?)", (ev, created, attempts, published, err, aid, rev))
            else:
                c.execute("insert into outbox (event_id, created_at, attempts, published_at, last_error, artifact_id, "
                          "revision, command_id, reply_state) values (?,?,?,?,?,?,?,?,?)",
                          (ev, created, attempts, published, err, aid, rev, cmd, state))
        c.commit(); c.close()
        self.service = tmp / "service.sqlite3"
        self.service.unlink(missing_ok=True)
        sv = sqlite3.connect(self.service)
        sv.execute("create table ledger(command_id text primary key)")
        sv.executemany("insert into ledger values (?)", [(i,) for i in ledger])
        sv.commit(); sv.close()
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
        if "artifact_id" in sql:  # the vault leg's published-fact query
            return self.vault_events
        if "count(*)" in sql:
            return [{"n": self.created}]
        if "project.artifact.created" in sql:  # the vault_created leg's query
            return self.created_events
        if "project.artifact.published" in sql:
            return self.events
        return self.vault_events


def args(tmp: Path, **kw):
    argv = ["--state-dir", str(tmp / "state"), "--metrics-file", str(tmp / "m.prom"),
            "--sidecar-db", str(tmp / "sidecar.sqlite3"), "--vault-db", str(tmp / "vault.sqlite3"),
            "--service-db", str(tmp / "service.sqlite3")]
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

    def test_a_private_fact_is_skipped_not_filed_under_projects(self):
        """Story 5.1: a minio-private fact has no url_date and no storage listing here; it must not
        become a key in seen_projects (where a same-named projects page of the same slug would match it)."""
        src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/shared-name/index.html", minutes_ago=60)],
                          events=[{"host": "minio-private", "project": "p", "url_date": None, "name": "shared-name"}])
        leg = ap.leg_published(src, NOW, args(self.tmp))
        self.assertEqual([m["id"] for m in leg["misses"]], ["minio-projects:p/2026-12-04/shared-name"])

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

    def sidecar_src(self, **kw):
        return FakeSources(self.tmp, **kw)

    def test_sidecar_holds_and_command_states(self):
        hold = lambda t: json.dumps({"source_event": {"type": t, "id": "e"}, "title": "T", "reason": "r"})
        src = self.sidecar_src(
            holds=[("h1", hold("bloodbank.agent.tool.completed"), iso(3000), None),
                   ("h2", hold("bloodbank.conversation.turn.completed"), iso(2), None),
                   ("h3", hold("bloodbank.agent.tool.completed"), iso(9000), "operator")],
            artifacts=[("a1", 1, iso(500)), ("a2", 1, iso(500)), ("a3", 1, iso(500)), ("a4", 1, iso(500)),
                       ("a5", 1, iso(500)), ("a6", 1, iso(500))],
            outbox=[("o1", iso(500), 20, None, "boom", "c-exhausted", None, "a1", 1),
                    ("o2", iso(500), 1, iso(499), None, "c-awaiting", None, "a2", 1),
                    ("o3", iso(500), 0, iso(499), None, "c-ok", "published", "a3", 1),
                    ("o4", iso(500), 0, iso(499), "bad", "c-rejected", "rejected", "a4", 1),
                    ("o5", iso(500), 0, None, None, "c-deduped", "deduped", "a5", 1),
                    ("o6", iso(1), 0, None, None, "c-young", None, "a7", 1)],
            ledger=["c-ok"])
        leg = ap.leg_sidecar(src, NOW, args(self.tmp))
        ids = {m["id"] for m in leg["misses"]}
        self.assertEqual(ids, {
            "sidecar-hold:h1", "sidecar-command:c-exhausted", "sidecar-command:c-awaiting",
            "sidecar-rejected:c-rejected",
            "sidecar-capture:a6@1"})  # h2 young, h3 resolved, c-deduped is no miss, c-young in grace
        stages = {m["id"]: m["stage"] for m in leg["misses"]}
        self.assertEqual(stages["sidecar-command:c-exhausted"], "sidecar_outbox_exhausted")
        self.assertEqual(stages["sidecar-command:c-awaiting"], "sidecar_outbox_pending")
        self.assertEqual(stages["sidecar-rejected:c-rejected"], "sidecar_command_rejected")
        self.assertEqual(leg["detail"]["commands_exhausted"], 1)
        self.assertEqual(leg["detail"]["commands_deduped"], 1)
        self.assertEqual(leg["detail"]["captures_without_command"], 1)
        self.assertEqual(leg["stages"]["sidecar_hold_tool_write"]["oldest_age_seconds"], 3000 * 60)
        self.assertEqual(leg["stages"]["sidecar_outbox_exhausted"]["count"], 1)
        self.assertFalse(any(i.startswith("sidecar-archive-delta") for i in ids))
        self.assertGreaterEqual(leg["pending_in_grace"], 2)  # the young hold and the young command

    def test_sidecar_answered_command_missing_from_the_service_ledger(self):
        src = self.sidecar_src(
            artifacts=[("a1", 1, iso(500)), ("a2", 1, iso(500))],
            outbox=[("o1", iso(500), 0, iso(499), None, "c-known", "published", "a1", 1),
                    ("o2", iso(500), 0, iso(499), None, "c-ghost", "superseded", "a2", 1)],
            ledger=["C-KNOWN"])  # case-insensitive
        leg = ap.leg_sidecar(src, NOW, args(self.tmp))
        self.assertEqual({m["id"] for m in leg["misses"]}, {"sidecar-ledger:c-ghost"})
        self.assertEqual(leg["detail"]["answered_missing_from_ledger"], 1)

    def test_sidecar_premigration_db_is_all_legacy(self):
        src = self.sidecar_src(
            artifacts=[("a1", 1, iso(500))],
            outbox=[("o1", iso(500), 20, None, "boom", None, None, "a1", 1)],
            premigration=True)
        leg = ap.leg_sidecar(src, NOW, args(self.tmp))
        self.assertEqual(leg["misses"], [])
        self.assertFalse(leg["detail"]["migrated"])

    def test_sidecar_legacy_rows_are_not_misses(self):
        src = self.sidecar_src(
            artifacts=[("a1", 1, iso(500))],
            outbox=[("o1", iso(500), 20, None, "boom", None, "legacy", "a1", 1)])
        leg = ap.leg_sidecar(src, NOW, args(self.tmp))
        self.assertEqual(leg["misses"], [])
        self.assertEqual(leg["detail"]["legacy_rows"], 1)

    def test_sidecar_unreadable_service_db_is_error_not_zero(self):
        src = self.sidecar_src(
            outbox=[("o1", iso(500), 0, iso(499), None, "c1", "published", "a1", 1)], artifacts=[("a1", 1, iso(500))])
        leg = ap.leg_sidecar(src, NOW, args(self.tmp, service_db=self.tmp / "gone.sqlite3"))
        self.assertEqual(leg["status"], "error")

    def fact(self, fid, minutes_ago=900, artifact="art-" , project="p", host="minio-projects"):
        return {"id": fid, "time": iso(minutes_ago), "project": project, "basis": "artifact_service",
                "host": host, "artifact_id": artifact + fid}

    def ack(self, doc):
        path = self.tmp / "ack.json"
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc))
        return path

    def test_vault_classifies_unprojected_published_facts(self):
        src = FakeSources(
            self.tmp,
            vault_events=[self.fact("a"), self.fact("b", project="phono"), self.fact("c"), self.fact("d")],
            projections=["a"],
            vault_holds=[("b", "unmapped", "no mapping", iso(800), None), ("c", "unmapped", "x", iso(800), "operator")])
        leg = ap.leg_vault(src, NOW, args(self.tmp))
        by_id = {m["id"]: m["class"] for m in leg["misses"]}
        self.assertEqual(by_id, {"vault:b": "unresolved_hold", "vault:c": "resolved_hold_unprojected", "vault:d": "no_trace"})
        self.assertEqual(leg["stages"]["vault_hold_unmapped"]["count"], 1)
        self.assertEqual(leg["expected"], 4)
        self.assertEqual(leg["detail"]["missing_by_class"],
                         {"unresolved_hold": 1, "resolved_hold_unprojected": 1, "no_trace": 1})
        self.assertEqual(leg["detail"]["missing_by_host"], {"minio-projects": 3})
        self.assertEqual(leg["detail"]["published_facts_before_grace"], 4)

    def test_vault_asks_candystore_for_published_facts_and_never_created_ones(self):
        queries = []

        class Spy(FakeSources):
            def psql_rows(self, sql):
                queries.append(sql)
                return super().psql_rows(sql)

        ap.leg_vault(Spy(self.tmp), NOW, args(self.tmp))
        [sql] = queries
        self.assertIn("'bloodbank.project.artifact.published'", sql)
        self.assertNotIn("artifact.created", sql)
        self.assertTrue(sql.lstrip().lower().startswith("select"))

    def test_vault_created_keeps_the_created_input_measured(self):
        # The created input is live until story 5.2; the vault leg stopped measuring it on 2026-12-05.
        created = [self.fact("c-ok"), self.fact("c-hold", project="phono"), self.fact("c-gone"), self.fact("c-ack")]  # the grace cut is the SQL's (see the query test)
        src = FakeSources(self.tmp, created_events=created, projections=["c-ok"],
                          vault_holds=[("c-hold", "unmapped", "no mapping", iso(800), None)])
        path = self.ack({"vault_created_facts": {"c-ack": "a created fact that was never recorded in the sidecar"}})
        leg = ap.leg_vault_created(src, NOW, args(self.tmp, acknowledged=path))
        self.assertEqual({m["id"]: m["class"] for m in leg["misses"]},
                         {"vault_created:c-hold": "unresolved_hold", "vault_created:c-gone": "no_trace"})
        self.assertEqual(leg["stages"]["vault_created_hold_unmapped"]["count"], 1)
        self.assertEqual(leg["detail"]["acknowledged"], 1)
        self.assertEqual(leg["detail"]["missing_by_class"], {"unresolved_hold": 1, "no_trace": 1})

    def test_vault_created_asks_candystore_for_created_facts_older_than_grace(self):
        queries = []

        class Spy(FakeSources):
            def psql_rows(self, sql):
                queries.append(sql)
                return super().psql_rows(sql)

        ap.leg_vault_created(Spy(self.tmp), NOW, args(self.tmp))
        [sql] = queries
        self.assertIn("'bloodbank.project.artifact.created'", sql)
        self.assertNotIn("artifact.published", sql)
        self.assertIn("time <", sql)

    def test_vault_created_is_in_the_default_legs_and_errors_loudly(self):
        self.assertIn("vault_created", ap.ALL_LEGS)
        self.assertIn("vault_created", ap.LEG_FUNCS)

        class NoCandystore(FakeSources):
            def psql_rows(self, sql):
                raise ap.SourceError("candystore down")

        self.assertEqual(ap.leg_vault_created(NoCandystore(self.tmp), NOW, args(self.tmp))["status"], "error")

    def test_a_newer_projected_fact_of_the_same_artifact_covers_the_older_ones(self):
        same = "loc-1"
        src = FakeSources(
            self.tmp,
            vault_events=[{**self.fact("old1", 900), "artifact_id": same}, {**self.fact("old2", 800), "artifact_id": same},
                          {**self.fact("new", 700), "artifact_id": same},
                          {**self.fact("lone-old", 900), "artifact_id": "loc-2"},
                          {**self.fact("lone-new", 700), "artifact_id": "loc-2"}],
            projections=["new"])
        leg = ap.leg_vault(src, NOW, args(self.tmp))
        # loc-1 is covered by "new"; loc-2 has no projected fact at all
        self.assertEqual({m["id"] for m in leg["misses"]}, {"vault:lone-old", "vault:lone-new"})
        self.assertEqual(leg["detail"]["superseded"], 2)
        self.assertEqual(leg["expected"], 5)

    def test_an_older_projected_fact_does_not_cover_a_newer_one(self):
        src = FakeSources(self.tmp, vault_events=[{**self.fact("old", 900), "artifact_id": "x"},
                                                  {**self.fact("new", 700), "artifact_id": "x"}],
                          projections=["old"])
        leg = ap.leg_vault(src, NOW, args(self.tmp))
        self.assertEqual([m["id"] for m in leg["misses"]], ["vault:new"])
        self.assertEqual(leg["detail"]["superseded"], 0)

    def test_an_equal_time_twin_of_a_projected_fact_is_covered(self):
        twin = {**self.fact("twin", 900), "artifact_id": "x", "time": iso(900)}
        src = FakeSources(self.tmp, vault_events=[twin, {**self.fact("won", 900), "artifact_id": "x"}],
                          projections=["won"])
        leg = ap.leg_vault(src, NOW, args(self.tmp))
        self.assertEqual((leg["missing"], leg["detail"]["superseded"]), (0, 1))

    def test_a_projected_fact_inside_grace_still_covers_an_older_one(self):
        src = FakeSources(self.tmp, vault_events=[{**self.fact("old", 900), "artifact_id": "x"},
                                                  {**self.fact("fresh", 3), "artifact_id": "x"}],
                          projections=["fresh"])
        leg = ap.leg_vault(src, NOW, args(self.tmp))
        self.assertEqual(leg["missing"], 0)
        self.assertEqual((leg["expected"], leg["pending_in_grace"], leg["detail"]["superseded"]), (1, 1, 1))

    def test_an_acknowledged_fact_is_reported_not_a_miss(self):
        src = FakeSources(self.tmp, vault_events=[self.fact("a"), self.fact("b")])
        path = self.ack({"command_ledger": {}, "vault_facts": {"a": "legacy share id fails the contract, never projectable"}})
        leg = ap.leg_vault(src, NOW, args(self.tmp, acknowledged=path))
        self.assertEqual([m["id"] for m in leg["misses"]], ["vault:b"])
        self.assertEqual(leg["detail"]["acknowledged"], 1)
        self.assertEqual(leg["detail"]["acknowledged_facts"], {"a": "legacy share id fails the contract, never projectable"})

    def test_ids_are_compared_lowercase(self):
        upper = "AAAAAAAA-0000-4000-8000-000000000001"
        src = FakeSources(self.tmp, vault_events=[self.fact(upper), self.fact("BB-ACK")],
                          projections=[upper.lower()],
                          vault_holds=[])
        path = self.ack({"command_ledger": {}, "vault_facts": {"bb-ack": "acknowledged in lowercase by the operator"}})
        leg = ap.leg_vault(src, NOW, args(self.tmp, acknowledged=path))
        self.assertEqual(leg["missing"], 0)
        src2 = FakeSources(self.tmp, vault_events=[self.fact("hold-ME")], vault_holds=[("hold-me", "unmapped", "r", iso(800), None)])
        leg = ap.leg_vault(src2, NOW, args(self.tmp))
        self.assertEqual(leg["misses"][0]["class"], "unresolved_hold")

    def test_vault_acknowledgments_are_optional_and_validated(self):
        src = FakeSources(self.tmp, vault_events=[self.fact("a")])
        leg = ap.leg_vault(src, NOW, args(self.tmp, acknowledged=self.ack({"command_ledger": {}})))
        self.assertEqual((leg["status"], leg["missing"]), ("ok", 1))  # no vault_facts section: nothing acknowledged
        leg = ap.leg_vault(src, NOW, args(self.tmp, acknowledged=self.tmp / "nope.json"))
        self.assertEqual(leg["missing"], 1)
        for bad in ("{not json", json.dumps({"vault_facts": {"a": ""}}), json.dumps({"vault_facts": []}),
                    json.dumps({"vault_facts": {"a": 3}})):
            leg = ap.leg_vault(src, NOW, args(self.tmp, acknowledged=self.ack(bad)))
            self.assertEqual(leg["status"], "error", bad)
            self.assertIn("acknowledgment file", leg["error"])

    def test_the_tracked_vault_acknowledgments_are_valid_with_a_reason_each(self):
        for fact_id, reason in ap.load_acknowledged(ap.ACKNOWLEDGED, "vault_facts").items():
            self.assertRegex(fact_id, ap.UUID_RE)
            self.assertGreater(len(reason), 20)

    def test_unreadable_sources_make_the_vault_leg_an_error_not_zero(self):
        class NoCandystore(FakeSources):
            def psql_rows(self, sql):
                raise ap.SourceError("candystore down")

        leg = ap.leg_vault(NoCandystore(self.tmp), NOW, args(self.tmp))
        self.assertEqual(leg["status"], "error")
        leg = ap.leg_vault(FakeSources(self.tmp), NOW, args(self.tmp, vault_db=self.tmp / "gone.sqlite3"))
        self.assertEqual(leg["status"], "error")

    def test_the_vault_database_is_opened_read_only(self):
        src = FakeSources(self.tmp)
        conn = src.sqlite_ro(self.tmp / "vault.sqlite3")
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("insert into projections values ('x')")
        conn.close()

    def test_hook_leg_counts_unpaired_per_cli(self):
        src = FakeSources(self.tmp, hook_rows=[
            {"id": "1", "time": iso(600), "cli": "claude", "tool": "Write", "call_id": "t1", "done": True},
            {"id": "2", "time": iso(600), "cli": "claude", "tool": "Edit", "call_id": "t2", "done": False},
            {"id": "3", "time": iso(600), "cli": "hermes", "tool": "patch", "call_id": "t3", "done": True}])
        leg = ap.leg_hook(src, NOW, args(self.tmp))
        self.assertEqual((leg["expected"], leg["missing"]), (3, 1))
        self.assertEqual(leg["detail"]["unpaired_by_cli"], {"claude": 1})


class CommandSources(ap.Sources):
    """Fixture ledger sqlite + a fact-id list + a real tmp spool; Candystore is a set of ids."""

    def __init__(self, tmp: Path, ledger=(), outbox=(), facts=(), fact_error=False):
        self.db, self.facts, self.fact_error = tmp / "service.sqlite3", set(facts), fact_error
        self.queries = []
        self.db.unlink(missing_ok=True)
        c = sqlite3.connect(self.db)
        c.executescript(service_ledger._SCHEMA)
        c.executemany("insert into ledger values (?,?,?,?,?,?,?)", ledger)
        c.executemany("insert into outbox values (?,?,?,?,?)", outbox)
        c.commit(); c.close()

    def psql_rows(self, sql):
        self.queries.append(sql)
        if self.fact_error:
            raise ap.SourceError("candystore down")
        return [{"id": i} for i in self.facts if f"'{i}'" in sql]


def uid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def zts(minutes_ago: float) -> str:
    return (NOW - dt.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class CommandLeg(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.spool = self.tmp / "spool"

    def a(self, **kw):
        return args(self.tmp, service_db=self.tmp / "service.sqlite3", command_spool=self.spool, **kw)

    def row(self, n, state="published", final=1, minutes_ago=600, key=None, reply="{}"):
        return (uid(n), key or uid(1000 + n), uid(2000 + n), state, final, reply, zts(minutes_ago))

    def leg(self, **kw):
        src = CommandSources(self.tmp, **kw)
        return ap.leg_command(src, NOW, self.a()), src

    def put_spool(self, name, body, rejected=False):
        d = self.spool / ".rejected" if rejected else self.spool
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(body if isinstance(body, str) else json.dumps(body))

    def test_clean(self):
        ledger = [self.row(1), self.row(2, "duplicate"), self.row(3, "rejected"), self.row(4, "superseded")]
        outbox = [(uid(5001), uid(1), "{}", zts(600), zts(599))]
        leg, _ = self.leg(ledger=ledger, outbox=outbox, facts=[uid(5001)])
        self.assertEqual((leg["status"], leg["missing"], leg["expected"], leg["pending_in_grace"]), ("ok", 0, 4, 0))
        self.assertEqual(leg["detail"]["ledger_states"], {"published": 1, "duplicate": 1, "rejected": 1, "superseded": 1})

    def test_failed_row_is_a_miss_with_error_code_and_young_one_is_pending(self):
        reply = json.dumps({"data": {"error": {"code": "storage_unavailable", "message": "x"}}})
        leg, _ = self.leg(ledger=[self.row(1, "failed", 0, 20, reply=reply), self.row(2, "failed", 0, 5)])
        self.assertEqual([m["id"] for m in leg["misses"]], [f"command-ledger:{uid(1)}"])
        self.assertEqual(leg["misses"][0]["error_code"], "storage_unavailable")
        self.assertEqual((leg["pending_in_grace"], leg["detail"]["non_final"]), (1, 2))

    def ack(self, doc):
        path = self.tmp / "ack.json"
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc))
        return path

    def test_an_acknowledged_non_final_row_is_not_a_miss_but_is_reported(self):
        ledger = [self.row(1, "failed", 0, 600), self.row(2, "failed", 0, 600)]
        src = CommandSources(self.tmp, ledger=ledger)
        path = self.ack({"command_ledger": {uid(1): "ghost blob, never kept"}})
        leg = ap.leg_command(src, NOW, self.a(acknowledged=path))
        self.assertEqual([m["id"] for m in leg["misses"]], [f"command-ledger:{uid(2)}"])  # only the other row
        self.assertEqual(leg["detail"]["acknowledged_non_final"], {uid(1): "ghost blob, never kept"})
        self.assertEqual(leg["detail"]["non_final"], 2)

    def test_an_acknowledgment_hides_nothing_else_about_its_command(self):
        """It excuses the non-final row only: a final row, an outbox row or a fact miss still count."""
        ledger = [self.row(1, "published")]
        outbox = [(uid(5001), uid(1), "{}", zts(30), None)]
        src = CommandSources(self.tmp, ledger=ledger, outbox=outbox)
        leg = ap.leg_command(src, NOW, self.a(acknowledged=self.ack({"command_ledger": {uid(1): "x"}})))
        self.assertTrue(any(m["id"] == f"command-outbox:{uid(5001)}" for m in leg["misses"]))

    def test_a_missing_acknowledgment_file_is_empty_and_a_malformed_one_is_an_error(self):
        src = CommandSources(self.tmp, ledger=[self.row(1, "failed", 0, 600)])
        leg = ap.leg_command(src, NOW, self.a(acknowledged=self.tmp / "nope.json"))
        self.assertEqual(leg["missing"], 1)
        for bad in ("{not json", json.dumps({"command_ledger": {uid(1): ""}}), json.dumps({"command_ledger": []}),
                    json.dumps([])):
            leg = ap.leg_command(src, NOW, self.a(acknowledged=self.ack(bad)))
            self.assertEqual(leg["status"], "error", bad)
            self.assertIn("acknowledgment file", leg["error"])

    def test_the_tracked_acknowledgment_file_is_valid_and_every_entry_has_a_reason(self):
        rows = ap.load_acknowledged(ap.ACKNOWLEDGED)
        self.assertTrue(rows)
        for command_id, reason in rows.items():
            self.assertRegex(command_id, ap.UUID_RE)
            self.assertGreater(len(reason), 20)

    def test_published_without_a_fact_is_a_miss(self):
        leg, _ = self.leg(ledger=[self.row(1), self.row(2, minutes_ago=5)],
                          outbox=[(uid(5001), uid(1), "{}", zts(600), zts(599)), (uid(5002), uid(2), "{}", zts(5), zts(4))])
        self.assertEqual([m["id"] for m in leg["misses"]], [f"command-fact:{uid(1)}"])
        self.assertEqual(leg["pending_in_grace"], 1)  # the young one

    def test_fact_id_falls_back_to_the_idempotency_key(self):
        leg, src = self.leg(ledger=[self.row(1, key=uid(777))], facts=[uid(777)])  # no outbox row (OR IGNORE)
        self.assertEqual(leg["missing"], 0)
        leg, _ = self.leg(ledger=[self.row(1, key=uid(777))], facts=[])
        self.assertEqual([m["id"] for m in leg["misses"]], [f"command-fact:{uid(1)}"])

    def test_the_fact_is_the_one_the_reply_names_when_the_command_has_no_outbox_row(self):
        """A command whose outbox insert was ignored (a second key on an existing fact id) is answered
        from its reply's event_ids; its idempotency key is not a fact id for a video."""
        reply = json.dumps({"data": {"event_ids": [uid(6001)]}})
        ledger = [self.row(1, key=uid(777), reply=reply)]
        leg, src = self.leg(ledger=ledger, facts=[uid(6001)])
        self.assertEqual(leg["missing"], 0)
        leg, _ = self.leg(ledger=ledger, facts=[uid(777)])  # the key is not consulted when the reply names ids
        self.assertEqual([m["id"] for m in leg["misses"]], [f"command-fact:{uid(1)}"])
        self.assertEqual(leg["misses"][0]["fact_id"], uid(6001))

    def test_a_reply_with_event_ids_beats_the_outbox_row_of_the_same_command(self):
        reply = json.dumps({"data": {"event_ids": [uid(6001)]}})
        leg, _ = self.leg(ledger=[self.row(1, reply=reply)],
                          outbox=[(uid(5001), uid(1), "{}", zts(600), zts(599))], facts=[uid(6001)])
        self.assertEqual(leg["missing"], 0)

    def test_published_row_outside_the_window_is_not_checked(self):
        leg, _ = self.leg(ledger=[self.row(1, minutes_ago=60 * 24 * 40)])
        self.assertEqual((leg["missing"], leg["expected"]), (0, 0))

    def test_stuck_outbox_row(self):
        leg, _ = self.leg(ledger=[self.row(1)], outbox=[(uid(5001), uid(1), "{}", zts(30), None)], facts=[uid(5001)])
        self.assertEqual([m["id"] for m in leg["misses"]], [f"command-outbox:{uid(5001)}"])

    def test_rejected_record_and_stale_pending_entry(self):
        now = int(NOW.timestamp())
        self.put_spool(f"{uid(8)}.json", {"version": 1, "command_id": uid(8), "rejected_at": now - 3600,
                                          "error": {"code": "key_material", "message": "secret words", "retryable": False}},
                       rejected=True)
        self.put_spool(f"{uid(9)}.json", {"version": 1, "command": {"id": uid(9), "data": {"share_token": "tok"}},
                                          "entry_url": "https://x/secret", "spooled_at": now - 3600, "sends": 3,
                                          "last_state": "pending"})
        self.put_spool(f"{uid(10)}.json", {"command": {"id": uid(10)}, "spooled_at": now - 60, "sends": 0})
        leg, _ = self.leg(ledger=[self.row(1)], outbox=[(uid(5001), uid(1), "{}", zts(600), zts(599))], facts=[uid(5001)])
        by_id = {m["id"]: m for m in leg["misses"]}
        self.assertEqual(set(by_id), {f"command-rejected:{uid(8)}", f"command-pending:{uid(9)}"})
        self.assertEqual(by_id[f"command-rejected:{uid(8)}"]["error_code"], "key_material")
        self.assertEqual(by_id[f"command-pending:{uid(9)}"]["sends"], 3)
        self.assertEqual(leg["pending_in_grace"], 1)  # the 1-minute-old spool entry
        dumped = json.dumps(leg)
        for leaked in ("secret words", "https://x/secret", "tok\""):
            self.assertNotIn(leaked, dumped)

    def test_corrupt_spool_file_is_counted_not_a_crash(self):
        self.put_spool("x.json", "{not json")
        self.put_spool("y.json", json.dumps({"command": "oops"}))
        leg, _ = self.leg(ledger=[self.row(1)], outbox=[(uid(5001), uid(1), "{}", zts(600), zts(599))], facts=[uid(5001)])
        self.assertEqual((leg["status"], leg["missing"], leg["detail"]["unreadable_spool_files"]), ("ok", 0, 2))

    def test_uppercase_fact_id_is_looked_up_lowercase(self):
        ledger = [self.row(1, key=uid(1001).upper())]
        leg, src = self.leg(ledger=ledger, facts=[uid(1001)])
        self.assertEqual((leg["missing"], leg["detail"]["non_uuid_fact_ids"]), (0, 0))
        self.assertIn(f"'{uid(1001)}'", src.queries[0])

    def test_odd_sends_and_deep_json_stay_out_of_the_report(self):
        self.put_spool(f"{uid(8)}.json", {"command": {"id": uid(8)}, "spooled_at": 0, "sends": {"blob": "x" * 500}})
        self.put_spool("deep.json", "[" * 100000 + "]" * 100000)
        leg, _ = self.leg()
        by_id = {m["id"]: m for m in leg["misses"]}
        self.assertIsNone(by_id[f"command-pending:{uid(8)}"]["sends"])
        self.assertEqual(leg["detail"]["unreadable_spool_files"], 1)

    @unittest.skipUnless(BUS_PY.exists(), "skillex checkout not present")
    def test_spool_written_by_bus_py_is_read(self):
        import os
        from unittest import mock
        spec = importlib.util.spec_from_file_location("artifacts_bus", BUS_PY)
        bus = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bus)
        with mock.patch.dict(os.environ, {"ARTIFACTS_COMMAND_SPOOL": str(self.spool)}):
            bus.command_spool_put({"id": uid(7), "command_id": uid(7), "idempotency_key": uid(1007)}, "https://x/e/")
            gone = bus.command_spool_put({"id": uid(6), "command_id": uid(6), "idempotency_key": uid(1006),
                                          "data": {"artifact": {}}}, "https://x/f/")
            entry = json.loads(gone.read_text())
            bus._reject_entry(gone, entry, {"state": "rejected", "error": {"code": "bad_request", "message": "m"}})
        spool = ap.Sources().command_spool(self.spool)
        self.assertEqual(spool["unreadable"], 0)
        self.assertEqual([(e["command_id"], e["sends"], e["last_state"]) for e in spool["pending"]],
                         [(uid(7), 0, "spooled")])
        self.assertEqual([(r["command_id"], r["code"]) for r in spool["rejected"]], [(uid(6), "bad_request")])

    def test_no_service_db_is_an_error_and_other_legs_still_run(self):
        src = FakeSources(self.tmp)
        a = args(self.tmp, legs=["command", "hook"], service_db=self.tmp / "nope.sqlite3", command_spool=self.spool)
        rep = ap.build_report(src, NOW, a)
        self.assertEqual((rep["legs"]["command"]["status"], rep["legs"]["hook"]["status"]), ("error", "ok"))
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            code = ap.main(["--legs", "command,hook", "--no-metrics", "--no-state", "--service-db",
                            str(self.tmp / "nope.sqlite3"), "--command-spool", str(self.spool)], src)
        self.assertEqual(code, 2)

    def test_unreadable_candystore_is_an_error_even_with_nothing_to_look_up(self):
        src = CommandSources(self.tmp, ledger=[self.row(1, "rejected")], fact_error=True)
        self.assertEqual(ap.leg_command(src, NOW, self.a())["status"], "error")

    def test_only_uuid_ids_reach_sql(self):
        bad = "x'; drop table events; --"
        leg, src = self.leg(ledger=[self.row(1, key=bad)])
        joined = " ".join(src.queries)
        self.assertNotIn("drop table", joined)
        self.assertEqual(leg["detail"]["non_uuid_fact_ids"], 1)
        self.assertEqual(len(leg["misses"]), 1)  # still a miss: no fact can exist for it

    def test_more_than_one_fact_chunk_is_queried_in_chunks(self):
        n = 450
        ledger = [self.row(i) for i in range(1, n + 1)]
        outbox = [(uid(5000 + i), uid(i), "{}", zts(600), zts(599)) for i in range(1, n + 1)]
        leg, src = self.leg(ledger=ledger, outbox=outbox, facts=[uid(5000 + i) for i in range(1, n + 1)])
        self.assertEqual((leg["status"], leg["missing"], leg["expected"]), ("ok", 0, n))
        self.assertGreaterEqual(len(src.queries), 3)  # ceil(450 / FACT_CHUNK)
        self.assertTrue(all(len(q.split("','")) <= ap.FACT_CHUNK for q in src.queries))

    def test_fact_query_filters_on_the_published_type(self):
        _, src = self.leg(ledger=[self.row(1)])
        self.assertTrue(src.queries)
        for sql in src.queries:
            self.assertIn(f"type = '{ap.PUBLISHED_TYPE}'", sql)

    def test_final_row_with_unparseable_updated_at_stays_in_scope(self):
        row = (uid(1), uid(1001), uid(2001), "published", 1, "{}", "not-a-time")
        leg, _ = self.leg(ledger=[row])
        self.assertEqual(leg["expected"], 1)
        self.assertEqual([m["id"] for m in leg["misses"]], [f"command-fact:{uid(1)}"])  # fact checked, none exists

    def test_spool_values_are_coerced_and_capped(self):
        now = int(NOW.timestamp())
        self.put_spool("a.json", {"command": {"id": "x" * 200}, "spooled_at": now - 3600, "sends": 1,
                                  "last_state": "y" * 200})
        self.put_spool("b.json", {"command_id": "z" * 200, "rejected_at": now - 3600, "error": {"code": 12345678 * 10 ** 9}},
                       rejected=True)
        spool = ap.Sources().command_spool(self.spool)
        self.assertEqual(len(spool["pending"][0]["command_id"]), 64)
        self.assertEqual(len(spool["pending"][0]["last_state"]), 60)
        self.assertEqual(len(spool["rejected"][0]["command_id"]), 64)
        self.assertEqual(spool["rejected"][0]["code"], str(12345678 * 10 ** 9)[:60])

    def test_unreadable_spool_file_is_counted(self):
        import os
        if os.geteuid() == 0:
            self.skipTest("root reads chmod 000 files")
        self.put_spool("locked.json", {"command": {"id": uid(9)}, "spooled_at": 1, "sends": 0})
        locked = self.spool / "locked.json"
        locked.chmod(0)
        try:
            spool = ap.Sources().command_spool(self.spool)
        finally:
            locked.chmod(0o600)
        self.assertEqual((spool["unreadable"], spool["pending"]), (1, []))

    def test_unlistable_spool_directory_counts_one_unreadable(self):
        import os
        if os.geteuid() == 0:
            self.skipTest("root lists chmod 000 directories")
        self.spool.mkdir()
        self.spool.chmod(0)
        try:
            spool = ap.Sources().command_spool(self.spool)
        finally:
            self.spool.chmod(0o700)
        self.assertEqual(spool["unreadable"], 1)

    def test_default_command_spool_resolution(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"ARTIFACTS_COMMAND_SPOOL": "/x/spool", "XDG_STATE_HOME": "/x/state"}):
            self.assertEqual(ap.default_command_spool(), Path("/x/spool"))
        env = {k: v for k, v in os.environ.items() if k not in ("ARTIFACTS_COMMAND_SPOOL", "XDG_STATE_HOME")}
        with mock.patch.dict(os.environ, {**env, "XDG_STATE_HOME": "/x/state"}, clear=True):
            self.assertEqual(ap.default_command_spool(), Path("/x/state/artifacts/command-spool"))
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(ap.default_command_spool(), ap.HOME / ".local/state/artifacts/command-spool")

    def test_default_legs_include_command_and_metrics_render_it(self):
        self.assertIn("command", ap.ALL_LEGS)
        self.assertIn("command", ap.parse_args([]).legs)
        src = CommandSources(self.tmp, ledger=[self.row(1, "failed", 0, 60)])
        a = args(self.tmp, legs=["command"], service_db=self.tmp / "service.sqlite3", command_spool=self.spool)
        text = ap.render_metrics(ap.build_report(src, NOW, a), NOW)
        self.assertIn('artifact_parity_missing{leg="command"} 1', text)
        self.assertIn('artifact_parity_expected{leg="command"} 1', text)
        self.assertIn('artifact_parity_leg_up{leg="command"} 1', text)


class CommandLegAlert(unittest.TestCase):
    """A new command-leg miss pages once, names the leg, and survives a failing ntfy (story 2.5)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.spool = self.tmp / "spool"

    def report(self, ledger):
        src = CommandSources(self.tmp, ledger=ledger)
        a = args(self.tmp, legs=["command"], service_db=self.tmp / "service.sqlite3", command_spool=self.spool,
                 max_list=5, alert_min_interval_hours=12)
        return ap.build_report(src, NOW, a), a

    def failed(self, n, minutes_ago=60):
        return (uid(n), uid(1000 + n), uid(2000 + n), "failed", 0, "{}", zts(minutes_ago))

    def test_a_new_command_miss_sends_one_summary_naming_the_leg(self):
        rep, a = self.report([self.failed(1)])
        sent = []
        with mock.patch.object(ap, "send_ntfy", lambda title, msg: sent.append((title, msg)) or True):
            first = ap.apply_alert(rep, a, NOW)
            second = ap.apply_alert(rep, a, NOW + dt.timedelta(hours=1))
        self.assertTrue(first["sent"])
        self.assertEqual(first["new"], {"command": 1})
        self.assertFalse(second["sent"])
        self.assertEqual(len(sent), 1)
        self.assertIn("command: 1 missing (1 new)", sent[0][1])
        self.assertIn(f"command-ledger:{uid(1)}", sent[0][1])
        self.assertEqual(ap.load_state(a.state_dir / "state.json")["alerted"]["command"], [f"command-ledger:{uid(1)}"])

    def test_a_second_command_miss_alerts_after_the_interval(self):
        rep1, a = self.report([self.failed(1)])
        sent = []
        with mock.patch.object(ap, "send_ntfy", lambda title, msg: sent.append(msg) or True):
            ap.apply_alert(rep1, a, NOW)
            rep2, _ = self.report([self.failed(1), self.failed(2)])
            self.assertFalse(ap.apply_alert(rep2, a, NOW + dt.timedelta(hours=1))["sent"])
            self.assertTrue(ap.apply_alert(rep2, a, NOW + dt.timedelta(hours=13))["sent"])
        self.assertIn("command: 2 missing (1 new)", sent[-1])

    def test_failed_ntfy_leaves_the_command_miss_unalerted(self):
        rep, a = self.report([self.failed(1)])
        with mock.patch.object(ap, "send_ntfy", lambda title, msg: False):
            self.assertFalse(ap.apply_alert(rep, a, NOW)["sent"])
        self.assertEqual(ap.load_state(a.state_dir / "state.json")["alerted"].get("command", []), [])
        sent = []
        with mock.patch.object(ap, "send_ntfy", lambda title, msg: sent.append(msg) or True):
            self.assertTrue(ap.apply_alert(rep, a, NOW + dt.timedelta(minutes=5))["sent"])  # retried next run
        self.assertEqual(len(sent), 1)

    def test_a_clean_command_leg_sends_nothing(self):
        rep, a = self.report([])
        with mock.patch.object(ap, "send_ntfy", lambda title, msg: self.fail("must not page")):
            self.assertFalse(ap.apply_alert(rep, a, NOW)["sent"])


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
