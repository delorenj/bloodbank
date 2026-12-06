"""DW-37: files the sink wrote before ownership rows existed are adopted from the recorded facts, a -<sha8>
sibling collapses into the primary, a folder two artifacts share is split, and a republish self-heals.

    cd services/artifact-vault-projector && python3 -m pytest -q -p no:cacheprovider test_adopt.py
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
from pathlib import Path

import adopt
import fact_history
import main as pm
from test_published import PAGE, FakeFetcher, PublishedBase, make_fact, sha

V1 = b"<h1>version one</h1>"
V2 = b"<h1>version two</h1>"
V3 = b"<h1>version three</h1>"
DATA1, DATA2 = b'{"n": 1}', b'{"n": 2}'


def files_of(index: bytes, data: bytes = DATA1) -> dict[str, bytes]:
    return {"index.html": index, "dashboard.json": data}


class Rig(PublishedBase):
    FOLDER_NAME = "launch-dashboard"

    @property
    def folder(self) -> Path:
        return self.vault / "Projects" / "Bloodbank" / "2026-12-04" / self.FOLDER_NAME

    def project(self, proj, fetcher, files, **kw):
        fact = make_fact(files, **kw)
        for path, blob in files.items():
            fetcher.put(fact, path, blob)
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected", result)
        return fact

    def forget_ownership(self, proj):
        """The state of every folder written before the epic 4 gate: files on disk, no vault_files row."""
        proj.state._db.execute("DELETE FROM vault_files")
        proj.state._db.commit()

    def names(self, folder=None):
        return sorted(p.name for p in (folder or self.folder).iterdir())

    def owned(self, proj) -> dict[str, str]:
        return {os.path.relpath(r["vault_path"], self.folder.parent): r["sha256"]
                for r in proj.state._db.execute("SELECT * FROM vault_files")}


class LaunchDashboardSequenceTests(Rig):
    """The live state of Projects/TowerOfLostThings/2026-11-18/launch-dashboard: a pre-gate primary, then hourly
    republishes that each wrote a NEW sibling and removed the previous one, so the primary stayed stale."""

    def setUp(self):
        super().setUp()
        self.fetcher = FakeFetcher()
        self.proj = self.projector(self.fetcher)
        self.f1 = self.project(self.proj, self.fetcher, files_of(V1, DATA1), name="launch-dashboard")
        self.forget_ownership(self.proj)  # f1 is the pre-gate write

    def republish(self, index, data, at):
        return self.project(self.proj, self.fetcher, files_of(index, data), name="launch-dashboard", published_at=at)

    def test_without_adoption_every_republish_writes_a_sibling_and_the_primary_stays_stale(self):
        """The bug, pinned: the claim 'the first republish takes a sibling, then is owned and replaced in
        place' was false."""
        self.republish(V2, DATA2, "2026-12-04T17:00:00Z")
        self.republish(V3, DATA2, "2026-12-04T18:00:00Z")
        self.assertEqual((self.folder / "index.html").read_bytes(), V1)  # stale
        self.assertEqual(self.names(), ["dashboard-" + sha(DATA2)[:8] + ".json", "dashboard.json",
                                        "index-" + sha(V3)[:8] + ".html", "index.html"])

    def test_adoption_dry_run_changes_nothing_and_says_what_it_would_do(self):
        self.republish(V2, DATA2, "2026-12-04T17:00:00Z")
        self.republish(V3, DATA2, "2026-12-04T18:00:00Z")
        before = (self.names(), self.owned(self.proj))
        report = adopt.Adoption(self.proj, [self.f1, make_fact(files_of(V2, DATA2), name="launch-dashboard",
                                                               published_at="2026-12-04T17:00:00Z"),
                                            make_fact(files_of(V3, DATA2), name="launch-dashboard",
                                                      published_at="2026-12-04T18:00:00Z")]).run()
        self.assertFalse(report["applied"])
        self.assertEqual(report["collapsed"], 2)  # index.html and dashboard.json
        self.assertEqual((self.names(), self.owned(self.proj)), before)

    def test_adoption_collapses_the_folder_to_current_owned_primaries(self):
        facts = [self.f1,
                 self.republish(V2, DATA2, "2026-12-04T17:00:00Z"),
                 self.republish(V3, DATA2, "2026-12-04T18:00:00Z")]
        report = adopt.Adoption(self.proj, facts, apply=True).run()
        self.assertEqual(report["collapsed"], 2, report)
        self.assertEqual(self.names(), ["dashboard.json", "index.html"])
        self.assertEqual((self.folder / "index.html").read_bytes(), V3)
        self.assertEqual((self.folder / "dashboard.json").read_bytes(), DATA2)
        self.assertEqual(self.owned(self.proj), {"launch-dashboard/index.html": sha(V3),
                                                 "launch-dashboard/dashboard.json": sha(DATA2)})
        # a second run finds nothing to do
        again = adopt.Adoption(self.proj, facts, apply=True).run()
        self.assertEqual((again["collapsed"], again["adopted"], again["dropped_siblings"]), (0, 0, 0))
        # and the next republish replaces in place: no sibling any more
        self.republish(b"<h1>four</h1>", DATA2, "2026-12-04T19:00:00Z")
        self.assertEqual(self.names(), ["dashboard.json", "index.html"])
        self.assertEqual((self.folder / "index.html").read_bytes(), b"<h1>four</h1>")

    def test_a_hand_edited_primary_is_never_replaced(self):
        facts = [self.f1, self.republish(V2, DATA2, "2026-12-04T17:00:00Z")]
        (self.folder / "index.html").write_bytes(b"my own words")
        report = adopt.Adoption(self.proj, facts, apply=True).run()
        self.assertEqual((self.folder / "index.html").read_bytes(), b"my own words")
        self.assertEqual((self.folder / f"index-{sha(V2)[:8]}.html").read_bytes(), V2)  # the sibling stays, owned
        self.assertIn(f"{self.folder.relative_to(self.vault)}/index.html", report["unmatched"])
        self.assertEqual(self.owned(self.proj)[f"launch-dashboard/index-{sha(V2)[:8]}.html"], sha(V2))

    def test_a_primary_equal_to_an_older_revision_with_no_newer_copy_is_adopted_in_place(self):
        facts = [self.f1]
        report = adopt.Adoption(self.proj, facts, apply=True).run()
        self.assertEqual(report["adopted"], 2)
        self.assertEqual(self.owned(self.proj), {"launch-dashboard/index.html": sha(V1),
                                                 "launch-dashboard/dashboard.json": sha(DATA1)})
        # the next republish now replaces it in place
        self.republish(V2, DATA2, "2026-12-04T17:00:00Z")
        self.assertEqual(self.names(), ["dashboard.json", "index.html"])
        self.assertEqual((self.folder / "index.html").read_bytes(), V2)


class SelfHealTests(Rig):
    def test_a_republish_adopts_a_stale_primary_when_the_artifact_owns_a_sibling_and_its_facts_know_the_bytes(self):
        fetcher = FakeFetcher()
        facts: list[dict] = []
        proj = self.projector(fetcher)
        proj.history = lambda aid: fact_history.sha_history(facts)

        def go(index, data, at):
            f = self.project(proj, fetcher, files_of(index, data), name="launch-dashboard", published_at=at)
            facts.append(f)

        go(V1, DATA1, "2026-12-04T16:00:00Z")
        self.forget_ownership(proj)
        go(V2, DATA2, "2026-12-04T17:00:00Z")  # no sibling owned yet: the old behaviour, a sibling
        self.assertIn(f"index-{sha(V2)[:8]}.html", self.names())
        go(V3, DATA2, "2026-12-04T18:00:00Z")  # now it owns a sibling and the primary is its own old bytes: healed
        self.assertEqual(self.names(), ["dashboard.json", "index.html"])
        self.assertEqual((self.folder / "index.html").read_bytes(), V3)
        self.assertEqual(self.owned(proj)["launch-dashboard/index.html"], sha(V3))

    def test_a_hand_edit_is_never_adopted(self):
        fetcher = FakeFetcher()
        facts: list[dict] = []
        proj = self.projector(fetcher)
        proj.history = lambda aid: fact_history.sha_history(facts)
        for index, at in ((V1, "2026-12-04T16:00:00Z"), (V2, "2026-12-04T17:00:00Z")):
            facts.append(self.project(proj, fetcher, files_of(index), name="launch-dashboard", published_at=at))
            if index is V1:
                self.forget_ownership(proj)
        (self.folder / "index.html").write_bytes(b"my own words")
        facts.append(self.project(proj, fetcher, files_of(V3), name="launch-dashboard", published_at="2026-12-04T18:00:00Z"))
        self.assertEqual((self.folder / "index.html").read_bytes(), b"my own words")

    def test_a_failing_history_source_changes_nothing(self):
        fetcher = FakeFetcher()
        proj = self.projector(fetcher)

        def boom(_aid):
            raise fact_history.FactSourceError("candystore is down")

        proj.history = boom
        self.project(proj, fetcher, files_of(V1), name="launch-dashboard", published_at="2026-12-04T16:00:00Z")
        self.forget_ownership(proj)
        for index, at in ((V2, "2026-12-04T17:00:00Z"), (V3, "2026-12-04T18:00:00Z")):
            self.project(proj, fetcher, files_of(index), name="launch-dashboard", published_at=at)
        self.assertEqual((self.folder / "index.html").read_bytes(), V1)  # the old behaviour, no crash


class SplitTests(Rig):
    FOLDER_NAME = "kit"

    """Two artifacts (two slugs of one project) sharing one folder, as the six live folders do."""

    def setUp(self):
        super().setUp()
        self.mapping = {"bloodbank": "Projects/Bloodbank", "bb": "Projects/Bloodbank"}
        self.fetcher = FakeFetcher()
        self.proj = self.projector(self.fetcher)
        self.a_files = {"index.html": b"<h1>A</h1>", "style.css": b"body{}", "a-only.txt": b"a"}
        self.b_files = {"index.html": b"<h1>B</h1>", "style.css": b"body{}", "b-only.txt": b"b"}
        self.fa = make_fact(self.a_files, name="kit", slug="bloodbank", published_at="2026-12-04T10:00:00Z")
        self.fb = make_fact(self.b_files, name="kit", slug="bb", published_at="2026-12-04T11:00:00Z")
        self.aid = self.fa["data"]["artifact"]["artifact_id"]
        self.bid = self.fb["data"]["artifact"]["artifact_id"]
        self.assertNotEqual(self.aid, self.bid)
        self.folder.mkdir(parents=True)
        # the pre-gate merge: A's files, B's index as the sibling, the shared style.css once, b-only, and a hand file
        for rel, blob in {**self.a_files, f"index-{sha(self.b_files['index.html'])[:8]}.html": self.b_files["index.html"],
                          "b-only.txt": b"b", "hand.txt": b"mine"}.items():
            (self.folder / rel).write_bytes(blob)
        # their pointer notes, both naming the shared folder
        for fact, note_name in ((self.fa, "kit.md"), (self.fb, f"kit-{self.bid.replace('-', '')[:8]}.md")):
            _res, plan = self.proj.prepare_published(fact)
            (self.folder.parent / note_name).write_bytes(pm.pointer_note(plan, "kit"))
        for fact in (self.fa, self.fb):
            self.proj.state.record({
                "event_id": fact["id"], "artifact_id": fact["data"]["artifact"]["artifact_id"], "revision": 1,
                "project_slug": fact["data"]["project"]["slug"], "vault_path": str(self.folder),
                "projected_at": fact["data"]["origin"]["published_at"],
            })
        self.facts = [self.fa, self.fb]

    def test_dry_run_reports_the_split_and_moves_nothing(self):
        before = self.tree()
        report = adopt.Adoption(self.proj, self.facts, split=True).run()
        self.assertEqual(self.tree(), before)
        [entry] = report["splits"]
        self.assertEqual(entry["artifact"], self.bid)
        self.assertEqual(sorted(entry["moved"]), sorted(["b-only.txt", f"index-{sha(self.b_files['index.html'])[:8]}.html"]))
        self.assertEqual(entry["copied"], ["style.css"])
        self.assertEqual(report["unmatched"], ["Projects/Bloodbank/2026-12-04/kit/hand.txt"])

    def test_the_first_projected_artifact_keeps_the_folder_and_the_other_gets_its_own(self):
        report = adopt.Adoption(self.proj, self.facts, split=True, apply=True).run()
        token = self.bid.replace("-", "")[:8]
        other = self.folder.with_name(f"kit-{token}")
        self.assertEqual(self.names(), ["a-only.txt", "hand.txt", "index.html", "style.css"])
        self.assertEqual((self.folder / "index.html").read_bytes(), self.a_files["index.html"])
        self.assertEqual(self.names(other), ["b-only.txt", "index.html", "style.css"])
        self.assertEqual((other / "index.html").read_bytes(), self.b_files["index.html"])  # the sibling, canonical name
        self.assertEqual((other / "style.css").read_bytes(), b"body{}")  # identical bytes both published: copied
        self.assertEqual(report["unmatched"], ["Projects/Bloodbank/2026-12-04/kit/hand.txt"])
        # ownership: each artifact owns its own files, in its own folder
        rows = {(r["artifact_id"], os.path.relpath(r["vault_path"], self.folder.parent))
                for r in self.proj.state._db.execute("SELECT * FROM vault_files")}
        self.assertEqual(rows, {(self.aid, "kit/index.html"), (self.aid, "kit/style.css"), (self.aid, "kit/a-only.txt"),
                                (self.bid, f"kit-{token}/index.html"), (self.bid, f"kit-{token}/style.css"),
                                (self.bid, f"kit-{token}/b-only.txt")})
        # projection rows follow only B
        paths = {r["artifact_id"]: r["vault_path"] for r in self.proj.state._db.execute("SELECT * FROM projections")}
        self.assertEqual(paths, {self.aid: str(self.folder), self.bid: str(other)})
        # B's pointer note now names B's folder; A's note is untouched
        note = (self.folder.parent / f"kit-{token}.md").read_text()
        self.assertIn(f'vault_folder: "kit-{token}"', note)
        self.assertIn(f"`kit-{token}/` next to this note", note)
        self.assertIn('vault_folder: "kit"', (self.folder.parent / "kit.md").read_text())
        # idempotent
        again = adopt.Adoption(self.proj, self.facts, split=True, apply=True).run()
        self.assertEqual(again["splits"], [])
        self.assertEqual(again["adopted"], 0)

    def test_a_republish_of_the_split_artifact_replaces_in_place_in_its_own_folder(self):
        adopt.Adoption(self.proj, self.facts, split=True, apply=True).run()
        files = {**self.b_files, "index.html": b"<h1>B2</h1>"}
        fact = make_fact(files, name="kit", slug="bb", published_at="2026-12-05T11:00:00Z")
        for path, blob in files.items():
            self.fetcher.put(fact, path, blob)
        result = self.proj.handle(fact)
        self.assertEqual(result["kind"], "projected", result)
        other = self.folder.with_name(f"kit-{self.bid.replace('-', '')[:8]}")
        self.assertEqual((other / "index.html").read_bytes(), b"<h1>B2</h1>")
        self.assertEqual(self.names(other), ["b-only.txt", "index.html", "style.css"])
        self.assertEqual((self.folder / "index.html").read_bytes(), self.a_files["index.html"])  # A untouched

    def test_without_split_a_shared_file_goes_to_the_first_artifact_only(self):
        report = adopt.Adoption(self.proj, self.facts, apply=True).run()
        self.assertEqual(report["splits"], [])
        self.assertEqual(self.proj.state.owned_file(str(self.folder / "style.css"))["artifact_id"], self.aid)
        self.assertIn("Projects/Bloodbank/2026-12-04/kit/style.css", report["shared_unowned"])


class CliAndHistoryTests(Rig):
    def test_published_sql_is_time_bounded_and_one_select(self):
        sql = fact_history.PUBLISHED_SQL.lower()
        self.assertIn("time >= '2026-11-10'", sql)
        self.assertEqual(sql.split()[0], "select")

    def test_artifact_sql_takes_only_a_uuid(self):
        aid = "f653d3b1-9525-5218-ae71-ef40b652e115"
        sql = fact_history.artifact_sql(aid)
        self.assertIn(aid, sql)
        self.assertIn("time >= '2026-11-10'", sql)
        for bad in ("x'; drop table events; --", "", "F653D3B1-9525-5218-AE71-EF40B652E115", aid + "'"):
            with self.assertRaises(fact_history.FactSourceError):
                fact_history.artifact_sql(bad)

    def test_sha_history_lists_every_revision_per_path_and_skips_etag_only_files(self):
        f1 = make_fact(files_of(V1, DATA1), name="n")
        f2 = make_fact(files_of(V2, DATA1), name="n", published_at="2026-12-04T17:00:00Z")
        hist = fact_history.sha_history([f1, f2])
        self.assertEqual(set(hist["index.html"]), {sha(V1), sha(V2)})
        self.assertEqual(set(hist["dashboard.json"]), {sha(DATA1)})
        etag = make_fact({"a.bin": b"x"}, name="e", null_sha=("a.bin",))
        self.assertEqual(fact_history.sha_history([etag]), {})

    def test_the_cli_dry_run_and_apply_print_one_report(self):
        fetcher = FakeFetcher()
        proj = self.projector(fetcher)
        f1 = self.project(proj, fetcher, files_of(V1), name="n")
        f2 = self.project(proj, fetcher, files_of(V2), name="n", published_at="2026-12-04T17:00:00Z")
        self.forget_ownership(proj)
        proj.state.close()
        facts_file = self.tmp / "facts.jsonl"
        facts_file.write_text("\n".join(json.dumps(f) for f in (f1, f2)) + "\n")
        mapping_file = self.tmp / "mapping.json"
        mapping_file.write_text(json.dumps(self.mapping))

        def run(**kw):
            args = argparse.Namespace(
                status=False, plan=False, holds=False, all=False, once=False, hold_resolve_map=None, hold_retry=False,
                adopt_ownership=True, facts_file=str(facts_file), mapping=str(mapping_file),
                vault_root=str(self.vault), **kw)
            out = io.StringIO()
            with unittest.mock.patch.dict(os.environ, {"ARTIFACT_VAULT_STATE_DB": str(self.tmp / "state.sqlite3")}), \
                    contextlib.redirect_stdout(out):
                rc = asyncio.run(pm.amain(args))
            self.assertEqual(rc, 0)
            return json.loads(out.getvalue())

        dry = run(apply=False, split=False)
        self.assertFalse(dry["applied"])
        with pm.ProjectorState(self.tmp / "state.sqlite3") as st:
            self.assertEqual(st._db.execute("SELECT COUNT(*) FROM vault_files").fetchone()[0], 0)
        done = run(apply=True, split=False)
        self.assertTrue(done["applied"])
        with pm.ProjectorState(self.tmp / "state.sqlite3") as st:
            self.assertEqual(st._db.execute("SELECT COUNT(*) FROM vault_files").fetchone()[0], 2)

    def test_an_unreadable_fact_source_exits_two_and_writes_nothing(self):
        proj = self.projector(FakeFetcher())
        err = io.StringIO()
        args = argparse.Namespace(facts_file=str(self.tmp / "missing.jsonl"), apply=True, split=True)
        with contextlib.redirect_stderr(err):
            self.assertEqual(pm.run_adopt_ownership(proj, args), 2)
        self.assertIn("adopt source error", err.getvalue())


if __name__ == "__main__":
    unittest.main()


class EditorFrontmatterTests(Rig):
    def test_a_markdown_file_the_vault_editor_touched_is_still_the_sinks_own(self):
        files = {"index.html": V1, "notes.md": b"# notes\n"}
        fetcher = FakeFetcher()
        proj = self.projector(fetcher)
        fact = self.project(proj, fetcher, files, name="launch-dashboard")
        (self.folder / "notes.md").write_bytes(b"---\npipeline-status: new\n---\n# notes\n")
        self.forget_ownership(proj)
        report = adopt.Adoption(proj, [fact], apply=True).run()
        self.assertEqual(report["unmatched"], [])
        self.assertEqual(self.owned(proj)["launch-dashboard/notes.md"], sha(b"# notes\n"))
