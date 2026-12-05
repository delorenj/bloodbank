"""Tests for the explicit history backfill of artifact-vault-projector (story 4.3).

No NATS, no network, no Candystore: facts are in memory or a JSONL file, the
fetcher is the fake from test_published, the Candystore reader gets a fake
`run`. Run:

    cd services/artifact-vault-projector && python3 -m pytest -q -p no:cacheprovider .
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import subprocess
import unittest
import unittest.mock
import uuid

import backfill
import fact_history
import main as pm
from test_published import BASE, PAGE, FakeFetcher, PublishedBase, make_fact, sha

NOTE_DIR = ("Projects", "Bloodbank")


def timed(fact: dict, when: str) -> dict:
    """The fact as Candystore recorded it: the envelope `time` is the publish time."""
    fact["time"] = when
    fact["data"]["origin"]["published_at"] = when
    return fact


def fact_at(minute: int, files=None, **kw) -> dict:
    when = f"2026-12-04T16:{minute:02d}:00Z"
    return timed(make_fact(files if files is not None else PAGE, published_at=when, **kw), when)


def serve(fetcher: FakeFetcher, fact: dict, files: dict[str, bytes]) -> None:
    for path, blob in files.items():
        fetcher.put(fact, path, blob)


class BackfillBase(PublishedBase):
    def make(self, facts, fetcher, **kw):
        proj = self.projector(fetcher)
        self.fetcher = fetcher
        return proj, lambda **over: backfill.Backfill(proj, facts, **{**kw, **over})

    def snapshot(self, proj) -> dict:
        vault = {rel: (self.vault / rel).read_bytes() for rel in self.tree()}
        holds = [tuple(r) for r in proj.state._db.execute(
            "SELECT hold_id, kind, event_id, resolution FROM holds ORDER BY hold_id")]
        rows = [tuple(r) for r in proj.state._db.execute(
            "SELECT event_id, vault_path FROM projections ORDER BY event_id")]
        return {"vault": vault, "holds": holds, "rows": rows}


class DryRunAndApplyTests(BackfillBase):
    def scenario(self):
        a = fact_at(1, {"index.html": b"<h1>a</h1>", "s.css": b"a{}"}, name="page-a")
        b = fact_at(2, {"index.html": b"<h1>b</h1>", "s.css": b"b{}"}, name="page-b")
        video = fact_at(3, name="a-video", host="r2-video", kind="video")
        unmapped = fact_at(4, name="lost-page", slug="nowhere")
        done = fact_at(5, {"index.html": b"done"}, name="already-there")
        fetcher = FakeFetcher()
        serve(fetcher, a, {"index.html": b"<h1>a</h1>", "s.css": b"a{}"})
        serve(fetcher, b, {"index.html": b"<h1>b</h1>", "s.css": b"b{}"})
        serve(fetcher, done, {"index.html": b"done"})
        proj, job = self.make([a, b, video, unmapped, done], fetcher)
        self.assertEqual(proj.handle(done)["kind"], "projected")
        return proj, job, (a, b, video, unmapped, done)

    def test_dry_run_counts_and_writes_nothing(self):
        proj, job, _facts = self.scenario()
        before, calls = self.snapshot(proj), len(self.fetcher.calls)
        report = job().plan()
        self.assertEqual(report["facts"], 5)
        self.assertEqual(report["already_projected"], 1)
        self.assertEqual(report["to_project"]["fetch"], 2)
        self.assertEqual(report["to_project"]["pointer"], 1)
        self.assertEqual(report["to_project"]["files"], 2 * 3 + 1)  # two pages: 2 files + note each; the video: a note
        self.assertEqual(report["to_project"]["bytes"], 2 * (len(b"<h1>a</h1>") + len(b"a{}")))
        self.assertEqual(report["would_hold"], {"unmapped": 1})
        self.assertEqual(report["would_deadletter"], {})
        self.assertEqual(self.snapshot(proj), before)  # no vault file, no hold, no row
        self.assertEqual(len(self.fetcher.calls), calls)  # no fetch

    def test_apply_projects_folders_notes_and_the_hold(self):
        proj, job, (a, b, video, unmapped, _done) = self.scenario()
        report = job().run()
        run = report["run"]
        self.assertEqual(run["processed"], 4)
        self.assertEqual(run["results"], {"projected": 3, "held": 1})
        self.assertEqual(run["hold_kinds"], {"unmapped": 1})
        self.assertEqual(run["files"], 2 * 3 + 1)
        self.assertIsNone(run["stopped_by"])
        self.assertEqual(run["remaining"], 0)
        root = self.vault.joinpath(*NOTE_DIR, "2026-12-04")
        for name, body in (("page-a", b"<h1>a</h1>"), ("page-b", b"<h1>b</h1>")):
            self.assertEqual((root / name / "index.html").read_bytes(), body)
            self.assertTrue((root / f"{name}.md").exists())
        self.assertTrue((root / "a-video.md").exists())
        [hold] = proj.state.holds()
        self.assertEqual((hold["kind"], hold["event_id"]), ("unmapped", unmapped["id"]))

    def test_rerun_after_completion_processes_nothing_and_writes_nothing(self):
        proj, job, _facts = self.scenario()
        job().run()
        before = self.snapshot(proj)
        calls = len(self.fetcher.calls)
        second = job().run()
        self.assertEqual(second["run"]["processed"], 0)
        self.assertEqual(second["run"]["remaining"], 0)
        self.assertEqual(second["dry_run"]["held"], 1)  # the unmapped hold belongs to --resolve
        self.assertEqual(second["dry_run"]["already_projected"], 3 + 1)
        self.assertEqual(self.snapshot(proj), before)  # byte-identical vault tree and holds table
        self.assertEqual(len(self.fetcher.calls), calls)

    def test_a_per_fact_error_is_counted_and_the_run_continues(self):
        a = fact_at(1, name="page-a")
        b = fact_at(2, name="page-b")
        fetcher = FakeFetcher()
        fetcher.put(a, "index.html", pm.FetchError("GET failed: TimeoutError", permanent=False))
        fetcher.put(a, "assets/style.css", PAGE["assets/style.css"])
        serve(fetcher, b, PAGE)
        proj, job = self.make([a, b], fetcher)
        run = job().run()["run"]
        self.assertEqual(run["results"], {"error": 1, "projected": 1})
        self.assertEqual(run["remaining"], 0)
        # nothing recorded for the failed one, so the next run retries it
        self.assertEqual(job().plan()["to_project"]["fetch"], 1)

    def test_a_crash_in_one_fact_does_not_stop_the_run(self):
        a, b = fact_at(1, name="page-a"), fact_at(2, name="page-b")
        fetcher = FakeFetcher()
        serve(fetcher, a, PAGE)
        serve(fetcher, b, PAGE)
        proj, job = self.make([a, b], fetcher)
        real = proj.handle

        def flaky(env):
            if env["id"] == a["id"]:
                raise RuntimeError("boom")
            return real(env)

        with unittest.mock.patch.object(proj, "handle", flaky):
            run = job().run()["run"]
        self.assertEqual(run["results"], {"error": 1, "projected": 1})

    def test_only_published_facts_reach_handle(self):
        a = fact_at(1, name="page-a")
        created = {"id": "c1", "type": pm.ARTIFACT_TYPE}
        fetcher = FakeFetcher()
        serve(fetcher, a, PAGE)
        proj, job = self.make([a, created], fetcher)
        report = job().run()
        self.assertEqual(report["dry_run"]["foreign_type"], 1)
        self.assertEqual(report["run"]["results"], {"projected": 1})


class SupersededTests(BackfillBase):
    def test_only_the_newer_fact_of_one_artifact_is_fetched_and_projected(self):
        old_files, new_files = {"index.html": b"<h1>v1</h1>"}, {"index.html": b"<h1>v2 longer</h1>"}
        old = fact_at(1, old_files, name="same")
        new = fact_at(9, new_files, name="same")
        self.assertEqual(old["data"]["artifact"]["artifact_id"], new["data"]["artifact"]["artifact_id"])
        self.assertNotEqual(old["id"], new["id"])
        fetcher = FakeFetcher()
        serve(fetcher, new, new_files)  # storage only holds the newest bytes
        proj, job = self.make([new, old], fetcher)  # source order does not matter: fact time does
        report = job().run()
        self.assertEqual(report["dry_run"]["superseded"], 1)
        self.assertEqual(report["run"]["results"], {"projected": 1})
        self.assertEqual(len(fetcher.calls), 1)
        [row] = self.rows(proj)
        self.assertEqual(row["event_id"], new["id"])
        self.assertEqual(proj.state.holds(), [])
        self.assertEqual((self.folder.parent / "same" / "index.html").read_bytes(), new_files["index.html"])

    def test_newest_per_artifact_orders_by_time_drops_repeated_ids_and_is_stable(self):
        a1, a2 = fact_at(1, name="a"), fact_at(7, {"index.html": b"2"}, name="a")
        b1 = fact_at(3, name="b")
        newest, superseded = fact_history.newest_per_artifact([a2, a1, b1, dict(b1)])
        self.assertEqual([e["id"] for e in newest], [b1["id"], a2["id"]])  # oldest first
        self.assertEqual([e["id"] for e in superseded], [a1["id"]])
        twin = dict(a1, id=str(uuid.uuid4()))  # same time and artifact: the later one in the source wins
        newest, _ = fact_history.newest_per_artifact([a1, twin])
        self.assertEqual([e["id"] for e in newest], [twin["id"]])
        idless = [{"type": pm.PUBLISHED_TYPE, "data": {"n": i}} for i in range(2)]  # no id, no artifact_id
        newest, superseded = fact_history.newest_per_artifact(idless)
        self.assertEqual((len(newest), superseded), (2, []))
        no_time = fact_at(1, name="c")
        del no_time["time"]  # falls back to origin.published_at
        self.assertEqual(len(fact_history.newest_per_artifact([no_time])[0]), 1)


class CapAndRateTests(BackfillBase):
    THREE = {"index.html": b"i", "a.css": b"a", "b.js": b"b"}

    def three_facts(self, count=3):
        facts = [fact_at(i + 1, self.THREE, name=f"page-{i}") for i in range(count)]
        fetcher = FakeFetcher()
        for fact in facts:
            serve(fetcher, fact, self.THREE)
        return facts, fetcher

    def test_file_cap_stops_before_the_fact_that_would_exceed_it_and_the_next_run_continues(self):
        facts, fetcher = self.three_facts()
        proj, job = self.make(facts, fetcher, max_files=5, rate=1000)
        first = job().run()["run"]
        self.assertEqual((first["processed"], first["files"]), (1, 4))  # 3 files + the note
        self.assertEqual((first["stopped_by"], first["remaining"]), ("max-files", 2))
        second = job().run()["run"]
        self.assertEqual((second["processed"], second["stopped_by"], second["remaining"]), (1, "max-files", 1))
        third = job().run()["run"]
        self.assertEqual((third["processed"], third["stopped_by"], third["remaining"]), (1, None, 0))
        self.assertEqual(len(self.rows(proj)), 3)

    def test_an_oversized_first_fact_runs_alone(self):
        nine = {f"f{i}.txt": bytes([65 + i]) for i in range(9)}
        big = fact_at(1, nine, name="big")
        small = fact_at(2, {"index.html": b"s"}, name="small")
        fetcher = FakeFetcher()
        serve(fetcher, big, nine)
        serve(fetcher, small, {"index.html": b"s"})
        proj, job = self.make([big, small], fetcher, max_files=5, rate=1000)
        run = job().run()["run"]
        self.assertEqual((run["processed"], run["files"], run["stopped_by"], run["remaining"]), (1, 10, "max-files", 1))
        self.assertEqual([r["event_id"] for r in self.rows(proj)], [big["id"]])

    def test_byte_cap_stops_after_the_first_fact(self):
        facts, fetcher = self.three_facts(2)
        proj, job = self.make(facts, fetcher, max_bytes=5, rate=1000)  # each fact is 3 bytes: 3 + 3 > 5
        run = job().run()["run"]
        self.assertEqual((run["processed"], run["bytes"], run["stopped_by"], run["remaining"]), (1, 3, "max-bytes", 1))

    def test_held_and_deadlettered_facts_cost_nothing_against_the_caps(self):
        lost = [fact_at(i + 1, name=f"lost-{i}", slug="nowhere") for i in range(3)]
        real = fact_at(9, self.THREE, name="real")
        fetcher = FakeFetcher()
        serve(fetcher, real, self.THREE)
        proj, job = self.make([*lost, real], fetcher, max_files=4, rate=1000)
        run = job().run()["run"]
        self.assertEqual((run["processed"], run["results"], run["stopped_by"]), (4, {"held": 3, "projected": 1}, None))

    def test_rate_limit_never_outpaces_planned_files_per_second(self):
        facts = [fact_at(i + 1, name=f"vid-{i}", host="r2-video", kind="video") for i in range(3)]

        class Clock:
            t = 0.0
            sleeps: list[float] = []

            def now(self):
                return self.t

            def sleep(self, seconds):
                self.sleeps.append(seconds)
                self.t += seconds

        clock = Clock()
        proj, job = self.make(facts, FakeFetcher(), rate=1.0, clock=clock.now, sleep=clock.sleep)
        starts = []
        real = proj.handle

        def timed_handle(env):
            starts.append(clock.now())
            return real(env)

        with unittest.mock.patch.object(proj, "handle", timed_handle):
            run = job().run()["run"]
        self.assertEqual(run["processed"], 3)
        self.assertEqual(starts, [0.0, 1.0, 2.0])  # one planned file per fact, one per second
        self.assertEqual(clock.sleeps, [1.0, 1.0])  # no sleep before the first fact or after the last


class MalformedAndHoldTests(BackfillBase):
    def old_formula_share(self):
        fact = timed(make_fact(PAGE, host="minio-share", name="legacy-share"), "2026-12-04T16:01:00Z")
        fact["data"]["artifact"]["artifact_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, "old-formula"))
        return fact

    def test_a_malformed_fact_is_deadlettered_once_and_a_rerun_skips_it(self):
        fact = self.old_formula_share()
        proj, job = self.make([fact], FakeFetcher())
        self.assertEqual(job().plan()["would_deadletter"], {"malformed": 1})
        run = job().run()["run"]
        self.assertEqual((run["results"], run["hold_kinds"]), ({"deadletter": 1}, {"malformed": 1}))
        [hold] = proj.state.holds()
        self.assertEqual((hold["kind"], hold["event_id"]), ("malformed", fact["id"]))
        before = self.snapshot(proj)
        again = job().run()
        self.assertEqual(again["run"]["processed"], 0)
        self.assertEqual(again["dry_run"]["held"], 1)
        self.assertEqual(self.snapshot(proj), before)

    def test_an_unresolved_hold_is_not_a_candidate_but_a_resolved_one_is(self):
        fact = fact_at(1, name="page-a", slug="nowhere")
        fetcher = FakeFetcher()
        serve(fetcher, fact, PAGE)
        proj, job = self.make([fact], fetcher)
        job().run()
        self.assertEqual(job().plan()["held"], 1)
        [hold] = proj.state.holds()
        proj.state.resolve_hold(hold["hold_id"], {"by": "test"})
        self.assertEqual(job().plan()["would_hold"], {"unmapped": 1})

    def test_prepare_published_without_record_holds_decides_the_same_and_writes_no_hold(self):
        proj = self.projector(FakeFetcher())
        unmapped = fact_at(1, name="p", slug="nowhere")
        malformed = self.old_formula_share()
        unsafe = fact_at(2, name=".hidden")
        for fact, kind in ((unmapped, "unmapped"), (malformed, "malformed"), (unsafe, "unsafe-path")):
            result, plan = proj.prepare_published(fact, record_holds=False)
            self.assertIsNone(plan)
            self.assertEqual(result["hold_kind"], kind)
            self.assertIn("dry run", result["detail"])
            self.assertEqual(proj.state.holds(), [])
        (self.vault / "Projects" / "Bloodbank").rmdir()
        result, _ = proj.prepare_published(fact_at(3, name="q"), record_holds=False)
        self.assertEqual(result["hold_kind"], "missing-target")
        self.assertEqual(proj.state.holds(), [])
        # and the recording path is unchanged
        result, _ = proj.prepare_published(unmapped)
        self.assertNotIn("dry run", result["detail"])
        self.assertEqual(len(proj.state.holds()), 1)


class FactSourceTests(unittest.TestCase):
    def fake_run(self, stdout="", rc=0, stderr=""):
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, rc, stdout, stderr)

        return run, calls

    def test_candystore_reader_is_one_select_on_the_published_type(self):
        good = json.dumps(fact_at(1, name="a"))
        run, calls = self.fake_run(stdout=f"{good}\nnot json at all\n\n[1, 2]\n{good}\n")
        facts, unreadable = fact_history.read_candystore(["psql", "-U", "x"], run=run)
        self.assertEqual((len(facts), unreadable), (2, 2))  # the non-JSON line and the non-object are unreadable
        [(argv, _kw)] = calls
        self.assertEqual(argv[:3], ["psql", "-U", "x"])
        self.assertIn("-At", argv)
        self.assertEqual(argv[argv.index("-v") + 1], "ON_ERROR_STOP=1")
        sql = argv[argv.index("-c") + 1]
        self.assertEqual(sql.lower().split()[0], "select")
        self.assertIn("'bloodbank.project.artifact.published'", sql)
        for forbidden in ("insert", "update", "delete", "drop", ";"):
            self.assertNotIn(forbidden, sql.lower())

    def test_the_prefix_comes_from_the_environment_with_a_docker_default(self):
        run, calls = self.fake_run()
        with unittest.mock.patch.dict(os.environ, {fact_history.PSQL_ENV: "ssh box psql -d c"}):
            fact_history.read_candystore(run=run)
        self.assertEqual(calls[0][0][:4], ["ssh", "box", "psql", "-d"])
        env = {k: v for k, v in os.environ.items() if k != fact_history.PSQL_ENV}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            self.assertIn("candystore-postgres", fact_history.psql_prefix_from_env())

    def test_a_failing_source_is_an_error_never_an_empty_history(self):
        run, _ = self.fake_run(rc=3, stderr="connection refused")
        with self.assertRaises(fact_history.FactSourceError):
            fact_history.read_candystore(["psql"], run=run)

        def boom(*_a, **_k):
            raise FileNotFoundError("docker")

        with self.assertRaises(fact_history.FactSourceError):
            fact_history.read_candystore(["docker"], run=boom)

    def test_jsonl_reader_counts_unreadable_lines(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "facts.jsonl")
            with open(path, "w") as handle:
                handle.write(json.dumps(fact_at(1, name="a")) + "\n{broken\n\n" + json.dumps(fact_at(2, name="b")) + "\n")
            facts, unreadable = fact_history.read_jsonl(path)
            self.assertEqual((len(facts), unreadable), (2, 1))
            with self.assertRaises(fact_history.FactSourceError):
                fact_history.read_jsonl(os.path.join(tmp, "missing.jsonl"))

    def test_unreadable_lines_show_in_the_dry_run(self):
        proj_report = backfill.Backfill(unittest.mock.MagicMock(), [], unreadable=3)
        proj_report.projector.state.held_event_ids.return_value = set()
        self.assertEqual(proj_report.plan()["unreadable"], 3)


class CliTests(BackfillBase):
    def setUp(self):
        super().setUp()
        self.facts = [
            fact_at(1, name="page-a"),
            fact_at(2, name="a-video", host="r2-video", kind="video"),
            fact_at(3, name="shared", host="minio-share", share_token_sha256=sha(b"super-secret-token")),
            fact_at(4, name="lost", slug="nowhere"),
        ]
        self.facts_file = self.tmp / "facts.jsonl"
        self.facts_file.write_text("\n".join(json.dumps(f) for f in self.facts) + "\nnot json\n")
        self.mapping_file = self.tmp / "mapping.json"
        self.mapping_file.write_text(json.dumps(self.mapping))
        (self.vault / "Projects" / "Bloodbank").mkdir(parents=True)
        self.fetcher = FakeFetcher()
        serve(self.fetcher, self.facts[0], PAGE)

    def args(self, **kw):
        base = dict(
            status=False, plan=False, holds=False, all=False, once=False, hold_resolve_map=None, hold_retry=False,
            mapping=str(self.mapping_file), vault_root=str(self.vault), backfill=True, facts_file=str(self.facts_file),
            apply=False, max_files=500, max_bytes=256 * 1024 * 1024, rate=1000.0,
        )
        base.update(kw)
        return argparse.Namespace(**base)

    def call(self, **kw) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        env = {"ARTIFACT_VAULT_STATE_DB": str(self.tmp / "state.sqlite3")}
        with unittest.mock.patch.dict(os.environ, env), \
                unittest.mock.patch.object(pm, "UrllibFetcher", lambda *_a, **_k: self.fetcher), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = asyncio.run(pm.amain(self.args(**kw)))
        return rc, out.getvalue(), err.getvalue()

    def test_dry_run_then_apply_then_a_rerun_that_writes_nothing(self):
        rc, out, _ = self.call()
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertFalse(report["applied"])
        self.assertEqual(report["dry_run"]["unreadable"], 1)
        self.assertEqual(report["dry_run"]["to_project"], {"fetch": 1, "pointer": 2, "files": 5,
                                                          "bytes": sum(len(b) for b in PAGE.values())})
        self.assertEqual(report["dry_run"]["would_hold"], {"unmapped": 1})
        self.assertEqual(self.tree(), [])  # nothing written
        self.assertEqual(self.fetcher.calls, [])

        rc, out, _ = self.call(apply=True)
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertTrue(report["applied"])
        self.assertEqual(report["dry_run"]["to_project"]["fetch"], 1)  # the same counts come first
        self.assertEqual(report["run"]["results"], {"projected": 3, "held": 1})
        landed = self.tree()
        self.assertEqual(len(landed), 2 + 3)  # one page (2 files + note), a video note, a share note
        with pm.ProjectorState(self.tmp / "state.sqlite3") as st:
            self.assertEqual(st.counts(), {"bloodbank": 3})
            self.assertEqual([h["kind"] for h in st.holds()], ["unmapped"])

        calls = len(self.fetcher.calls)
        rc, out, _ = self.call(apply=True)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["run"]["processed"], 0)
        self.assertEqual(self.tree(), landed)
        self.assertEqual(len(self.fetcher.calls), calls)

    def test_output_and_vault_carry_no_share_secret(self):
        _, out, err = self.call(apply=True)
        for text in (out, err, *(p.read_text() for p in (self.vault / rel for rel in self.tree()) if p.suffix == ".md")):
            self.assertNotIn("super-secret-token", text)
            self.assertNotIn(sha(b"super-secret-token"), text)
            self.assertIsNone(pm._SHARE_URL_RE.search(text))

    def test_a_missing_facts_file_and_bad_caps_exit_2(self):
        rc, _out, err = self.call(facts_file=str(self.tmp / "nope.jsonl"))
        self.assertEqual(rc, 2)
        self.assertIn("source error", err)
        for bad in ({"max_files": 0}, {"max_bytes": 0}, {"rate": 0}, {"rate": float("nan")}, {"rate": float("inf")}):
            self.assertEqual(self.call(**bad)[0], 2)
        self.assertEqual(self.tree(), [])

    def test_a_failing_candystore_exits_2(self):
        def refuse(*_a, **_k):
            raise fact_history.FactSourceError("candystore query exited 1")

        with unittest.mock.patch.object(fact_history, "read_candystore", refuse):
            rc, _out, err = self.call(facts_file=None)
        self.assertEqual(rc, 2)
        self.assertIn("candystore", err)

    def test_the_parser_defaults(self):
        args = None

        def capture(ns):
            nonlocal args
            args = ns
            return 0

        with unittest.mock.patch("sys.argv", ["main.py", "--backfill"]), \
                unittest.mock.patch.object(pm, "amain", lambda a: a), \
                unittest.mock.patch.object(pm.asyncio, "run", capture):
            pm.main()
        self.assertTrue(args.backfill and not args.apply)
        self.assertEqual((args.max_files, args.max_bytes, args.rate), (500, 256 * 1024 * 1024, 10.0))
        self.assertIsNone(args.facts_file)


if __name__ == "__main__":
    unittest.main()
