"""Epic 4 gate fixes: one budget for every re-projection path, the default landing,
hold-retry of unsafe-path holds, `--move-folder --no-remap`, and the small pure helpers.

    cd services/artifact-vault-projector && python3 -m pytest -q -p no:cacheprovider .
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import unittest
import unittest.mock

import backfill
import main as pm
from test_published import PAGE, FakeFetcher, PublishedBase, make_fact, sha


class Clock:
    def __init__(self):
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


class BudgetTests(unittest.TestCase):
    def test_first_item_always_goes_then_the_caps_stop_the_run(self):
        b = backfill.Budget(max_files=5, max_bytes=100, rate=1000.0)
        self.assertTrue(b.admit(3, 10))
        b.charge(3, 10)
        self.assertFalse(b.admit(3, 10))
        self.assertEqual(b.stopped_by, "max-files")
        b2 = backfill.Budget(max_files=100, max_bytes=100, rate=1000.0)
        b2.charge(1, 90)
        self.assertFalse(b2.admit(1, 20))
        self.assertEqual(b2.stopped_by, "max-bytes")
        self.assertTrue(backfill.Budget(max_files=1, max_bytes=1).admit(50, 50))  # progress is guaranteed

    def test_pacing_never_outpaces_the_rate(self):
        clock = Clock()
        b = backfill.Budget(rate=2.0, clock=clock.now, sleep=clock.sleep)
        b.pace(2)
        self.assertEqual(clock.sleeps, [])  # the first goes at once
        b.charge(2, 0)
        b.pace(2)
        self.assertEqual(clock.sleeps, [1.0])  # 2 files at 2/s
        b.charge(2, 0)
        b.pace(0)
        self.assertEqual(clock.sleeps, [1.0])  # an item with no files costs nothing


class HelperTests(unittest.TestCase):
    def test_strip_editor_frontmatter(self):
        strip = pm.strip_editor_frontmatter
        self.assertEqual(strip(b"---\npipeline-status: new\n---\n# hi\n"), b"# hi\n")
        self.assertEqual(strip(b"---\ntitle: x\npipeline-status: new\n---\nbody"), b"---\ntitle: x\n---\nbody")
        self.assertIsNone(strip(b"# hi\n"))

    def test_untouched_since_written(self):
        original = b"# notes\n"
        sha_ = sha(original)
        self.assertTrue(pm.untouched_since_written(original, sha_, "notes.md"))
        self.assertTrue(pm.untouched_since_written(b"---\npipeline-status: new\n---\n" + original, sha_, "notes.md"))
        self.assertFalse(pm.untouched_since_written(b"changed", sha_, "notes.md"))
        self.assertFalse(pm.untouched_since_written(b"---\npipeline-status: new\n---\n" + original, sha_, "notes.html"))

    def test_load_default_landing(self):
        import tempfile
        d = tempfile.mkdtemp()
        f = os.path.join(d, "m.json")
        self.assertEqual(pm.load_default_landing(None), "Inbox/Artifacts")
        self.assertEqual(pm.load_default_landing(f), "Inbox/Artifacts")  # no file
        open(f, "w").write(json.dumps({"$default": "Waiting/Room/", "a": "Projects/A"}))
        self.assertEqual(pm.load_default_landing(f), "Waiting/Room")
        open(f, "w").write(json.dumps({"$default": "../escape"}))
        self.assertEqual(pm.load_default_landing(f), "Inbox/Artifacts")


class ReprojectBudgetTests(PublishedBase):
    def held_facts(self, n: int, slug="newproj"):
        facts = [make_fact({"index.html": f"<h1>{i}</h1>".encode(), "a.txt": b"a"}, slug=slug, name=f"page-{i}")
                 for i in range(n)]
        fetcher = FakeFetcher()
        for fact in facts:
            fetcher.put(fact, "index.html", f"<h1>{facts.index(fact)}</h1>".encode())
            fetcher.put(fact, "a.txt", b"a")
        proj = self.projector(fetcher, mapping={"bloodbank": "Projects/Bloodbank"})
        for fact in facts:
            self.assertEqual(proj.handle(fact)["hold_kind"], "unmapped")
        proj.writer.mapping[slug] = "Projects/New"
        (self.vault / "Projects" / "New").mkdir(parents=True)
        return proj

    def test_reproject_iter_stops_at_the_file_cap_and_leaves_the_rest_held(self):
        proj = self.held_facts(4)
        budget = backfill.Budget(max_files=6, max_bytes=10**9, rate=10**6)  # a fact is 3 planned files
        results = list(proj.reproject_iter("newproj", {"t": 1}, budget))
        self.assertEqual(len(results), 2)
        self.assertEqual(budget.stopped_by, "max-files")
        self.assertEqual(len(proj.state.holds()), 2)
        again = list(proj.reproject_iter("newproj", {"t": 2}, backfill.Budget(rate=10**6)))
        self.assertEqual(len(again), 2)
        self.assertEqual(proj.state.holds(), [])

    def test_reproject_iter_obeys_the_byte_cap_and_the_pacer(self):
        proj = self.held_facts(3)
        self.assertEqual(len(list(proj.reproject_iter("newproj", {}, backfill.Budget(max_bytes=5, rate=10**6)))), 1)
        clock = Clock()
        budget = backfill.Budget(rate=3.0, clock=clock.now, sleep=clock.sleep)
        self.assertEqual(len(list(proj.reproject_iter("newproj", {}, budget))), 2)
        self.assertEqual(clock.sleeps, [1.0])  # the second fact waits for the first's 3 planned files

    def test_reproject_aiter_obeys_the_same_budget(self):
        proj = self.held_facts(3)

        async def go():
            budget = backfill.Budget(max_files=3, rate=10**6)
            return [r async for r in proj.reproject_aiter("newproj", {}, budget)], budget
        results, budget = asyncio.run(go())
        self.assertEqual(len(results), 1)
        self.assertEqual(budget.stopped_by, "max-files")
        self.assertEqual(len(proj.state.holds()), 2)

    def test_runtime_reproject_stops_and_schedules_the_next_pass(self):
        proj = self.held_facts(3)
        rt = pm.Runtime(proj, resolve_mode="off")
        env = {"ARTIFACT_VAULT_REPROJECT_MAX_FILES": "3", "ARTIFACT_VAULT_REPROJECT_RATE": "1000000"}

        async def go():
            with unittest.mock.patch.dict(os.environ, env), \
                    unittest.mock.patch.object(rt, "_schedule_continuation") as cont:
                counts = await rt._reproject("newproj", {})
                return counts, cont
        counts, cont = asyncio.run(go())
        self.assertEqual(counts["projected"], 1)
        cont.assert_called_once_with("newproj")
        self.assertEqual(len(proj.state.holds()), 2)

    def test_hold_resolve_map_and_resolve_apply_and_hold_retry_share_the_cli_budget(self):
        args = argparse.Namespace(max_files=7, max_bytes=11, rate=2.5)
        b = pm.cli_budget(args)
        self.assertEqual((b.max_files, b.max_bytes, b.rate), (7, 11, 2.5))
        self.assertEqual(pm.cli_budget(argparse.Namespace()).max_files, backfill.DEFAULT_MAX_FILES)

    def test_planned_cost_counts_what_the_vault_will_hold(self):
        proj = self.projector(FakeFetcher())
        fact = make_fact({"index.html": b"abc", ".memlog.md": b"zz", "a/b.txt": b"12345"})
        self.assertEqual(proj.planned_cost(fact), (3, 8))  # two files and the note; the hidden one is not copied
        only_hidden = make_fact({".memlog.md": b"zz"})
        self.assertEqual(proj.planned_cost(only_hidden), (1, 0))
        pointer = make_fact(PAGE, host="r2-video")
        self.assertEqual(proj.planned_cost(pointer), (1, 0))


class HoldRetryCliTests(PublishedBase):
    def run_cli(self, fetcher, **kw):
        mapping_file = self.tmp / "mapping.json"
        mapping_file.write_text(json.dumps(self.mapping))
        args = argparse.Namespace(
            status=False, plan=False, holds=False, all=False, once=False, hold_resolve_map=None,
            hold_retry=True, mapping=str(mapping_file), vault_root=str(self.vault), **kw,
        )
        out = io.StringIO()
        env = {"ARTIFACT_VAULT_STATE_DB": str(self.tmp / "state.sqlite3")}
        with unittest.mock.patch.dict(os.environ, env), \
                unittest.mock.patch.object(pm, "UrllibFetcher", lambda *_a, **_k: fetcher), \
                contextlib.redirect_stdout(out):
            rc = asyncio.run(pm.amain(args))
        self.assertEqual(rc, 0)
        return json.loads(out.getvalue())

    def seed_unsafe_path_holds(self, n):
        facts = []
        fetcher = FakeFetcher()
        proj = self.projector(fetcher)
        for i in range(n):
            files = {"index.html": f"<h1>{i}</h1>".encode(), ".memlog.md": b"log"}
            fact = make_fact(files, name=f"page-{i}")
            for path, blob in files.items():
                fetcher.put(fact, path, blob)
            # what the sink did before the per-file skip: the whole fact dead-lettered
            proj.state.add_hold(kind="unsafe-path", reason="unsafe or empty path in the fact: '.memlog.md'",
                                event_id=fact["id"], envelope=fact)
            facts.append(fact)
        proj.state.close()
        return fetcher, facts

    def test_hold_retry_projects_unsafe_path_holds_under_the_current_rules(self):
        fetcher, facts = self.seed_unsafe_path_holds(2)
        report = self.run_cli(fetcher)
        self.assertEqual(len(report["retried"]), 2)
        self.assertTrue(all(r["kind"] == "projected" for r in report["retried"]))
        with pm.ProjectorState(self.tmp / "state.sqlite3") as st:
            self.assertEqual(st.holds(), [])
        self.assertTrue((self.vault / "Projects" / "Bloodbank" / "2026-12-04" / "page-0" / "index.html").exists())
        self.assertFalse((self.vault / "Projects" / "Bloodbank" / "2026-12-04" / "page-0" / ".memlog.md").exists())

    def test_hold_retry_spends_the_backfill_budget(self):
        fetcher, facts = self.seed_unsafe_path_holds(3)
        report = self.run_cli(fetcher, max_files=4, max_bytes=10**9, rate=10**6)  # a fact is 2 planned files
        self.assertEqual(len(report["retried"]), 2)
        self.assertEqual(report["budget"]["stopped_by"], "max-files")
        with pm.ProjectorState(self.tmp / "state.sqlite3") as st:
            self.assertEqual(len(st.holds()), 1)
        report = self.run_cli(fetcher, max_files=4, max_bytes=10**9, rate=10**6)
        self.assertEqual(len(report["retried"]), 1)
        with pm.ProjectorState(self.tmp / "state.sqlite3") as st:
            self.assertEqual(st.holds(), [])


class DefaultLandingTests(PublishedBase):
    def setUp(self):
        super().setUp()
        self.mapping_file = self.tmp / "mapping.json"
        self.mapping_file.write_text(json.dumps({"bloodbank": "Projects/Bloodbank", "$comment": "keep"}))

    def projector_with_mapping_file(self, fetcher):
        proj = self.projector(fetcher)
        proj.mapping_path = self.mapping_file
        proj.default_landing = pm.load_default_landing(str(self.mapping_file))
        return proj

    def unmapped(self, slug="tmp", name="probe-page"):
        fact = make_fact(PAGE, slug=slug, name=name)
        fetcher = FakeFetcher(fact, PAGE)
        proj = self.projector_with_mapping_file(fetcher)
        self.assertEqual(proj.handle(fact)["hold_kind"], "unmapped")
        return proj, fact

    def test_an_unplaceable_slug_lands_in_its_own_inbox_folder(self):
        proj, fact = self.unmapped("tmp")
        out = proj.resolve("tmp", registry={}, apply=True, use_jev=False)
        self.assertEqual((out["action"], out["target"], out["decider"]), ("create", "Inbox/Artifacts/tmp", "default-landing"))
        self.assertTrue(out["outcome"]["applied"])
        self.assertEqual(json.loads(self.mapping_file.read_text())["tmp"], "Inbox/Artifacts/tmp")
        self.assertTrue((self.vault / "Inbox/Artifacts/tmp/2026-12-04/probe-page/index.html").exists())
        self.assertEqual(proj.state.holds(), [])
        last = proj.state.last_resolution("tmp")
        self.assertEqual(last["decider"], "default-landing")  # a recorded resolution --move-folder can carry

    def test_the_mapping_default_key_moves_the_landing_root(self):
        self.mapping_file.write_text(json.dumps({"bloodbank": "Projects/Bloodbank", "$default": "Waiting/Room"}))
        proj, fact = self.unmapped("page")
        out = proj.resolve("page", registry={}, apply=True, use_jev=False)
        self.assertEqual(out["target"], "Waiting/Room/page")
        self.assertTrue((self.vault / "Waiting/Room/page/2026-12-04/probe-page.md").exists())

    def test_a_hold_that_was_only_an_outage_is_asked_again_with_backoff(self):
        proj, fact = self.unmapped("newproj")
        registry = {"newproj": {"slug": "newproj", "name": "newproj"}}
        down = pm.resolver.Decision("newproj", "unmapped", "hold", None, None, "none", "no usable answer",
                                    [], "fp", {"error": "TimeoutError: timed out"})
        rt = pm.Runtime(proj, resolve_mode="auto")

        async def go(times):
            delays = []
            loop = asyncio.get_running_loop()
            with unittest.mock.patch.object(pm.resolver, "fetch_registry", return_value=registry), \
                    unittest.mock.patch.object(proj, "decide", return_value=down), \
                    unittest.mock.patch.object(loop, "call_later",
                                               side_effect=lambda d, f, *a, **k: delays.append(d)), \
                    unittest.mock.patch.dict(os.environ, {"ARTIFACT_VAULT_RESOLVE_RETRIES": "3"}):
                for _ in range(times):
                    await rt._resolve("newproj")
            return delays
        self.assertEqual([d for d in asyncio.run(go(5)) if d >= 900], [900, 1800, 3600])
        self.assertEqual(len(proj.state.holds()), 1)

    def test_a_real_hold_is_not_retried(self):
        proj, fact = self.unmapped("newproj")
        held = pm.resolver.Decision("newproj", "unmapped", "hold", None, 0.9, "jev", "Jev chose to hold",
                                    [], "fp", {"choice": "hold"}, waiting_on=["other"])
        rt = pm.Runtime(proj, resolve_mode="auto")

        async def go():
            with unittest.mock.patch.object(pm.resolver, "fetch_registry", return_value={}), \
                    unittest.mock.patch.object(proj, "decide", return_value=held), \
                    unittest.mock.patch.object(rt, "_schedule_transient_retry") as retry:
                await rt._resolve("newproj")
                return retry
        asyncio.run(go()).assert_not_called()

    def test_no_landing_while_the_registry_is_down(self):
        proj, fact = self.unmapped("tmp")
        decision = proj.decide("tmp", "unmapped", registry=None, use_jev=False)
        self.assertIsNone(proj.default_landing_decision(decision, registry=None))
        out = proj.resolve("tmp", registry=None, apply=True, use_jev=False)
        self.assertEqual(out["action"], "hold")
        self.assertEqual(len(proj.state.holds()), 1)

    def test_no_landing_while_a_registered_relative_has_no_folder(self):
        proj, fact = self.unmapped("phonograph")
        registry = {"phonograph": {"slug": "phonograph", "name": "Phonograph", "renamed_from": [{"project_id": "milkshake"}]},
                    "milkshake": {"slug": "milkshake", "name": "Milkshake"}}
        out = proj.resolve("phonograph", registry=registry, apply=True, use_jev=False)
        self.assertEqual(out["action"], "hold")
        self.assertEqual(out["waiting_on"], ["milkshake"])

    def test_an_unregistered_former_id_does_not_hold_a_slug_forever(self):
        proj, fact = self.unmapped("phonograph")
        registry = {"phonograph": {"slug": "phonograph", "name": "Phonograph", "renamed_from": [{"project_id": "dubplate"}]}}
        out = proj.resolve("phonograph", registry=registry, apply=True, use_jev=False)
        self.assertEqual(out["target"], "Inbox/Artifacts/phonograph")
        self.assertEqual(proj.state.holds(), [])

    def test_landing_folders_are_not_evidence_for_other_slugs(self):
        proj, fact = self.unmapped("tmp")
        proj.resolve("tmp", registry={}, apply=True, use_jev=False)
        decision = proj.decide("tmp2", "unmapped", registry={}, use_jev=False)
        self.assertFalse(any(c["target"].startswith("Inbox/") for c in decision.candidates))

    def test_move_folder_no_remap_moves_the_batch_and_keeps_the_slug_landing(self):
        proj, fact = self.unmapped("tmp")
        proj.resolve("tmp", registry={}, apply=True, use_jev=False)
        (self.vault / "Projects" / "Gruvato").mkdir(parents=True)
        report = proj.move_folder("Inbox/Artifacts/tmp", "Projects/Gruvato", remap=False)
        self.assertEqual(report["remapped"], [])
        self.assertTrue((self.vault / "Projects/Gruvato/2026-12-04/probe-page/index.html").exists())
        self.assertEqual(json.loads(self.mapping_file.read_text())["tmp"], "Inbox/Artifacts/tmp")
        self.assertTrue((self.vault / "Inbox/Artifacts/tmp").is_dir())  # the slug still lands here
        self.assertEqual(proj.state._db.execute("SELECT COUNT(*) FROM vault_files WHERE vault_path LIKE '%Gruvato%'").fetchone()[0], 2)

    def test_move_folder_with_remap_carries_the_slug(self):
        proj, fact = self.unmapped("tmp")
        proj.resolve("tmp", registry={}, apply=True, use_jev=False)
        (self.vault / "Projects" / "Gruvato").mkdir(parents=True)
        report = proj.move_folder("Inbox/Artifacts/tmp", "Projects/Gruvato")
        self.assertEqual(report["remapped"], ["tmp"])
        self.assertEqual(json.loads(self.mapping_file.read_text())["tmp"], "Projects/Gruvato")


if __name__ == "__main__":
    unittest.main()
