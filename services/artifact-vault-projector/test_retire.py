"""DW-38: `--retire ARTIFACT_ID` takes a probe artifact out of the vault: only the files the sink wrote and nobody
edited, its pointer note when still the sink's own, and its projection rows (kept as a tombstone, so a replay of
the old fact does not bring it back).

    cd services/artifact-vault-projector && python3 -m pytest -q -p no:cacheprovider test_retire.py
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import unittest.mock
from pathlib import Path

import main as pm
import retire
from test_published import FakeFetcher, PublishedBase, make_fact, sha

PAGE1 = b"<h1>probe one</h1>"
PAGE2 = b"<h1>probe two</h1>"


class Rig(PublishedBase):
    def setUp(self):
        super().setUp()
        self.fetcher = FakeFetcher()
        self.proj = self.projector(self.fetcher)

    def project(self, files, **kw):
        fact = make_fact(files, **kw)
        for path, blob in files.items():
            self.fetcher.put(fact, path, blob)
        result = self.proj.handle(fact)
        self.assertEqual(result["kind"], "projected", result)
        return fact

    def aid(self, fact):
        return fact["data"]["artifact"]["artifact_id"]

    @property
    def date_dir(self) -> Path:
        return self.vault / "Projects" / "Bloodbank" / "2026-12-04"

    def run_retire(self, ids, **kw):
        return retire.Retirement(self.proj, ids, **kw).run()

    def owned_rows(self):
        return [r["vault_path"] for r in self.proj.state._db.execute("SELECT * FROM vault_files")]


class RetireTests(Rig):
    def setUp(self):
        super().setUp()
        self.fa = self.project({"index.html": PAGE1, "assets/a.css": b"a{}"}, name="probe-a")
        self.fb = self.project({"index.html": PAGE2}, name="keep-b")
        self.a, self.b = self.aid(self.fa), self.aid(self.fb)

    def test_dry_run_changes_nothing_and_says_what_it_would_do(self):
        before = (self.tree(), self.owned_rows(), self.rows(self.proj))
        report = self.run_retire([self.a])
        self.assertFalse(report["applied"])
        [entry] = report["artifacts"]
        self.assertEqual(entry["artifact_id"], self.a)
        self.assertEqual(sorted(entry["files"]["removed"]), ["assets/a.css", "index.html"])
        self.assertEqual(entry["note"], "removed")
        self.assertEqual((self.tree(), self.owned_rows(), self.rows(self.proj)), before)

    def test_apply_removes_the_sinks_own_files_the_folder_and_the_note_and_nothing_else(self):
        report = self.run_retire([self.a], apply=True)
        self.assertTrue(report["applied"])
        self.assertEqual(self.tree(), ["Projects/Bloodbank/2026-12-04/keep-b.md",
                                       "Projects/Bloodbank/2026-12-04/keep-b/index.html"])
        self.assertTrue(self.date_dir.is_dir())  # the day folder is never pruned
        self.assertEqual([p for p in self.owned_rows() if "probe-a" in p], [])
        self.assertEqual(sum("keep-b" in p for p in self.owned_rows()), 1)

    def test_a_hand_edited_file_stays_and_so_does_its_folder(self):
        (self.date_dir / "probe-a" / "index.html").write_bytes(b"my own words")
        report = self.run_retire([self.a], apply=True)
        [entry] = report["artifacts"]
        self.assertEqual(entry["files"]["edited"], ["index.html"])
        self.assertEqual(entry["files"]["removed"], ["assets/a.css"])
        self.assertTrue(entry["folder_left"])
        self.assertEqual((self.date_dir / "probe-a" / "index.html").read_bytes(), b"my own words")
        self.assertFalse((self.date_dir / "probe-a" / "assets").exists())
        self.assertEqual([p for p in self.owned_rows() if "probe-a" in p], [])  # disowned either way

    def test_a_pointer_note_someone_wrote_in_stays(self):
        note = self.date_dir / "probe-a.md"
        note.write_bytes(note.read_bytes() + b"\nMy notes on why this probe mattered.\n")
        report = self.run_retire([self.a], apply=True)
        self.assertEqual(report["artifacts"][0]["note"], "edited")
        self.assertTrue(note.exists())

    def test_the_vault_editors_frontmatter_does_not_make_the_sinks_files_look_edited(self):
        note = self.date_dir / "probe-a.md"
        text = note.read_text()
        note.write_text(text.replace("---\n", "---\npipeline-status: new\n", 1))
        css = self.date_dir / "probe-a" / "assets" / "a.css"
        report = self.run_retire([self.a], apply=True)
        self.assertEqual(report["artifacts"][0]["note"], "removed")
        self.assertFalse(note.exists())
        self.assertFalse(css.exists())

    def test_a_second_run_finds_nothing_to_do(self):
        self.run_retire([self.a], apply=True)
        again = self.run_retire([self.a], apply=True)
        [entry] = again["artifacts"]
        self.assertEqual(entry["status"], "already-retired")
        self.assertEqual(entry["files"], {"removed": [], "edited": [], "gone": []})

    def test_an_unknown_artifact_is_reported_not_guessed(self):
        report = self.run_retire(["00000000-0000-5000-8000-000000000000"], apply=True)
        self.assertEqual(report["artifacts"][0]["status"], "unknown")
        self.assertEqual(len(self.tree()), 5)

    def test_a_non_uuid_is_refused_before_anything_is_looked_up(self):
        with self.assertRaises(retire.RetireError):
            self.run_retire(["../../etc"], apply=True)

    def test_a_replay_of_the_old_fact_does_not_bring_it_back_but_a_new_publish_does(self):
        self.run_retire([self.a], apply=True)
        again = self.proj.handle(self.fa)
        self.assertEqual(again["kind"], "duplicate")
        self.assertFalse((self.date_dir / "probe-a").exists())
        files = {"index.html": b"<h1>published again</h1>"}
        fresh = make_fact(files, name="probe-a", published_at="2026-12-05T10:00:00Z")
        self.fetcher.put(fresh, "index.html", files["index.html"])
        self.assertEqual(self.proj.handle(fresh)["kind"], "projected")
        self.assertEqual((self.date_dir / "probe-a" / "index.html").read_bytes(), files["index.html"])

    def test_a_projection_row_keeps_its_audit_trail_with_a_retired_marker(self):
        self.run_retire([self.a], apply=True)
        paths = [r["vault_path"] for r in self.rows(self.proj) if r["artifact_id"] == self.a]
        self.assertTrue(paths and all(p.startswith(pm.RETIRED_PREFIX) for p in paths), paths)
        # the tombstone never matches a path prefix, so folder moves and owner checks do not trip on it
        self.assertEqual(self.proj.state.folder_owners(str(self.date_dir / "probe-a")), set())


class PointerOnlyTests(Rig):
    def test_a_pointer_only_artifact_loses_its_note(self):
        fact = make_fact({"index.html": PAGE1}, name="ptr", host="minio-share")
        self.assertEqual(self.proj.handle(fact)["kind"], "projected")
        a = self.aid(fact)
        note_files = [p for p in self.tree() if p.endswith(".md")]
        self.assertEqual(len(note_files), 1)
        report = self.run_retire([a], apply=True)
        self.assertEqual(report["artifacts"][0]["note"], "removed")
        self.assertEqual(self.tree(), [])


class CliTests(Rig):
    def run_cli(self, *ids, apply=False):
        self.proj.state.close()
        mapping_file = self.tmp / "mapping.json"
        mapping_file.write_text(json.dumps(self.mapping))
        args = argparse.Namespace(
            status=False, plan=False, holds=False, all=False, once=False, hold_resolve_map=None, hold_retry=False,
            adopt_ownership=False, retire=list(ids), apply=apply, mapping=str(mapping_file), vault_root=str(self.vault))
        out = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {"ARTIFACT_VAULT_STATE_DB": str(self.tmp / "state.sqlite3")}), \
                contextlib.redirect_stdout(out):
            rc = asyncio.run(pm.amain(args))
        return rc, json.loads(out.getvalue())

    def test_the_cli_is_a_dry_run_until_apply(self):
        fact = self.project({"index.html": PAGE1}, name="cli-probe")
        a = self.aid(fact)
        rc, dry = self.run_cli(a)
        self.assertEqual((rc, dry["applied"]), (0, False))
        self.assertEqual(len(self.tree()), 2)
        rc, done = self.run_cli(a, apply=True)
        self.assertEqual((rc, done["applied"]), (0, True))
        self.assertEqual(self.tree(), [])

    def test_an_unknown_id_exits_two(self):
        rc, out = self.run_cli("00000000-0000-5000-8000-000000000000", apply=True)
        self.assertEqual(rc, 2)
        self.assertEqual(out["artifacts"][0]["status"], "unknown")
