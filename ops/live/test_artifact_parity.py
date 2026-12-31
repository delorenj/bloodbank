"""Tests for ops/live/artifact-parity.py. Stdlib unittest; no network, no mc. One test (HookSqlOnPostgres) runs the
hook leg's real SQL through the Candystore postgres engine against literal fixture rows only (a CTE named `events`
shadows the table, and the window is in 2001, so a failed shadow returns nothing rather than live rows); it skips
when that container is not reachable.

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
                 artifacts=(), ledger=(), premigration=False, private=None, locations=(), ledger_rows=(),
                 records=None):
        self.mc, self.share, self.videos = mc or [], share or [], videos or []
        # hook leg: {(cli, session-or-profile): {call_id: {"is_error", "text"}} | None}; absent key = no store
        self.records, self.record_reads = records or {}, []
        self.private = private or []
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
        sv.executescript(service_ledger._SCHEMA)  # the service's own tables (location + ledger for the audit)
        sv.executemany("insert into ledger (command_id, idempotency_key, state, final, reply_json, updated_at) "
                       "values (?,?,?,?,?,?)", [(i, i, "published", 1, "{}", iso(500)) for i in ledger])
        # locations: (location, artifact_id, deleted); ledger_rows: (artifact_id, updated_at[, state="published"])
        sv.executemany("insert into location (location, artifact_id, head_key, head_meta_sha256, watermark, deleted) "
                       "values (?,?,'k','m','w',?)", locations)
        sv.executemany("insert into ledger (command_id, idempotency_key, artifact_id, state, final, reply_json, updated_at) "
                       "values (?,?,?,?,?,?,?)",
                       [(f"cmd-{n}", f"key-{n}", aid, *(rest or ("published",)), 1, "{}", at)
                        for n, (aid, at, *rest) in enumerate(ledger_rows)])
        sv.commit(); sv.close()
        v = sqlite3.connect(self.vault)
        v.executescript("""create table projections(event_id text primary key);
            create table holds(event_id text, kind text, reason text, held_at text, resolution text);""")
        v.executemany("insert into projections values (?)", [(p,) for p in projections])
        v.executemany("insert into holds values (?,?,?,?,?)", vault_holds)
        v.commit(); v.close()

    def mc_list(self, bucket):
        return {"projects": self.mc, "share": self.share, "artifact-private": self.private}[bucket]

    def r2_videos(self):
        return self.videos

    def tool_records(self, cli, key, call_ids):
        self.record_reads.append((cli, key, sorted(call_ids)))
        return self.records.get((cli, key))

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


def write_cutover(tmp: Path, minutes_ago: float = 1440) -> Path:
    path = tmp / "cutover.json"
    path.write_text(json.dumps({"story": "t", "cutover_utc": (NOW - dt.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")}))
    return path


def args(tmp: Path, **kw):
    cutover = tmp / "cutover.json"
    if not cutover.exists():
        write_cutover(tmp)
    argv = ["--state-dir", str(tmp / "state"), "--metrics-file", str(tmp / "m.prom"),
            "--sidecar-db", str(tmp / "sidecar.sqlite3"), "--vault-db", str(tmp / "vault.sqlite3"),
            "--service-db", str(tmp / "service.sqlite3"), "--cutover-file", str(cutover)]
    a = ap.parse_args(argv)
    for k, v in kw.items():
        setattr(a, k, v)
    return a


def sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class PublishedHelpers(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cutover = write_cutover(self.tmp, 1440)  # a day before NOW

    def row(self, key, minutes_ago=600):
        return {"key": key, "mtime": iso(minutes_ago), "size": 10}

    def leg(self, src, **kw):
        return ap.leg_published(src, NOW, args(self.tmp, **kw))

    def ids(self, leg):
        return {m["id"] for m in leg["misses"]}


class PublishedLeg(PublishedHelpers):
    """The cutover audit (story 5.6): storage newer than the lock must be in the service's own sqlite."""

    def test_listing_rules_ignore_hubs_legacy_and_shallow_keys(self):
        rows = [self.row("tolt/index-abc123.html"), self.row("tolt/0e583358-6ae5-450a/some/index.html"),
                self.row("tolt/2026-12-01/x.html"), self.row("tolt/2026-12-01/page/index.html"),
                self.row("tolt/2026-12-01/page/a.css")]
        got = ap.minio_artifacts(rows)
        self.assertEqual(list(got), [("tolt", "2026-12-01", "page")])
        self.assertEqual(got[("tolt", "2026-12-01", "page")]["files"], 2)
        self.assertEqual(list(ap.private_artifacts([self.row("s/n/index.html"), self.row("s/flat.html"),
                                                    self.row("s/.hidden/x"), self.row(".h/n/x")])), [("s", "n")])

    def test_direct_write_with_no_location_row_is_a_miss(self):
        src = FakeSources(self.tmp, mc=[self.row("p/2026-12-06/x/index.html")])
        leg = self.leg(src)
        self.assertEqual(self.ids(leg), {"minio-projects:p/2026-12-06/x"})
        self.assertEqual(leg["misses"][0]["class"], "direct_write")
        self.assertEqual((leg["expected"], leg["detail"]["missing_by_class"]), (1, {"direct_write": 1}))

    def test_a_service_write_is_covered(self):
        src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/x/index.html", 600)],
                          locations=[("minio-projects|p|2026-12-04|x", "A1", 0)],
                          ledger_rows=[("A1", iso(599))])
        leg = self.leg(src)
        self.assertEqual((leg["status"], leg["missing"], leg["expected"]), ("ok", 0, 1))

    def test_a_location_row_without_a_ledger_row_is_still_a_direct_write(self):
        src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/x/index.html")],
                          locations=[("minio-projects|p|2026-12-04|x", "A1", 0)], ledger_rows=[("OTHER", iso(500))])
        self.assertEqual(self.ids(self.leg(src)), {"minio-projects:p/2026-12-04/x"})

    def test_rewrite_over_a_service_location_is_write_after_ledger_but_inside_slack_is_not(self):
        src = FakeSources(
            self.tmp,
            mc=[self.row("p/2026-12-04/stale/index.html", 120), self.row("p/2026-12-04/near/index.html", 120),
                self.row("p/2026-12-04/young/index.html", 5)],
            locations=[(f"minio-projects|p|2026-12-04|{n}", n, 0) for n in ("stale", "near", "young")],
            ledger_rows=[("stale", iso(300)), ("near", iso(140)), ("young", iso(300))])
        leg = self.leg(src)
        self.assertEqual(self.ids(leg), {"minio-projects:p/2026-12-04/stale#after-ledger"})
        self.assertEqual(leg["misses"][0]["class"], "write_after_ledger")
        self.assertEqual(leg["pending_in_grace"], 1)  # the rewrite inside grace

    def test_a_later_non_write_ledger_row_cannot_cover_a_direct_rewrite(self):
        """DW-48: a duplicate/superseded/rejected/absent answer bumps updated_at on the artifact id but writes
        nothing, so it must not mask an object written after the last real write."""
        for state in ("duplicate", "superseded", "rejected", "absent"):
            with self.subTest(state=state):
                src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/x/index.html", 120)],
                                  locations=[("minio-projects|p|2026-12-04|x", "A", 0)],
                                  ledger_rows=[("A", iso(300)), ("A", iso(100), state)])
                leg = self.leg(src)
                self.assertEqual(self.ids(leg), {"minio-projects:p/2026-12-04/x#after-ledger"})
                self.assertEqual(leg["misses"][0]["class"], "write_after_ledger")

    def test_a_later_failed_or_deleted_or_published_row_still_covers(self):
        # failed may have written part of the artifact; published and deleted are writes
        for state in ("failed", "published"):
            with self.subTest(state=state):
                src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/x/index.html", 120)],
                                  locations=[("minio-projects|p|2026-12-04|x", "A", 0)],
                                  ledger_rows=[("A", iso(300)), ("A", iso(100), state)])
                self.assertEqual(self.leg(src)["missing"], 0)

    def test_an_artifact_with_only_non_write_ledger_rows_has_no_write_evidence(self):
        src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/x/index.html", 120)],
                          locations=[("minio-projects|p|2026-12-04|x", "A", 0)],
                          ledger_rows=[("A", iso(100), "duplicate")])
        leg = self.leg(src)
        self.assertEqual(leg["misses"][0]["class"], "direct_write")

    def test_the_newest_ledger_row_of_the_artifact_counts(self):
        src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/x/index.html", 120)],
                          locations=[("minio-projects|p|2026-12-04|x", "A", 0)],
                          ledger_rows=[("A", iso(500)), ("A", iso(100))])
        self.assertEqual(self.leg(src)["missing"], 0)

    def test_objects_left_after_a_delete_are_a_miss(self):
        src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/gone/index.html")],
                          locations=[("minio-projects|p|2026-12-04|gone", "A", 1)], ledger_rows=[("A", iso(500))])
        leg = self.leg(src)
        self.assertEqual(self.ids(leg), {"minio-projects:p/2026-12-04/gone#after-delete"})
        self.assertEqual(leg["misses"][0]["class"], "present_after_delete")

    def test_pre_cutover_locations_hubs_and_the_ship_board_prefix_are_ignored_and_counted(self):
        hub, day_hub = "index-774cd3e2dfa5c177.html", "index-774cd3e2dfa5c177.html"
        ship = "33god/a88a63b1-830a-5600-9475-23877bff0e0c/g33-ship-board/board.json"
        src = FakeSources(
            self.tmp,
            mc=[self.row("p/2026-11-01/old/index.html", 60 * 24 * 40),                 # before the lock
                self.row(f"tolt/{hub}", 60), self.row(f"tolt/2026-12-04/{day_hub}", 60), self.row(ship, 60),
                self.row("pjangler/pjan-1/old/x.log", 60 * 24 * 90)])
        leg = self.leg(src)
        self.assertEqual((leg["missing"], leg["expected"]), (0, 0))
        self.assertEqual(leg["detail"]["pre_cutover_locations"], 1)
        self.assertEqual(leg["detail"]["nonstandard_layout_objects_after_cutover"],
                         {"projects": {}, "share": 0, "private": 0})

    def test_a_post_cutover_key_outside_the_layout_is_a_direct_write_miss(self):
        """Since the lock only the service writes, so the shapes the layout-keyed audit cannot see still count."""
        tok = "b" * 24
        src = FakeSources(
            self.tmp,
            mc=[self.row("pjangler/pjan-200/6d56280/build.log", 60), self.row("pjangler/pjan-200/x.log", 70),
                self.row("tolt/0e583358-6ae5-450a/x/index.html", 60), self.row("33god/evil.html", 60),
                self.row("tolt/2026-12-04/payload.html", 60), self.row("tolt/index-notahub.html", 60),
                self.row("33god/a88a63b1-830a-5600-9475-23877bff0e0c/other-prefix/x", 60),
                self.row("tolt/not-a-date/name/index.html", 60 * 24 * 90)],           # old: before the lock
            share=[self.row(f"{tok}/flat.html", 60)], private=[self.row("slug/flat.html", 60)])
        leg = self.leg(src)
        self.assertEqual(self.ids(leg), {
            "minio-projects:pjangler/pjan-200#nonstandard", "minio-projects:tolt/0e583358-6ae5-450a#nonstandard",
            "minio-projects:33god/evil.html#nonstandard", "minio-projects:tolt/2026-12-04#nonstandard",
            "minio-projects:tolt/index-notahub.html#nonstandard",
            "minio-projects:33god/a88a63b1-830a-5600-9475-23877bff0e0c#nonstandard",
            f"minio-share:stray@{hashlib.sha256((tok + '/flat.html').encode()).hexdigest()[:12]}#nonstandard",
            f"minio-private:stray@{hashlib.sha256(b'slug/flat.html').hexdigest()[:12]}#nonstandard"})
        self.assertEqual({m["class"] for m in leg["misses"]}, {"direct_write_nonstandard"})
        self.assertNotIn(tok, json.dumps(leg["misses"]))  # a share key's first part is its token
        self.assertEqual(leg["detail"]["missing_by_class"], {"direct_write_nonstandard": 8})

    def test_a_stray_inside_grace_is_pending_and_a_stray_misses_reset_the_streak(self):
        src = FakeSources(self.tmp, mc=[self.row("pjangler/x.log", 5)])
        leg = self.leg(src)
        self.assertEqual((leg["missing"], leg["pending_in_grace"]), (0, 1))
        stale = self.leg(FakeSources(self.tmp, mc=[self.row("pjangler/x.log", 60)]))
        self.assertEqual(stale["missing"], 1)
        report = {"legs": {n: dict(ap.new_leg(n), status="ok") for n in ap.ALL_LEGS}}
        report["legs"]["published"] = stale
        streak = ap.load_streak(self.tmp / "streak.json", NOW)
        ap.update_streak(streak, report, NOW, 6)
        self.assertIsNone(streak["legs"]["published"]["zero_since"])
        self.assertIsNone(streak["zero_since"])

    def test_the_cutover_instant_is_exclusive(self):
        write_cutover(self.tmp, 600)
        src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/a/index.html", 600), self.row("p/2026-12-04/b/index.html", 599)])
        leg = self.leg(src)
        self.assertEqual(self.ids(leg), {"minio-projects:p/2026-12-04/b"})
        self.assertEqual(leg["detail"]["pre_cutover_locations"], 1)

    def test_share_private_and_r2_keys(self):
        tok = "b" * 24
        covered = FakeSources(
            self.tmp,
            share=[self.row(f"{tok}/n/index.html")], private=[self.row("slug/pn/index.html")],
            videos=[{"name": "vid", "kind": "video", "updated": iso(600)}],
            locations=[(f"minio-share|{sha(tok)}|n", "S", 0), ("minio-private|slug||pn", "P", 0), ("r2-video|vid", "V", 0)],
            ledger_rows=[("S", iso(599)), ("P", iso(599)), ("V", iso(599))])
        leg = self.leg(covered)
        self.assertEqual((leg["missing"], leg["expected"]), (0, 3))
        self.assertEqual(leg["detail"]["expected_by_host"], {"minio-share": 1, "minio-private": 1, "r2-video": 1})
        direct = FakeSources(self.tmp, share=[self.row(f"{tok}/n/index.html")], private=[self.row("slug/pn/index.html")],
                             videos=[{"name": "vid", "kind": "video", "updated": iso(600)}])
        leg = self.leg(direct)
        self.assertEqual(self.ids(leg), {f"minio-share:n@{sha(tok)[:12]}", "minio-private:slug/pn", "r2-video:vid"})
        self.assertEqual(leg["detail"]["missing_by_host"], {"minio-share": 1, "minio-private": 1, "r2-video": 1})
        self.assertNotIn(tok, json.dumps(leg))  # the bearer token never reaches the report
        self.assertIn(sha(tok)[:12], json.dumps(leg))

    def test_a_wrong_share_token_hash_is_a_direct_write(self):
        tok = "b" * 24
        src = FakeSources(self.tmp, share=[self.row(f"{tok}/n/index.html")],
                          locations=[(f"minio-share|{sha('c' * 24)}|n", "S", 0)], ledger_rows=[("S", iso(500))])
        self.assertEqual(len(self.leg(src)["misses"]), 1)

    def test_a_young_location_is_pending_never_a_miss(self):
        src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/fresh/index.html", 5)])
        leg = self.leg(src)
        self.assertEqual((leg["missing"], leg["pending_in_grace"], leg["expected"]), (0, 1, 1))

    def test_candystore_is_not_consulted(self):
        class NoCandystore(FakeSources):
            def psql_rows(self, sql):
                raise AssertionError("the published audit must not query Candystore")
        self.assertEqual(self.leg(NoCandystore(self.tmp))["status"], "ok")

    def test_cutover_file_problems_are_an_error_not_zero(self):
        src = FakeSources(self.tmp)
        self.assertEqual(self.leg(src, cutover_file=self.tmp / "nope.json")["status"], "error")
        for bad in ("{not json", json.dumps({"story": "x"}), json.dumps({"cutover_utc": "yesterday"}), json.dumps([])):
            path = self.tmp / "bad.json"
            path.write_text(bad)
            leg = self.leg(src, cutover_file=path)
            self.assertEqual(leg["status"], "error", bad)
            self.assertIn("cutover", leg["error"])

    def test_the_tracked_cutover_file_parses(self):
        self.assertIsNotNone(ap.load_cutover(ap.CUTOVER_FILE))

    def test_source_failures_are_errors_not_zero(self):
        class NoVideos(FakeSources):
            def r2_videos(self):
                raise ap.SourceError("no creds")

        class NoPrivate(FakeSources):
            def mc_list(self, bucket):
                if bucket == "artifact-private":
                    raise ap.SourceError("artifact-private listing credentials unavailable (vault item x)")
                return super().mc_list(bucket)

        self.assertEqual(self.leg(NoVideos(self.tmp))["status"], "error")
        self.assertEqual(self.leg(NoPrivate(self.tmp))["status"], "error")
        self.assertEqual(self.leg(FakeSources(self.tmp), service_db=self.tmp / "gone.sqlite3")["status"], "error")
        # a service db without the audit's tables is also unreadable, never clean
        bare = self.tmp / "bare.sqlite3"
        sqlite3.connect(bare).close()
        self.assertEqual(self.leg(FakeSources(self.tmp), service_db=bare)["status"], "error")

    def test_cap_reports_truncated_not_silent(self):
        src = FakeSources(self.tmp, mc=[self.row(f"p/2026-12-04/n{i}/index.html") for i in range(7)])
        leg = self.leg(src, max_list=3)
        self.assertEqual((leg["missing"], len(leg["misses"]), leg["truncated"]), (7, 3, 4))
        self.assertEqual(len(leg["all_miss_ids"]), 7)

    def test_the_service_database_is_opened_read_only_for_the_audit(self):
        src = FakeSources(self.tmp)
        conn = src.sqlite_ro(self.tmp / "service.sqlite3")
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("delete from location")
        conn.close()


class PublishedLegFailOpen(PublishedHelpers):
    """Items that used to read as covered or vanish silently: each is a miss or a counted gap now."""

    def test_a_ledger_time_nobody_can_parse_is_write_after_ledger_not_covered(self):
        for bad in ("not a time", "", None):
            src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/x/index.html", 120)],
                              locations=[("minio-projects|p|2026-12-04|x", "A", 0)])
            con = sqlite3.connect(self.tmp / "service.sqlite3")
            con.execute("pragma foreign_keys=off")
            try:
                con.execute("insert into ledger (command_id, idempotency_key, artifact_id, state, final, reply_json, updated_at) "
                            "values ('c','k','A','published',1,'{}',?)", (bad,))
            except sqlite3.IntegrityError:
                con.close()  # the schema forbids a NULL time: only the unparseable forms are reachable
                self.assertIsNone(bad)
                continue
            con.commit(); con.close()
            leg = self.leg(src)
            self.assertEqual(self.ids(leg), {"minio-projects:p/2026-12-04/x#after-ledger"}, repr(bad))

    def test_the_ledger_maximum_is_taken_in_python_over_mixed_timestamp_formats(self):
        # as text "2026-12-04T09:00:00+00:00" > "2026-12-04T09:00:00Z" only by accident of the suffix; and a plain
        # string max would pick "2026-12-04 9" style rows wrongly. Mixed formats: the later instant must win.
        src = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/x/index.html", 120)],
                          locations=[("minio-projects|p|2026-12-04|x", "A", 0)],
                          ledger_rows=[("A", (NOW - dt.timedelta(minutes=119)).strftime("%Y-%m-%dT%H:%M:%SZ")),
                                       ("A", (NOW - dt.timedelta(minutes=300)).isoformat())])
        locations, last = ap.read_service_locations(src, self.tmp / "service.sqlite3")
        self.assertEqual(last["A"], (NOW - dt.timedelta(minutes=119)).replace(microsecond=0))
        self.assertEqual(self.leg(src)["missing"], 0)  # the newer row (Z form) covers the write

    def test_unparseable_listing_mtimes_are_counted_per_host(self):
        tok = "b" * 24
        src = FakeSources(
            self.tmp,
            mc=[{"key": "p/2026-12-04/x/index.html", "mtime": None, "size": 1},
                {"key": "p/2026-12-04/y/index.html", "mtime": "garbage", "size": 1},
                {"key": "odd/stuff/z.txt", "mtime": "", "size": 1}],
            share=[{"key": f"{tok}/n/index.html", "mtime": None, "size": 1}],
            private=[{"key": "slug/pn/index.html", "mtime": "garbage", "size": 1},
                     {"key": "slug/flat.html", "mtime": None, "size": 1}],
            videos=[{"name": "vid", "kind": "video", "updated": None}, {"name": "vid2", "kind": "video", "updated": "??"}])
        leg = self.leg(src)
        self.assertEqual(leg["detail"]["unparseable_mtime_objects"],
                         {"minio-projects": 3, "minio-share": 1, "minio-private": 2, "r2-video": 2})
        self.assertEqual(leg["status"], "ok")
        self.assertEqual(self.leg(FakeSources(self.tmp))["detail"]["unparseable_mtime_objects"], {})

    def test_share_and_private_keys_at_a_nonstandard_depth_after_the_cutover_are_counted(self):
        tok = "b" * 24
        src = FakeSources(
            self.tmp,
            share=[self.row(f"{tok}/flat.html", 60), self.row(f"{tok}/old.html", 60 * 24 * 9), self.row("nottoken/n/x.html", 60),
                   self.row(f"{tok}/n/index.html", 60)],
            private=[self.row("slug/flat.html", 60), self.row("slug/old.html", 60 * 24 * 9), self.row("slug/pn/index.html", 60)])
        detail = self.leg(src)["detail"]["nonstandard_layout_objects_after_cutover"]
        self.assertEqual((detail["share"], detail["private"], detail["projects"]), (2, 1, {}))

    def test_the_stray_counters_are_per_bucket_helpers_too(self):
        cutoff = NOW - dt.timedelta(minutes=1440)
        stray, bad = ap.Counter(), ap.Counter()
        ap.share_artifacts([self.row("xx", 5)], bad, cutoff, stray)
        ap.private_artifacts([self.row("a/b", 5), self.row(".h/b", 5)], bad, cutoff, stray)
        self.assertEqual((dict(stray), dict(bad)), ({"share": 1, "private": 1}, {}))

    def test_a_fresh_delete_is_pending_and_a_stale_one_is_a_miss(self):
        src = FakeSources(
            self.tmp,
            mc=[self.row("p/2026-12-04/fresh/index.html", 100), self.row("p/2026-12-04/stale/index.html", 100)],
            locations=[("minio-projects|p|2026-12-04|fresh", "F", 1), ("minio-projects|p|2026-12-04|stale", "S", 1)],
            ledger_rows=[("F", iso(3)), ("S", iso(60))])  # grace is 15 minutes by default
        leg = self.leg(src)
        self.assertEqual(self.ids(leg), {"minio-projects:p/2026-12-04/stale#after-delete"})
        self.assertEqual(leg["pending_in_grace"], 1)
        # a deleted location whose ledger time cannot be read is not given the benefit of the doubt
        bad = FakeSources(self.tmp, mc=[self.row("p/2026-12-04/x/index.html", 100)],
                          locations=[("minio-projects|p|2026-12-04|x", "X", 1)], ledger_rows=[("X", "garbage")])
        self.assertEqual(self.leg(bad)["missing"], 1)


class ServiceConstructedKeys(PublishedHelpers):
    """The audit's location keys must be the ones the service itself writes, for all four hosts."""

    @classmethod
    def load_service(cls):
        root = Path(__file__).resolve().parents[2] / "services/artifact-service"
        import sys
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        spec = importlib.util.spec_from_file_location("svc_conftest", root / "tests/conftest.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def setUp(self):
        super().setUp()
        try:
            self.svc = self.load_service()
        except Exception as exc:  # pytest or the service tree missing: not this suite's failure
            self.skipTest(f"service test helpers unavailable: {exc}")
        from artifact_service import contract
        self.contract = contract
        self.token = "0123456789abcdef0123456789abcdef"

    def views(self):
        c, svc = self.contract, self.svc
        return {
            "minio-projects": c.CommandView.from_envelope(svc.make_command(name="pg", slug="proj")),
            "minio-share": c.CommandView.from_envelope(svc.make_command(name="sh", slug="proj", share=True, token=self.token)),
            "minio-private": c.CommandView.from_envelope(svc.make_command(name="pv", slug="proj", private=True)),
            "r2-video": c.CommandView.from_envelope(svc.make_video_command(name="vd", slug="proj")),
        }

    def deletes(self):
        c, svc = self.contract, self.svc
        return {h: c.DeleteView.from_envelope(svc.make_delete_command(host=h, name=n, slug="proj", token=self.token))
                for h, n in (("minio-projects", "pg"), ("minio-share", "sh"), ("minio-private", "pv"), ("r2-video", "vd"))}

    def storage(self, views):
        v = views
        return dict(
            mc=[self.row(v["minio-projects"].prefix + "index.html")],
            share=[self.row(v["minio-share"].prefix + "index.html")],
            private=[self.row(v["minio-private"].prefix + "index.html")],
            videos=[{"name": v["r2-video"].name, "kind": "video", "updated": iso(600)}])

    def test_the_audit_finds_zero_misses_for_every_host_keyed_by_the_services_own_locations(self):
        views = self.views()
        self.assertEqual(views["minio-projects"].location,
                         self.contract.project_artifact_location("minio-projects", "proj", views["minio-projects"].url_date, "pg"))
        locations = [(v.location, v.artifact_id, 0) for v in views.values()]
        src = FakeSources(self.tmp, **self.storage(views), locations=locations,
                          ledger_rows=[(v.artifact_id, iso(599)) for v in views.values()])
        leg = self.leg(src)
        self.assertEqual((leg["missing"], leg["expected"], leg["status"]), (0, 4, "ok"), leg["misses"])
        self.assertEqual(leg["detail"]["expected_by_host"], {h: 1 for h in views})
        # the same storage with no service rows is four direct writes: the keys are genuinely compared
        bare = FakeSources(self.tmp, **self.storage(views))
        self.assertEqual({m["host"] for m in self.leg(bare)["misses"]}, set(views))

    def test_the_services_delete_locations_match_the_audit_for_every_host(self):
        views, deletes = self.views(), self.deletes()
        self.assertEqual({h: d.location for h, d in deletes.items()}, {h: v.location for h, v in views.items()})
        src = FakeSources(self.tmp, **self.storage(views), locations=[(d.location, d.artifact_id, 1) for d in deletes.values()],
                          ledger_rows=[(d.artifact_id, iso(300)) for d in deletes.values()])
        leg = self.leg(src)
        self.assertEqual({m["class"] for m in leg["misses"]}, {"present_after_delete"})
        self.assertEqual({m["host"] for m in leg["misses"]}, set(views))


class PrivateListing(unittest.TestCase):
    """Sources.mc_list('artifact-private'): an ephemeral MC_HOST_ in a child env, never a file or argv."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.log = self.tmp / "mc.log"
        op = self.tmp / "op"
        op.write_text('#!/bin/sh\ncase "$2" in\n*/username) echo reader-user ;;\n*/credential) echo s3cr3t/pw+x ;;\n'
                      '*) exit 1 ;; esac\n')
        mc = self.tmp / "mc"
        mc.write_text(f'#!/bin/sh\necho "$@" >> {self.log}\nenv | grep ^MC_HOST_ >> {self.log}\n'
                      '[ -n "$MC_FAIL" ] && { echo "denied for $MC_HOST_parityprivate" >&2; exit 1; }\n'
                      'echo \'{"type":"file","key":"slug/n/index.html","lastModified":"2026-12-05T16:00:00Z","size":3}\'\n')
        for f in (op, mc):
            f.chmod(0o755)
        self.env = {"ARTIFACT_PARITY_OP": str(op), "ARTIFACT_PARITY_MC": str(mc)}

    def test_lists_with_the_item_credential_in_the_child_env_only(self):
        with mock.patch.dict("os.environ", self.env):
            rows = ap.Sources().mc_list("artifact-private")
            self.assertNotIn("MC_HOST_parityprivate", __import__("os").environ)  # not leaked into this process
        self.assertEqual([r["key"] for r in rows], ["slug/n/index.html"])
        log = self.log.read_text()
        self.assertIn("ls --json --recursive parityprivate/artifact-private/", log)
        self.assertIn("MC_HOST_parityprivate=https://reader-user:s3cr3t%2Fpw%2Bx@s3.delo.sh", log)
        argv_line = log.splitlines()[0]
        self.assertNotIn("s3cr3t", argv_line)
        self.assertNotIn("reader-user", argv_line)

    def test_a_vault_failure_names_the_item_id_only(self):
        with mock.patch.dict("os.environ", {**self.env, "ARTIFACT_PARITY_PRIVATE_OP_ITEM": "item123",
                                            "ARTIFACT_PARITY_OP": "/bin/false"}):
            with self.assertRaises(ap.SourceError) as cm:
                ap.Sources().mc_list("artifact-private")
        self.assertIn("item123", str(cm.exception))
        self.assertNotIn("s3cr3t", str(cm.exception))

    def test_a_failed_listing_scrubs_the_secret_from_the_error(self):
        with mock.patch.dict("os.environ", {**self.env, "MC_FAIL": "1"}):
            with self.assertRaises(ap.SourceError) as cm:
                ap.Sources().mc_list("artifact-private")
        self.assertNotIn("s3cr3t", str(cm.exception))
        self.assertNotIn("pw%2Bx", str(cm.exception))

    def test_a_secret_straddling_the_200_char_cut_is_scrubbed_before_truncation(self):
        mc = self.tmp / "mc-long"
        mc.write_text('#!/bin/sh\npad=$(printf "x%.0s" $(seq 1 175))\n'
                      'echo "$pad $MC_HOST_parityprivate" >&2\nexit 1\n')
        mc.chmod(0o755)
        with mock.patch.dict("os.environ", {**self.env, "ARTIFACT_PARITY_MC": str(mc)}):
            with self.assertRaises(ap.SourceError) as cm:
                ap.Sources().mc_list("artifact-private")
        msg = str(cm.exception)
        self.assertIn("***", msg)
        for fragment in ("s3cr", "reader-"):  # the head of either secret, which a scrub-after-cut would leave
            self.assertNotIn(fragment, msg)
        self.assertLessEqual(len(msg.split(": ", 1)[1]), 200)

    def test_the_other_buckets_use_the_agent_alias_without_a_vault_read(self):
        with mock.patch.dict("os.environ", {**self.env, "ARTIFACT_PARITY_OP": "/bin/false", "ARTIFACTS_MC_ALIAS": "artifacts"}):
            ap.Sources().mc_list("projects")
        self.assertIn("artifacts/projects/", self.log.read_text())
        self.assertNotIn("MC_HOST_parityprivate", self.log.read_text())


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


class HookAbandonedAndBudget(unittest.TestCase):
    """DW-50: an unpaired write call that the CLI's own record shows wrote nothing is not a miss; the rest is
    tolerated per CLI within a rate budget (clean for ok/streak/exit/reset-alert) and still a listed miss."""

    REQ_MIN = 600  # the requests happened 600 minutes before NOW

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def row(self, n, done=False, tool="Write", cli="claude", session="sess-0001", profile=None, **kw):
        return {"id": str(n), "time": iso(self.REQ_MIN), "cli": cli, "tool": tool, "call_id": f"t{n}", "done": done,
                "session": session, "profile": profile if profile is not None else ("pm" if cli == "hermes" else None),
                **kw}

    def leg(self, rows, records=None, **kw):
        return ap.leg_hook(FakeSources(self.tmp, hook_rows=rows, records=records), NOW, args(self.tmp, **kw))

    def miss_ids(self, leg):
        return [m["id"] for m in leg["misses"]]

    @staticmethod
    def rec(is_error, text="x"):
        return {"is_error": is_error, "text": text}

    def test_a_call_the_cli_recorded_as_refused_or_failed_is_abandoned(self):
        records = {("claude", "sess-0001"): {"t1": self.rec(True, "User rejected tool use")},
                   ("hermes", "pm"): {"t2": self.rec(True, '{"success": false, "error": "Could not find a match"}')}}
        leg = self.leg([self.row(1), self.row(2, cli="hermes", tool="patch")], records, hook_unpaired_budget=0)
        self.assertEqual((leg["missing"], leg["detail"]["abandoned_count"]), (0, 2))
        self.assertEqual(leg["detail"]["abandoned_by_cli"], {"claude": 1, "hermes": 1})
        self.assertIn("User rejected tool use", leg["detail"]["abandoned"][0]["reason"])
        self.assertEqual(leg["expected"], 2)  # abandoned calls still count as expected requests
        self.assertTrue(ap.leg_clean(leg))

    def test_a_call_that_ran_is_a_miss_naming_the_lost_completed_event(self):
        # the live residue on 2026-12-05: every one of the six was a landed edit whose completed event was lost
        leg = self.leg([self.row(1, target="/x/a.kt")], {("claude", "sess-0001"): {"t1": self.rec(False)}})
        self.assertEqual((leg["missing"], leg["detail"]["abandoned_count"]), (1, 0))
        self.assertIn("completed event was lost", leg["misses"][0]["reason"])
        self.assertEqual(leg["misses"][0]["target"], "/x/a.kt")

    def test_the_file_system_is_never_evidence(self):
        # a landed write whose file was later deleted, and one whose request time trails the write by 13 s, looked
        # abandoned to the old mtime/absent-file rule; the record says they ran, and nothing stats a path any more
        self.assertFalse(hasattr(ap.Sources, "path_probe"))
        leg = self.leg([self.row(1, target=str(self.tmp / "gone.tmp")), self.row(2, target="/tmp/repro.py")],
                       {("claude", "sess-0001"): {"t1": self.rec(False), "t2": self.rec(False)}})
        self.assertEqual((leg["missing"], leg["detail"]["abandoned_count"]), (2, 0))

    def test_no_result_in_the_record_is_a_miss(self):
        leg = self.leg([self.row(1)], {("claude", "sess-0001"): {}})
        self.assertIn("no result for the call", leg["misses"][0]["reason"])

    def test_no_record_store_on_this_host_is_a_miss(self):
        leg = self.leg([self.row(1), self.row(2, cli="hermes", tool="patch", profile="other-pm")])
        self.assertEqual(leg["missing"], 2)
        self.assertEqual(sorted(m["reason"] for m in leg["misses"]),
                         ["no claude transcript for session sess-0001 on this host",
                          "no hermes state.db for profile other-pm on this host"])

    def test_codex_and_unknown_clis_have_no_reader_and_unknown_keys_are_misses(self):
        leg = self.leg([self.row(1, cli="codex", tool="apply_patch"), self.row(2, cli=None),
                        self.row(3, session=""), self.row(4, cli="hermes", tool="patch", profile="")])
        self.assertEqual(sorted(m["reason"] for m in leg["misses"]),
                         ["no record reader for codex", "no record reader for unknown", "profile unknown",
                          "session unknown"])

    def test_a_remote_host_is_never_abandoned(self):
        records = {("claude", "sess-0001"): {"t1": self.rec(True)}}
        self.assertIn("remote host", self.leg([self.row(1, host="mac-mini.local")], records)["misses"][0]["reason"])
        local = self.row(1, host=ap.socket.gethostname())
        self.assertEqual(self.leg([local], records)["detail"]["abandoned_count"], 1)

    def test_paired_calls_never_read_a_record_and_each_session_is_read_once(self):
        src = FakeSources(self.tmp, hook_rows=[self.row(1, done=True), self.row(2), self.row(3),
                                               self.row(4, cli="hermes", tool="patch")])
        leg = ap.leg_hook(src, NOW, args(self.tmp))
        self.assertEqual(sorted(src.record_reads), [("claude", "sess-0001", ["t2", "t3"]), ("hermes", "pm", ["t4"])])
        self.assertEqual((leg["expected"], leg["missing"], leg["detail"]["records_read"]), (4, 3, 2))

    def test_record_reads_are_capped_per_run_and_the_rest_stay_misses(self):
        rows = [self.row(i, session=f"sess-{i:04d}") for i in range(ap.HOOK_RECORD_GROUP_CAP + 3)]
        records = {("claude", f"sess-{i:04d}"): {f"t{i}": self.rec(True)} for i in range(len(rows))}
        src = FakeSources(self.tmp, hook_rows=rows, records=records)
        leg = ap.leg_hook(src, NOW, args(self.tmp))
        self.assertEqual(len(src.record_reads), ap.HOOK_RECORD_GROUP_CAP)
        self.assertEqual((leg["detail"]["abandoned_count"], leg["missing"]), (ap.HOOK_RECORD_GROUP_CAP, 3))
        self.assertTrue(all("not read" in m["reason"] for m in leg["misses"]))

    def test_nested_hermes_calls_are_out_of_the_leg(self):
        # execute_code's nested write_file: synthesized id, post_tool_call suppressed by hermes (DW-56)
        rows = [self.row(1, cli="hermes", tool="write_file", nested=True),
                self.row(2, cli="hermes", tool="write_file", nested=True, done=True),
                self.row(3, cli="hermes", tool="patch", done=True)]
        src = FakeSources(self.tmp, hook_rows=rows)
        leg = ap.leg_hook(src, NOW, args(self.tmp))
        self.assertEqual((leg["expected"], leg["missing"], src.record_reads), (1, 0, []))
        self.assertEqual((leg["detail"]["nested_unpairable"], leg["detail"]["nested_unpairable_by_tool"]),
                         (2, {"write_file": 2}))

    def test_nested_calls_with_hermes_ids_are_measured_like_any_call(self):
        # Since the DW-56 fix hermes gives a nested call `<outer>#nested-<n>` and fires its post hook: such a call
        # is in the leg, pairs when its completed landed and is a miss when it did not.
        rows = [self.row(1, cli="hermes", tool="write_file", call_id="call_X#nested-1", done=True),
                self.row(2, cli="hermes", tool="write_file", call_id="call_X#nested-2", done=False),
                self.row(3, cli="hermes", tool="patch", done=True)]
        leg = self.leg(rows)
        self.assertEqual((leg["expected"], leg["missing"]), (3, 1))
        self.assertEqual(self.miss_ids(leg), ["hook:call_X#nested-2"])
        self.assertEqual((leg["detail"]["nested_measured"], leg["detail"]["nested_unpairable"]), (2, 0))
        self.assertEqual(leg["detail"]["nested_cutoff"], ap.HOOK_NESTED_CUTOFF.isoformat())

    def test_abandoned_sample_is_capped_but_the_count_is_exact(self):
        n = ap.ABANDONED_SAMPLE_CAP + 10
        records = {("claude", "sess-0001"): {f"t{i}": self.rec(True) for i in range(n)}}
        leg = self.leg([self.row(i) for i in range(n)], records)
        self.assertEqual(leg["detail"]["abandoned_count"], n)
        self.assertEqual(len(leg["detail"]["abandoned"]), ap.ABANDONED_SAMPLE_CAP)

    def unpaired(self, n_miss, n_done, cli="claude"):
        """n_miss misses (no record store: not provable) among n_miss + n_done requests of one CLI."""
        return ([self.row(i, cli=cli) for i in range(n_miss)]
                + [self.row(1000 + i, done=True, cli=cli) for i in range(n_done)])

    def test_budget_tolerates_misses_up_to_floor_of_rate_times_the_clis_requests(self):
        leg = self.leg(self.unpaired(3, 997))  # 1000 claude requests, 0.002 * 1000 = 2 allowed
        self.assertEqual((leg["expected"], leg["missing"], leg["detail"]["allowed"], leg["tolerated"]), (1000, 3, 2, False))
        self.assertEqual(leg["detail"]["over_budget_by_cli"], {"claude": 3})
        leg = self.leg(self.unpaired(2, 998))
        self.assertEqual((leg["missing"], leg["detail"]["allowed"], leg["tolerated"]), (2, 2, True))
        self.assertEqual((leg["detail"]["budget"], leg["detail"]["allowed_by_cli"]), (0.002, {"claude": 2}))
        self.assertEqual(len(leg["misses"]), 2)  # tolerated misses are still listed and counted
        self.assertTrue(ap.leg_clean(leg))

    def test_the_budget_is_per_cli_so_a_small_cli_cannot_hide_under_a_big_one(self):
        # leg-wide, 1002 requests would allow 2; per CLI, codex's 2 requests allow 0 and both are lost
        rows = self.unpaired(0, 1000) + [self.row(5000 + i, cli="codex", tool="apply_patch") for i in range(2)]
        leg = self.leg(rows)
        self.assertEqual((leg["missing"], leg["tolerated"], leg["detail"]["over_budget_by_cli"]), (2, False, {"codex": 2}))
        self.assertEqual(leg["detail"]["allowed_by_cli"], {"claude": 2, "codex": 0})
        both = self.leg(self.unpaired(1, 999) + [self.row(6000 + i, cli="hermes", tool="patch", done=i > 0)
                                                 for i in range(600)])
        self.assertEqual((both["missing"], both["detail"]["allowed"], both["tolerated"]), (2, 3, True))

    def test_a_cli_none_of_whose_calls_paired_is_never_tolerated(self):
        # even a generous rate cannot tolerate total loss on one CLI
        leg = self.leg([self.row(i, cli="gemini", tool="write_file") for i in range(4)] + self.unpaired(0, 1000),
                       hook_unpaired_budget=1.0)
        self.assertEqual((leg["detail"]["allowed_by_cli"]["gemini"], leg["tolerated"]), (4, False))
        self.assertEqual(leg["detail"]["over_budget_by_cli"], {"gemini": 4})

    def test_zero_misses_is_clean_but_not_tolerated(self):
        leg = self.leg(self.unpaired(0, 1000))
        self.assertEqual((leg["missing"], leg["tolerated"]), (0, False))
        self.assertTrue(ap.leg_clean(leg))

    def test_a_small_cli_has_no_budget_and_strict_zero_disables_it(self):
        leg = self.leg(self.unpaired(1, 9))  # floor(0.002 * 10) = 0
        self.assertEqual((leg["detail"]["allowed"], leg["tolerated"]), (0, False))
        self.assertFalse(ap.leg_clean(leg))
        strict = self.leg(self.unpaired(2, 998), hook_unpaired_budget=0)
        self.assertFalse(strict["tolerated"])
        self.assertFalse(ap.leg_clean(strict))

    def test_systemic_hook_loss_exceeds_the_budget(self):
        leg = self.leg(self.unpaired(300, 700))
        self.assertEqual((leg["missing"], leg["tolerated"], ap.leg_clean(leg)), (300, False, False))

    def test_leg_clean_requires_an_evaluated_leg(self):
        self.assertFalse(ap.leg_clean({"status": "error", "missing": 0}))
        self.assertTrue(ap.leg_clean({"status": "ok", "missing": 0}))
        self.assertFalse(ap.leg_clean({"status": "ok", "missing": 1}))
        self.assertTrue(ap.leg_clean({"status": "ok", "missing": 1, "tolerated": True}))

    def test_the_default_budget_is_a_rate_of_two_per_thousand(self):
        self.assertEqual(args(self.tmp).hook_unpaired_budget, 0.002)
        self.assertEqual(ap.hook_budget(0.002, 1488), 2)
        self.assertEqual(ap.hook_budget(0.002, 1500), 3)  # float safe: 0.002 * 1500 is 3.0000000000000004
        self.assertEqual(ap.hook_budget(0.1, 30), 3)
        self.assertEqual(ap.hook_budget(0, 5000), 0)

    def run_main(self, rows, *extra):
        import contextlib, io
        src = FakeSources(self.tmp, hook_rows=rows)
        argv = ["--state-dir", str(self.tmp / "state"), "--sidecar-db", str(self.tmp / "sidecar.sqlite3"),
                "--vault-db", str(self.tmp / "vault.sqlite3"), "--service-db", str(self.tmp / "service.sqlite3"),
                "--cutover-file", str(write_cutover(self.tmp)), "--legs", "hook", "--no-metrics", "--no-state", *extra]
        out = io.StringIO()
        with mock.patch.object(ap, "now_utc", lambda: NOW), contextlib.redirect_stdout(out):
            return ap.main(argv, src), out.getvalue()

    def test_exit_code_and_ok_follow_the_budget(self):
        code, out = self.run_main(self.unpaired(2, 998), "--json")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertTrue(report["ok"])
        self.assertTrue(report["legs"]["hook"]["tolerated"])
        self.assertEqual(report["legs"]["hook"]["missing"], 2)  # raw count stays
        code, out = self.run_main(self.unpaired(3, 997), "--json")
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        code, _ = self.run_main(self.unpaired(3, 997), "--soft-exit")
        self.assertEqual(code, 0)
        code, _ = self.run_main(self.unpaired(2, 998), "--hook-unpaired-budget", "0")
        self.assertEqual(code, 1)

    def test_human_summary_marks_a_tolerated_leg(self):
        _, out = self.run_main(self.unpaired(2, 998))
        self.assertIn("tolerated, budget 2", out)
        self.assertIn("OK", out.splitlines()[0])

    def test_metrics_keep_the_raw_count_and_export_the_tolerated_gauge(self):
        tolerated = ap.build_report(FakeSources(self.tmp, hook_rows=self.unpaired(2, 998)), NOW,
                                    args(self.tmp, legs=["hook"]))
        text = ap.render_metrics(tolerated, NOW)
        self.assertIn('artifact_parity_missing{leg="hook"} 2', text)
        self.assertIn('artifact_parity_leg_tolerated{leg="hook"} 1', text)
        over = ap.build_report(FakeSources(self.tmp, hook_rows=self.unpaired(3, 997)), NOW, args(self.tmp, legs=["hook"]))
        self.assertIn('artifact_parity_leg_tolerated{leg="hook"} 0', ap.render_metrics(over, NOW))
        self.assertIn("# TYPE artifact_parity_leg_tolerated gauge", text)

    # ---- alerts (a tolerated leg never alerts; hovering at the budget line respects the rate limit)

    def alert(self, rows, at_hours, sent):
        a = args(self.tmp, legs=["hook"], alert_min_interval_hours=12)
        rep = ap.build_report(FakeSources(self.tmp, hook_rows=rows), NOW, a)
        with mock.patch.object(ap, "send_ntfy", lambda title, msg: sent.append(msg) or True):
            return ap.apply_alert(rep, a, NOW + dt.timedelta(hours=at_hours))["sent"], ap.load_state(a.state_dir / "state.json")

    def test_a_tolerated_leg_never_alerts_and_a_systemic_jump_alerts_at_once(self):
        sent = []
        self.assertTrue(self.alert(self.unpaired(5, 995), 0, sent)[0])  # an over-budget episode, alerted
        ok, state = self.alert(self.unpaired(2, 998), 1, sent)
        self.assertFalse(ok)
        self.assertEqual((state["last_counts"]["hook"], state["last_tolerated"]["hook"]), (2, True))  # raw count
        self.assertFalse(state["episode_alerted"]["hook"])
        # inside the rate limit, 300 new misses alone exceed the whole budget: a jump, sent at once
        self.assertTrue(self.alert(self.unpaired(300, 700), 2, sent)[0])
        self.assertIn("hook: 300 missing", sent[-1])
        self.assertIn("over budget (allowed 2", sent[-1])

    def test_hovering_over_the_budget_line_respects_the_rate_limit_and_stays_pending(self):
        sent = []
        self.assertTrue(self.alert(self.unpaired(3, 997), 0, sent)[0])
        self.assertFalse(self.alert(self.unpaired(2, 998), 1, sent)[0])  # tolerated
        hover = self.unpaired(2, 997) + [self.row(77)]  # one new id pushes it over again
        self.assertFalse(self.alert(hover, 2, sent)[0])  # rate limited, not an immediate re-alert
        self.assertFalse(self.alert(hover, 3, sent)[0])
        ok, state = self.alert(hover, 13, sent)  # the held episode alerts once the limit has passed
        self.assertTrue(ok)
        self.assertTrue(state["episode_alerted"]["hook"])
        self.assertFalse(self.alert(hover, 14, sent)[0])  # and only once
        self.assertEqual(len(sent), 2)

    def test_a_denominator_driven_crossing_alerts_without_new_ids(self):
        sent = []
        self.assertFalse(self.alert(self.unpaired(3, 1497), 0, sent)[0])  # 3 of 1500: allowed 3, tolerated
        self.assertTrue(self.alert(self.unpaired(3, 997), 1, sent)[0])  # allowed 2: over, first alert
        self.assertFalse(self.alert(self.unpaired(3, 1497), 2, sent)[0])  # tolerated again
        self.assertFalse(self.alert(self.unpaired(3, 997), 3, sent)[0])  # same ids, smaller denominator: limited
        ok, _ = self.alert(self.unpaired(3, 997), 14, sent)  # the episode was still owed its alert
        self.assertTrue(ok)
        self.assertIn("(0 new)", sent[-1])
        self.assertEqual(len(sent), 2)

    def test_a_state_file_from_before_episodes_does_not_realert(self):
        sent = []
        self.alert(self.unpaired(3, 997), 0, sent)
        state_path = self.tmp / "state" / "state.json"
        state = json.loads(state_path.read_text())
        state.pop("episode_alerted")
        state_path.write_text(json.dumps(state))
        self.assertFalse(self.alert(self.unpaired(3, 997), 13, sent)[0])
        self.assertEqual(len(sent), 1)


class HookRecordReaders(unittest.TestCase):
    """The real Sources readers of the CLI records, on tmp copies of the two layouts."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = mock.patch.dict("os.environ", {"ARTIFACT_PARITY_CLAUDE_PROJECTS": str(self.tmp / "projects"),
                                                  "ARTIFACT_PARITY_HERMES_PROFILES": str(self.tmp / "profiles")})
        self.env.start()
        self.addCleanup(self.env.stop)

    @staticmethod
    def user_result(call_id, content, is_error=None, summary=None, kind="user"):
        item = {"type": "tool_result", "tool_use_id": call_id, "content": content}
        if is_error is not None:
            item["is_error"] = is_error
        line = {"type": kind, "message": {"role": "user", "content": [item]}}
        if summary is not None:
            line["toolUseResult"] = summary
        return json.dumps(line)

    def test_claude_records_read_the_transcript_and_its_subagents(self):
        sid = "e5cd423d-2d5b-4458-910e-7028c60b4937"
        main = self.tmp / "projects" / "-home-x-repo" / f"{sid}.jsonl"
        sub = self.tmp / "projects" / "-home-x-repo" / sid / "subagents" / "workflows" / "wf_1" / "agent-a1.jsonl"
        sub.parent.mkdir(parents=True)
        main.write_text("\n".join([
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_ran"}]}}),
            self.user_result("toolu_ran", "The file /x has been updated successfully."),
            # an api-request-blob copy of a result is not the record
            self.user_result("toolu_blob", "boom", is_error=True, kind="api-request-blob"),
            self.user_result("toolu_twice", "The user doesn't want to proceed with this tool use.", True,
                             "User rejected tool use"),
            self.user_result("toolu_twice", [{"type": "text", "text": "updated"}]),  # resumed: it ran after all
            "not json {\"tool_result\" toolu_ran",
        ]) + "\n")
        sub.write_text(self.user_result("toolu_sub", "The user doesn't want to proceed with this tool use.", True,
                                        "User rejected tool use") + "\n")
        got = ap.Sources().claude_records(sid, {"toolu_ran", "toolu_blob", "toolu_twice", "toolu_sub", "toolu_none"})
        self.assertEqual(got, {"toolu_ran": {"is_error": False, "text": "The file /x has been updated successfully."},
                               "toolu_twice": {"is_error": False, "text": "updated"},
                               "toolu_sub": {"is_error": True, "text": "User rejected tool use"}})
        self.assertIsNone(ap.Sources().claude_records("ffffffff-0000-0000-0000-000000000000", {"x"}))
        self.assertIsNone(ap.Sources().claude_records("../../etc", {"x"}))  # never a path
        self.assertIsNone(ap.Sources().tool_records("codex", sid, {"x"}))

    def test_hermes_records_read_the_profile_state_db(self):
        db = self.tmp / "profiles" / "mdh-pm" / "state.db"
        db.parent.mkdir(parents=True)
        c = sqlite3.connect(db)
        c.execute("create table messages(id integer primary key, session_id text, role text, content text, "
                  "tool_call_id text, tool_name text)")
        rows = [("tool", '{"success": true, "diff": "--- a/x"}', "c_ran"),
                ("tool", '{"success": false, "error": "Could not find a match"}\n\n[Hint: stop retrying.]', "c_fail"),
                ("tool", '{"error": "Refusing to overwrite /x"}', "c_refused"),
                ("tool", "[patch] replace in /x (921 chars result) — full result: ~/.hermes/cache/pruned/p.txt", "c_pruned"),
                ("tool", '{"success": false, "error": "No edit was applied"}', "c_compacted"),
                ("tool", "[patch output demoted at compaction — 2,034 chars preserved in session history.]", "c_compacted"),
                ("assistant", '{"error": "not a tool row"}', "c_assistant")]
        c.executemany("insert into messages(role, content, tool_call_id) values (?,?,?)", rows)
        c.commit(); c.close()
        got = ap.Sources().hermes_records("mdh-pm", {"c_ran", "c_fail", "c_refused", "c_pruned", "c_compacted",
                                                     "c_assistant", "c_none"})
        self.assertEqual({k: v["is_error"] for k, v in got.items()},
                         {"c_ran": False, "c_fail": True, "c_refused": True, "c_compacted": True})
        self.assertIsNone(ap.Sources().hermes_records("no-such-pm", {"x"}))
        self.assertIsNone(ap.Sources().hermes_records("../mdh-pm", {"x"}))  # never a path

    def test_hermes_result_is_error(self):
        self.assertIs(ap.hermes_result_is_error('{"bytes_written": 283, "dirs_created": false}'), False)
        self.assertIs(ap.hermes_result_is_error('{"success": true, "error": null}'), False)
        self.assertIs(ap.hermes_result_is_error("Error executing tool 'patch': boom"), True)
        self.assertIs(ap.hermes_result_is_error("[Duplicate tool output — same content as a more recent call]"), None)
        self.assertIs(ap.hermes_result_is_error("plain output"), False)


class HookSqlShapes(unittest.TestCase):
    """The hook leg's SQL against the payload shapes recorded from Candystore on 2026-12-05."""

    def test_the_query_extracts_the_real_payload_shapes(self):
        sql = ap.hook_sql(NOW - dt.timedelta(hours=24), NOW - dt.timedelta(minutes=15))
        for expr in ("r.data->'arguments'->>'file_path'",  # claude Write/Edit/MultiEdit
                     "r.data->'arguments'->>'notebook_path'",  # claude NotebookEdit
                     "r.data->'payload'->'tool_input'->>'path'",  # hermes patch / write_file
                     "r.data->'payload'->>'profile'",  # hermes record store
                     "coalesce(r.data->>'invocation_id', '') as session",  # claude record store + pairing
                     "r.data->'payload'->'extra'->>'tool_call_id' = ''",  # nested hermes marker
                     f"r.time < {ap.sql_str(ap.HOOK_NESTED_CUTOFF.isoformat())}",  # only before the DW-56 deploy
                     "done.call_id = req.call_id and done.session = req.session"):
            self.assertIn(expr, sql)
        self.assertNotIn("patch_text", sql)  # no codex patch parsing: no codex apply_patch shape exists on the bus

    def test_the_nested_exclusion_ends_at_the_hermes_deploy(self):
        # Hermes a4a21828208 (DW-56) went live with the gateway restart; a nested-shaped row after it is a miss.
        self.assertEqual(ap.HOOK_NESTED_CUTOFF.tzinfo, dt.timezone.utc)
        self.assertGreater(ap.HOOK_NESTED_CUTOFF, dt.datetime(2026, 12, 5, 20, 5, tzinfo=dt.timezone.utc))
        self.assertLess(ap.HOOK_NESTED_CUTOFF, dt.datetime(2026, 12, 6, tzinfo=dt.timezone.utc))


def _postgres_reachable() -> bool:
    try:
        return bool(ap.Sources().psql_rows("select row_to_json(t) from (select 1 as n) t"))
    except Exception:  # noqa: BLE001 - any failure means the engine is not reachable here
        return False


@unittest.skipUnless(_postgres_reachable(), "candystore postgres not reachable")
class HookSqlOnPostgres(unittest.TestCase):
    """Runs hook_sql through the real postgres engine on literal rows: a CTE named `events` shadows the table, and
    the window is in 2001, so a shadow that failed would return no rows instead of live ones."""

    T0 = dt.datetime(2001, 1, 1, 12, 0, tzinfo=dt.timezone.utc)

    def at(self, minutes_ago):
        return (self.T0 - dt.timedelta(minutes=minutes_ago)).isoformat()

    def ev(self, n, minutes_ago, kind, cli, data):
        return (f"('00000000-0000-4000-8000-{n:012d}'::uuid, {ap.sql_str(self.at(minutes_ago))}::timestamptz, "
                f"{ap.sql_str('bloodbank.agent.tool.' + kind)}, {ap.sql_str(json.dumps({'cli': cli}))}::jsonb, "
                f"{ap.sql_str(json.dumps(data))}::jsonb)")

    @staticmethod
    def claude(tool, call_id, session, **args):
        return {"arguments": args, "tool_name": tool, "tool_call_id": call_id, "invocation_id": session,
                "working_directory": "/home/x/repo", "git_branch": "main", "turn_number": 79,
                "zellij_pane_id": 8, "zellij_session_name": "Workspace"}

    @staticmethod
    def hermes(tool, call_id, native_id, path):
        tool_input = {"path": path, "old_string": "a", "new_string": "b", "replace_all": False}
        return {"hook": "pre_tool_call", "tool_name": tool, "tool_call_id": call_id,
                "invocation_id": "20261205_114556_67a7ad", "working_directory": "/home/x/repo", "arguments": tool_input,
                "payload": {"cwd": "/home/x/repo", "profile": "mdh-pm", "tool_name": tool,
                            "session_id": "20261205_114556_67a7ad", "tool_input": tool_input,
                            "hook_event_name": "pre_tool_call",
                            "extra": {"task_id": "sa-0", "tool_call_id": native_id, "api_request_id": "",
                                      "telemetry_schema_version": "hermes.observer.v1"}}}

    @staticmethod
    def completed(call_id, session, tool="Edit"):
        return {"outcome": "success", "tool_name": tool, "tool_call_id": call_id, "invocation_id": session}

    def test_the_real_sql_pairs_extracts_and_flags_on_recorded_shapes(self):
        nested_id, late_id = "2b9ac90904a72f052976f55bc9807e6b", "9c1b6c2a4f3e8d7b0a1928374655aabb"
        events = [
            self.ev(1, 600, "requested", "claude", self.claude("Edit", "toolu_A", "S1", file_path="/x/a.kt")),
            self.ev(2, 599, "completed", "claude", self.completed("toolu_A", "S1")),
            self.ev(3, 590, "requested", "claude", self.claude("Write", "toolu_B", "S1", file_path="/x/b.py")),
            self.ev(4, 580, "requested", "claude", self.claude("NotebookEdit", "toolu_C", "S2", notebook_path="/x/n.ipynb")),
            self.ev(5, 579, "completed", "claude", self.completed("toolu_C", "S3")),  # same id, another session
            self.ev(6, 570, "requested", "hermes", self.hermes("patch", "call_D", "call_D", "/y/b.mjs")),
            self.ev(7, 569, "completed", "hermes", self.completed("call_D", "20261205_114556_67a7ad", "patch")),
            self.ev(8, 560, "requested", "hermes", self.hermes("write_file", nested_id, "", "/y/scratch/t.json")),
            self.ev(9, 550, "requested", "hermes", self.hermes("write_file", "0123456789abcdef0123456789abcdef",
                                                               "0123456789abcdef0123456789abcdef", "/y/c.txt")),
            self.ev(10, 540, "requested", "claude", self.claude("Bash", "toolu_E", "S1", command="ls")),  # not a write
            self.ev(11, 5, "requested", "claude", self.claude("Write", "toolu_F", "S1", file_path="/x/f")),  # in grace
            self.ev(12, 1600, "requested", "claude", self.claude("Write", "toolu_G", "S1", file_path="/x/g")),  # too old
            self.ev(13, 530, "requested", "claude", self.claude("Write", "", "S1", file_path="/x/h")),  # no call id
            # After the DW-56 deploy (the cutoff, 525 min ago here): an old-shape nested row is measured (a miss),
            # and a fixed hermes' nested call carries its own `<outer>#nested-<n>` id on both events and pairs.
            self.ev(14, 520, "requested", "hermes", self.hermes("write_file", late_id, "", "/y/scratch/u.json")),
            self.ev(15, 515, "requested", "hermes", self.hermes("write_file", "call_D#nested-1", "call_D#nested-1",
                                                                "/y/scratch/v.json")),
            self.ev(16, 514, "completed", "hermes", self.completed("call_D#nested-1", "20261205_114556_67a7ad",
                                                                   "write_file")),
        ]
        sql = ap.hook_sql(self.T0 - dt.timedelta(hours=24), self.T0 - dt.timedelta(minutes=15),
                          nested_cutoff=self.T0 - dt.timedelta(minutes=525))
        self.assertTrue(sql.startswith("with req as ("))
        shadowed = sql.replace("with req as (", "with events(id, time, type, actor, data) as (values "
                               + ", ".join(events) + "), req as (", 1)
        rows = {r["call_id"]: r for r in ap.Sources().psql_rows(shadowed)}
        self.assertEqual(set(rows), {"toolu_A", "toolu_B", "toolu_C", "call_D", nested_id,
                                     "0123456789abcdef0123456789abcdef", late_id, "call_D#nested-1"})
        pick = lambda r: (r["cli"], r["done"], r["target"], r["session"], r["profile"], r["nested"])  # noqa: E731
        self.assertEqual(pick(rows["toolu_A"]), ("claude", True, "/x/a.kt", "S1", None, False))
        self.assertEqual(pick(rows["toolu_B"]), ("claude", False, "/x/b.py", "S1", None, False))
        self.assertEqual(pick(rows["toolu_C"]), ("claude", False, "/x/n.ipynb", "S2", None, False))
        self.assertEqual(pick(rows["call_D"]), ("hermes", True, "/y/b.mjs", "20261205_114556_67a7ad", "mdh-pm", False))
        self.assertEqual(pick(rows[nested_id])[5], True)
        self.assertEqual(pick(rows["0123456789abcdef0123456789abcdef"])[5], False)  # a native id is never nested
        self.assertEqual(pick(rows[late_id])[1::4], (False, False))  # past the cutoff: measured, unpaired
        self.assertEqual(pick(rows["call_D#nested-1"]), ("hermes", True, "/y/scratch/v.json",
                                                         "20261205_114556_67a7ad", "mdh-pm", False))
        leg = ap.leg_hook(type("S", (ap.Sources,), {"psql_rows": lambda s, q: list(rows.values()),
                                                   "tool_records": lambda s, c, k, i: None})(),
                          self.T0, args(Path(tempfile.mkdtemp())))
        self.assertEqual((leg["expected"], leg["missing"], leg["detail"]["nested_unpairable"],
                          leg["detail"]["nested_measured"]), (7, 4, 1, 1))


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

    def test_an_abandoned_failed_row_is_final_so_it_is_no_longer_a_non_final_miss(self):
        """DW-22: the service gives an unrescued retryable failed row the terminal state `abandoned`
        (final = 1): parity counts it in the ledger states and no longer reports it as non-final."""
        reply = json.dumps({"data": {"error": {"code": "staged_blob_missing", "message": "x"}}})
        before, _ = self.leg(ledger=[self.row(1, "failed", 0, 600, reply=reply)])
        self.assertEqual([m["id"] for m in before["misses"]], [f"command-ledger:{uid(1)}"])
        after, _ = self.leg(ledger=[self.row(1, "abandoned", 1, 600, reply=reply)])
        self.assertEqual((after["status"], after["missing"]), ("ok", 0))
        self.assertEqual((after["detail"]["non_final"], after["detail"]["ledger_states"]), (0, {"abandoned": 1}))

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

    def test_a_refusal_the_caller_was_told_about_is_listed_but_is_no_miss(self):
        now = int(NOW.timestamp())
        rec = {"version": 1, "rejected_at": now - 3600, "error": {"code": "internal_link", "retryable": False}}
        for n, extra in ((8, {"answered": True}), (9, {"answered": False}), (10, {}), (11, {"answered": "yes"})):
            self.put_spool(f"{uid(n)}.json", {**rec, "command_id": uid(n), **extra}, rejected=True)
        leg, _ = self.leg(ledger=[self.row(1)], outbox=[(uid(5001), uid(1), "{}", zts(600), zts(599))], facts=[uid(5001)])
        self.assertEqual({m["id"] for m in leg["misses"]}, {f"command-rejected:{uid(n)}" for n in (9, 10, 11)})
        self.assertEqual(leg["detail"]["spool_rejected_answered"], {"internal_link": 1})
        self.assertEqual(leg["detail"]["spool_rejected"], 4)

    def test_an_acknowledged_refusal_is_reported_not_a_miss(self):
        now = int(NOW.timestamp())
        for n in (8, 9):
            self.put_spool(f"{uid(n)}.json", {"version": 1, "command_id": uid(n), "rejected_at": now - 3600,
                                              "error": {"code": "internal_link"}}, rejected=True)
        path = self.ack({"command_ledger": {}, "command_rejected": {uid(8): "shared again after the fix"}})
        leg = ap.leg_command(CommandSources(self.tmp), NOW, self.a(acknowledged=path))
        self.assertEqual([m["id"] for m in leg["misses"]], [f"command-rejected:{uid(9)}"])
        self.assertEqual(leg["detail"]["acknowledged_rejected"], {uid(8): "shared again after the fix"})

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
        common = ["--legs", "published", "--no-metrics", "--no-state", "--sidecar-db", str(self.tmp / "sidecar.sqlite3"),
                  "--service-db", str(self.tmp / "service.sqlite3"), "--cutover-file", str(write_cutover(self.tmp))]
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ap.main(common, src), 1)  # a direct write after the cutover
            self.assertEqual(ap.main(common + ["--soft-exit"], src), 0)
            future = ["--cutover-file", str(write_cutover(self.tmp, -60))]
            self.assertEqual(ap.main(common + future, src), 0)  # lock not yet in force -> clean


class StreakUpdate(unittest.TestCase):
    """update_streak on hand-built reports: start, advance, reset, blind legs."""

    T0 = NOW
    GAP = 100000  # the run-to-run gap tolerance; the blind-leg tests pass gap=6

    def rep(self, **per_leg):
        legs = {}
        for name in ap.ALL_LEGS:
            state = per_leg.get(name, "clean")
            legs[name] = {"status": "error" if state == "error" else "ok",
                          "missing": 3 if state in ("miss", "tolerated") else 0,
                          "tolerated": state == "tolerated",
                          "all_miss_ids": ["x:1", "x:2", "x:3"] if state in ("miss", "tolerated") else []}
        return {"legs": legs}

    def at(self, hours):
        return self.T0 + dt.timedelta(hours=hours)

    def step(self, streak, hours, gap=None, **per_leg):
        return ap.update_streak(streak, self.rep(**per_leg), self.at(hours), self.GAP if gap is None else gap)

    def test_a_clean_run_starts_every_leg_and_the_overall_streak(self):
        st = self.step(ap.empty_streak(), 0)
        self.assertTrue(all(st["legs"][n]["zero_since"] for n in ap.ALL_LEGS))
        self.assertEqual(ap.parse_ts(st["zero_since"]), self.T0)
        self.assertEqual(st["resets"], 0)

    def test_a_tolerated_leg_starts_and_advances_the_streak_and_over_budget_resets_it(self):
        st = self.step(ap.empty_streak(), 0, hook="tolerated")
        self.assertEqual(ap.parse_ts(st["zero_since"]), self.T0)
        st = self.step(st, 30, hook="tolerated")
        self.assertEqual((ap.parse_ts(st["zero_since"]), st["resets"]), (self.T0, 0))
        st = self.step(st, 40, hook="miss")  # the same raw count, now over budget
        self.assertIsNone(st["legs"]["hook"]["zero_since"])
        self.assertEqual((st["resets"], st["last_reset_legs"]), (1, ["hook"]))

    def test_it_advances_without_moving_the_start(self):
        st = self.step(ap.empty_streak(), 0)
        st = self.step(st, 30)
        self.assertEqual(ap.parse_ts(st["zero_since"]), self.T0)
        self.assertAlmostEqual(ap.streak_days(st["zero_since"], self.at(30)), 1.25)
        self.assertEqual(ap.parse_ts(st["last_full_run"]), self.at(30))

    def test_a_miss_resets_the_running_streak_once_and_records_it(self):
        st = self.step(ap.empty_streak(), 0)
        st = self.step(st, 77, hook="miss", command="miss")  # 3.2 days in
        self.assertIsNone(st["zero_since"])
        self.assertEqual((st["resets"], st["last_reset_streak_days"], st["last_reset_legs"]), (1, 3.21, ["hook", "command"]))
        self.assertEqual(ap.parse_ts(st["last_reset_at"]), self.at(77))
        self.assertEqual(ap.parse_ts(st["legs"]["published"]["zero_since"]), self.T0)  # clean legs keep their own streak
        st = self.step(st, 78, hook="miss")  # still broken: no second reset
        self.assertEqual(st["resets"], 1)

    def test_the_overall_streak_restarts_at_the_latest_leg_start(self):
        st = self.step(ap.empty_streak(), 0)
        st = self.step(st, 10, hook="miss")
        st = self.step(st, 20)  # hook is clean again from hour 20
        self.assertEqual(ap.parse_ts(st["zero_since"]), self.at(20))
        self.assertEqual(ap.parse_ts(st["legs"]["published"]["zero_since"]), self.T0)

    def test_a_miss_before_any_streak_is_not_a_reset(self):
        st = self.step(ap.empty_streak(), 0, hook="miss")
        self.assertEqual((st["zero_since"], st["resets"]), (None, 0))
        self.assertIsNone(st["legs"]["hook"]["zero_since"])
        self.assertIsNotNone(st["legs"]["command"]["zero_since"])

    def test_an_unreadable_leg_is_unchanged_inside_the_gap_and_cleared_beyond_it(self):
        st = self.step(ap.empty_streak(), 0)
        st = self.step(st, 5, gap=6, hook="error")  # last_ok was hour 0: 5h < 6h
        self.assertIsNotNone(st["legs"]["hook"]["zero_since"])
        self.assertIsNotNone(st["zero_since"])
        st = self.step(st, 7, gap=6, hook="error")  # 7h blind
        self.assertIsNone(st["legs"]["hook"]["zero_since"])
        self.assertEqual((st["resets"], st["last_reset_legs"]), (1, ["hook"]))

    def test_an_error_leg_with_no_last_ok_never_starts(self):
        st = self.step(ap.empty_streak(), 0, hook="error")
        self.assertIsNone(st["legs"]["hook"]["zero_since"])
        self.assertIsNone(st["zero_since"])

    def test_an_unparseable_leg_start_is_replaced_by_a_clean_run(self):
        st = self.step(ap.empty_streak(), 0)
        st["legs"]["hook"]["zero_since"] = "not-a-time"  # hand-edited or corrupt field
        st = self.step(st, 2)
        self.assertEqual(ap.parse_ts(st["legs"]["hook"]["zero_since"]), self.at(2))
        self.assertEqual(ap.parse_ts(st["zero_since"]), self.at(2))

    def test_error_then_recovery_inside_the_gap_keeps_the_streak(self):
        st = self.step(ap.empty_streak(), 0)
        st = self.step(st, 3, gap=6, hook="error")
        st = self.step(st, 6, gap=6)
        self.assertEqual(ap.parse_ts(st["zero_since"]), self.T0)
        self.assertEqual(st["resets"], 0)

    def test_load_streak_tolerates_a_missing_or_bad_file(self):
        tmp = Path(tempfile.mkdtemp())
        self.assertEqual(ap.load_streak(tmp / "none.json"), ap.empty_streak())

    def test_an_unreadable_state_file_is_an_empty_streak_that_counts_as_a_reset(self):
        tmp = Path(tempfile.mkdtemp())
        missing = ap.load_streak(tmp / "none.json", NOW)
        self.assertEqual((missing["resets"], missing["last_reset_legs"]), (0, []))  # first ever run: not a reset
        for name, body in (("bad.json", "{nope"), ("list.json", "[]"), ("empty.json", ""), ("str.json", '"x"')):
            (tmp / name).write_text(body)
            got = ap.load_streak(tmp / name, NOW)
            self.assertEqual((got["resets"], got["reset_alerted"], got["last_reset_legs"]), (1, 0, ["state-unreadable"]), name)
            self.assertEqual(ap.parse_ts(got["last_reset_at"]), NOW)
            self.assertIsNone(got["zero_since"])
        (tmp / "dir.json").mkdir()  # exists, cannot be read as a file
        self.assertEqual(ap.load_streak(tmp / "dir.json", NOW)["last_reset_legs"], ["state-unreadable"])
        # hand-edited counters are coerced, not trusted
        (tmp / "odd.json").write_text(json.dumps({"resets": "7", "reset_alerted": None, "legs": {"hook": 5}}))
        odd = ap.load_streak(tmp / "odd.json", NOW)
        self.assertEqual((odd["resets"], odd["reset_alerted"]), (0, 0))
        self.assertIsNone(odd["legs"]["hook"]["zero_since"])
        self.assertEqual(ap.safe_int(True), 0)
        self.assertEqual(ap.safe_int(-3), 0)
        self.assertEqual(ap.safe_int(4), 4)

    def test_a_gap_between_full_runs_clears_every_leg_and_counts_as_a_reset(self):
        st = self.step(ap.empty_streak(), 0)
        st = self.step(st, 10)  # inside a 12h tolerance: kept
        self.assertEqual((ap.parse_ts(st["zero_since"]), st["resets"]), (self.T0, 0))
        st = self.step(st, 40, gap=12)  # nothing ran for 30h, then every leg reads clean
        self.assertEqual(st["resets"], 1)
        self.assertEqual(st["last_reset_legs"], ["gap"])
        self.assertEqual(st["last_reset_streak_days"], round(10 / 24, 2))
        self.assertEqual(ap.parse_ts(st["zero_since"]), self.at(40))  # a new streak starts now, not at hour 0
        self.assertTrue(all(ap.parse_ts(st["legs"][n]["zero_since"]) == self.at(40) for n in ap.ALL_LEGS))
        again = self.step(st, 41, gap=12)
        self.assertEqual(again["resets"], 1)  # the new streak runs on

    def test_a_gap_with_no_running_streak_is_not_a_reset_and_the_gap_ends_a_blind_leg_too(self):
        st = self.step(ap.empty_streak(), 0, hook="miss")
        st = self.step(st, 50, gap=12, hook="miss")
        self.assertEqual(st["resets"], 0)
        st = self.step(ap.empty_streak(), 0)
        st = self.step(st, 50, gap=12, hook="error")  # gap AND blind: still one reset, still "gap"
        self.assertEqual((st["resets"], st["last_reset_legs"], st["zero_since"]), (1, ["gap"], None))

    def test_a_gap_reset_is_alerted_with_its_own_wording(self):
        sent = []
        with mock.patch.object(ap, "send_ntfy", lambda t, m: sent.append((t, m)) or True):
            st = self.step(ap.empty_streak(), 0)
            st = self.step(st, 40, gap=12)
            ap.apply_reset_alert(st, {"legs": {}})
            unreadable = ap.unreadable_streak(NOW)
            ap.apply_reset_alert(unreadable, {"legs": {}})
        self.assertIn("gap", sent[0][1])
        self.assertIn("unknown", sent[1][1])
        self.assertIn("unreadable", sent[1][1])

    def test_the_last_full_run_timestamp_is_exported_only_when_set(self):
        self.assertNotIn("artifact_parity_last_full_run_timestamp_seconds", ap.render_metrics({"legs": {}}, NOW))
        st = self.step(ap.empty_streak(), 0)
        text = ap.render_metrics({"legs": {}}, NOW, st)
        self.assertIn(f"artifact_parity_last_full_run_timestamp_seconds {int(self.T0.timestamp())}\n", text)

    def test_metrics_export_the_streak_and_default_to_zero(self):
        rep = {"legs": {}}
        zero = ap.render_metrics(rep, NOW)
        self.assertIn("artifact_parity_zero_streak_days 0.0", zero)
        self.assertIn('artifact_parity_leg_zero_streak_days{leg="command"} 0.0', zero)
        self.assertIn("# TYPE artifact_parity_zero_streak_resets_total counter", zero)
        self.assertIn("artifact_parity_zero_streak_resets_total 0", zero)
        st = self.step(ap.empty_streak(), 0)
        st = self.step(st, 6, hook="miss")
        st = self.step(st, 8)
        text = ap.render_metrics(rep, self.at(32), st)
        self.assertIn("artifact_parity_zero_streak_days 1.0", text)  # restarted at hour 8, now hour 32
        self.assertIn('artifact_parity_leg_zero_streak_days{leg="published"} 1.3333', text)
        self.assertIn("artifact_parity_zero_streak_resets_total 1", text)
        for line in text.splitlines():  # labels are leg names only
            if line.startswith("artifact_parity_leg_zero_streak_days{"):
                self.assertRegex(line, r'^artifact_parity_leg_zero_streak_days\{leg="[a-z_]+"\} ')


class StreakMain(unittest.TestCase):
    """main(): the streak is written by full runs only, exported, and a reset pages exactly once."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cutover = write_cutover(self.tmp)
        self.spool = self.tmp / "spool"
        self.sent = []
        self.ok = True
        ntfy = mock.patch.object(ap, "send_ntfy", lambda title, msg: self.sent.append((title, msg)) or self.ok)
        ntfy.start()
        self.addCleanup(ntfy.stop)
        self.clock = NOW
        clock = mock.patch.object(ap, "now_utc", lambda: self.clock)
        clock.start()
        self.addCleanup(clock.stop)

    def run_main(self, extra=(), mc=None, legs=None):
        src = FakeSources(self.tmp, mc=mc)
        argv = ["--state-dir", str(self.tmp / "state"), "--metrics-file", str(self.tmp / "m.prom"),
                "--sidecar-db", str(self.tmp / "sidecar.sqlite3"), "--vault-db", str(self.tmp / "vault.sqlite3"),
                "--service-db", str(self.tmp / "service.sqlite3"), "--cutover-file", str(self.cutover),
                "--command-spool", str(self.spool), "--soft-exit", "--streak-max-gap-hours", "1000000", *extra]
        if legs:
            argv += ["--legs", legs]
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            return ap.main(argv, src)

    def streak(self):
        return json.loads((self.tmp / "state" / "streak.json").read_text())

    DIRECT = [{"key": "p/2026-12-04/x/index.html", "mtime": iso(900), "size": 1}]

    def test_a_full_run_writes_the_streak_and_the_metrics(self):
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(ap.parse_ts(self.streak()["zero_since"]), NOW)
        self.clock = NOW + dt.timedelta(days=2)
        self.run_main()
        text = (self.tmp / "m.prom").read_text()
        self.assertIn("artifact_parity_zero_streak_days 2.0", text)
        for name in ap.ALL_LEGS:
            self.assertIn(f'artifact_parity_leg_zero_streak_days{{leg="{name}"}} 2.0', text)
        self.assertIn("artifact_parity_zero_streak_resets_total 0", text)

    def test_a_partial_run_leaves_the_state_alone_and_exports_it(self):
        self.run_main()
        before = (self.tmp / "state" / "streak.json").read_text()
        self.clock = NOW + dt.timedelta(days=1)
        self.run_main(legs="published", mc=self.DIRECT)  # would reset a full run
        self.assertEqual((self.tmp / "state" / "streak.json").read_text(), before)
        self.assertIn("artifact_parity_zero_streak_days 1.0", (self.tmp / "m.prom").read_text())

    def test_a_partial_alert_run_leaves_the_state_alone_even_when_it_is_corrupt(self):
        self.run_main(extra=["--alert"])
        path = self.tmp / "state" / "streak.json"
        path.write_text("{truncated")
        self.clock = NOW + dt.timedelta(hours=1)
        self.run_main(extra=["--alert"], legs="published")
        self.assertEqual(path.read_text(), "{truncated")
        self.assertEqual([t for t, _ in self.sent if "reset" in t], [])  # the next full run owns the reset

    def test_no_state_means_no_streak_file_and_zero_metrics(self):
        self.run_main(extra=["--no-state"])
        self.assertFalse((self.tmp / "state" / "streak.json").exists())
        self.assertIn("artifact_parity_zero_streak_days 0.0", (self.tmp / "m.prom").read_text())

    def test_a_reset_sends_one_ntfy_and_a_failed_one_retries(self):
        self.run_main(extra=["--alert"])
        self.assertEqual(self.sent, [])
        self.clock = NOW + dt.timedelta(days=3, hours=5)
        self.ok = False
        self.run_main(extra=["--alert"], mc=self.DIRECT)  # a direct write resets the streak; ntfy fails
        self.assertEqual(self.streak()["resets"], 1)
        self.assertEqual(self.streak()["reset_alerted"], 0)
        self.assertTrue(any(t == "artifact-parity: zero streak reset" for t, _ in self.sent))
        self.ok = True
        self.sent.clear()
        self.clock += dt.timedelta(hours=1)
        self.run_main(extra=["--alert"], mc=self.DIRECT)  # retried
        reset = [(t, m) for t, m in self.sent if t == "artifact-parity: zero streak reset"]
        self.assertEqual(len(reset), 1)
        self.assertIn("3.21 clean days", reset[0][1])
        self.assertIn("published", reset[0][1])
        self.assertEqual(self.streak()["reset_alerted"], 1)
        self.sent.clear()
        self.clock += dt.timedelta(hours=1)
        self.run_main(extra=["--alert"], mc=self.DIRECT)  # nothing new
        self.assertFalse([1 for t, _ in self.sent if t == "artifact-parity: zero streak reset"])

    def test_a_corrupt_streak_file_fires_the_reset_ntfy_and_the_counter_once(self):
        self.run_main(extra=["--alert"])
        (self.tmp / "state" / "streak.json").write_text("{truncated")
        self.clock += dt.timedelta(hours=1)
        self.run_main(extra=["--alert"])
        resets = [m for t, m in self.sent if t == "artifact-parity: zero streak reset"]
        self.assertEqual(len(resets), 1)
        self.assertIn("state-unreadable", resets[0])
        self.assertEqual((self.streak()["resets"], self.streak()["reset_alerted"]), (1, 1))
        self.assertIn("artifact_parity_zero_streak_resets_total 1", (self.tmp / "m.prom").read_text())
        self.assertIn("artifact_parity_last_full_run_timestamp_seconds", (self.tmp / "m.prom").read_text())
        self.sent.clear()
        self.clock += dt.timedelta(hours=1)
        self.run_main(extra=["--alert"])
        self.assertEqual([t for t, _ in self.sent if "reset" in t], [])  # not again

    def test_a_missing_streak_file_is_a_first_run_not_a_reset(self):
        self.run_main(extra=["--alert"])
        self.assertEqual((self.streak()["resets"], self.sent), (0, []))

    def test_without_alert_no_reset_ntfy_is_sent(self):
        self.run_main()
        self.clock += dt.timedelta(days=1)
        self.run_main(mc=self.DIRECT)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.streak()["resets"], 1)


class RealSourceGuards(unittest.TestCase):
    """The real Sources class against stub binaries: the canary, the psql timeout and the run lock."""

    def stub(self, body: str) -> str:
        path = Path(tempfile.mkdtemp()) / "stub"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return str(path)

    def test_an_empty_projects_or_share_listing_is_a_source_error_not_a_clean_audit(self):
        quiet = self.stub("exit 0\n")  # what mc does for an alias it does not know with --json --recursive
        with mock.patch.dict("os.environ", {"ARTIFACT_PARITY_MC": quiet}):
            for bucket in ("projects", "share"):
                with self.assertRaisesRegex(ap.SourceError, "listed no objects"):
                    ap.Sources().mc_list(bucket)

    def test_a_listing_with_objects_passes_the_canary(self):
        line = json.dumps({"type": "file", "key": "p/2026-12-04/x/index.html", "lastModified": iso(5), "size": 1})
        mc = self.stub(f"echo '{line}'\n")
        with mock.patch.dict("os.environ", {"ARTIFACT_PARITY_MC": mc}):
            self.assertEqual([r["key"] for r in ap.Sources().mc_list("projects")], ["p/2026-12-04/x/index.html"])

    def test_the_empty_video_list_is_a_source_error(self):
        py = self.stub("echo '{\"ok\": true, \"videos\": []}'\n")
        with mock.patch.dict("os.environ", {"ARTIFACT_PARITY_VIDEO_PYTHON": py, "ARTIFACT_PARITY_VIDEO_PY": "x"}):
            with self.assertRaisesRegex(ap.SourceError, "listed no videos"):
                ap.Sources().r2_videos()

    def test_a_vacuous_published_leg_is_an_error_leg_and_starts_no_streak(self):
        class Quiet(FakeSources):
            def mc_list(self, bucket):
                raise ap.SourceError(f"mc ls {bucket} listed no objects (alias 'x' missing or bucket unreadable?)")
        tmp = Path(tempfile.mkdtemp())
        write_cutover(tmp)
        leg = ap.leg_published(Quiet(tmp), NOW, args(tmp))
        self.assertEqual(leg["status"], "error")
        report = {"legs": {n: dict(ap.new_leg(n), status="ok") for n in ap.ALL_LEGS}}
        report["legs"]["published"] = leg
        streak = ap.update_streak(ap.load_streak(tmp / "s.json", NOW), report, NOW, 6)
        self.assertIsNone(streak["legs"]["published"]["zero_since"])
        self.assertIsNone(streak["zero_since"])

    def test_psql_gets_a_server_side_statement_timeout_under_the_client_one(self):
        seen = {}

        def fake_run(argv, **kw):
            seen.update(argv=argv, kw=kw)
            return mock.Mock(returncode=0, stdout='{"a": 1}\n', stderr="")
        with mock.patch.dict("os.environ", {"ARTIFACT_PARITY_PSQL": "docker exec -i pg psql -U u -d d"}), \
                mock.patch.object(ap.subprocess, "run", fake_run), mock.patch.object(ap.shutil, "which", lambda n: "/x/" + n):
            self.assertEqual(ap.Sources().psql_rows("select 1"), [{"a": 1}])
        self.assertEqual(seen["argv"][:5], ["docker", "exec", "-e", "PGOPTIONS=-c statement_timeout=170000", "-i"])
        self.assertLess(ap.PSQL_STATEMENT_TIMEOUT_MS / 1000, ap.PSQL_TIMEOUT_S)
        self.assertEqual(seen["kw"]["timeout"], ap.PSQL_TIMEOUT_S)
        seen.clear()
        with mock.patch.dict("os.environ", {"ARTIFACT_PARITY_PSQL": "psql -d d"}), \
                mock.patch.object(ap.subprocess, "run", fake_run):
            ap.Sources().psql_rows("select 1")
        self.assertEqual(seen["kw"]["env"]["PGOPTIONS"], "-c statement_timeout=170000")

    def test_the_hook_query_joins_completed_ids_once_instead_of_a_correlated_exists(self):
        captured = []

        class Spy(FakeSources):
            def psql_rows(self, sql):
                captured.append(sql)
                return []
        tmp = Path(tempfile.mkdtemp())
        ap.leg_hook(Spy(tmp), NOW, args(tmp))
        sql = captured[0]
        self.assertIn("materialized", sql)
        self.assertNotIn("exists", sql.lower())
        self.assertNotIn("@>", sql)
        self.assertIn("left join done", sql)

    def test_two_runs_cannot_hold_the_state_lock_at_once(self):
        tmp = Path(tempfile.mkdtemp())
        with ap.run_lock(tmp) as first:
            self.assertTrue(first)
            with ap.run_lock(tmp) as second:
                self.assertFalse(second)
        with ap.run_lock(tmp) as again:
            self.assertTrue(again)  # released

    def test_a_busy_run_does_nothing_and_exits_busy_or_zero_with_soft_exit(self):
        tmp = Path(tempfile.mkdtemp())
        common = ["--state-dir", str(tmp / "state"), "--metrics-file", str(tmp / "m.prom"), "--legs", "command"]
        calls = []
        with mock.patch.object(ap, "run", lambda a, src=None: calls.append(a) or 0):
            with ap.run_lock(tmp / "state"):
                self.assertEqual(ap.main(common), ap.EXIT_BUSY)
                self.assertEqual(ap.main(common + ["--soft-exit"]), 0)
                self.assertEqual(calls, [])
                self.assertEqual(ap.main(common + ["--no-state"]), 0)  # writes nothing shared: not serialized
            self.assertEqual(len(calls), 1)
            self.assertEqual(ap.main(common), 0)  # released
            self.assertEqual(len(calls), 2)

if __name__ == "__main__":
    unittest.main()
