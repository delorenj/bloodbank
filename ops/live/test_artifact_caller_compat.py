"""Tests for ops/live/artifact-caller-compat.py: the harness's own judgement. Stdlib unittest; no network.

Run: python3 -m unittest discover -s ops/live -p 'test_artifact_caller_compat.py'

A caller whose extraction anchor is gone must fail its row and the run (exit 1), never pass silently;
verdict() and the scratch-spool check decide every cell, so a table test pins each of them.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

SKILL_SCRIPTS = Path.home() / "code/skillex/all-skills/artifacts/scripts"
HARNESS = Path(__file__).with_name("artifact-caller-compat.py")


def load():
    spec = importlib.util.spec_from_file_location("artifact_caller_compat", HARNESS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@unittest.skipUnless((SKILL_SCRIPTS / "receipt_fixture.py").is_file(), "skillex artifacts checkout not present")
class AnchorDrift(unittest.TestCase):
    def setUp(self):
        self.cc = load()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_extract_raises_on_a_missing_start_or_end_anchor(self):
        f = self.dir / "caller.sh"
        f.write_text("set -uo pipefail\necho one\nURL=x\n", encoding="utf-8")
        with self.assertRaises(self.cc.AnchorError):
            self.cc.extract(f, 'URL="$(python3', "esac")
        f.write_text('set -uo pipefail\nURL="$(python3 publish.py | tail -1)"\necho no end\n', encoding="utf-8")
        with self.assertRaises(self.cc.AnchorError) as ctx:
            self.cc.extract(f, 'URL="$(python3', "esac")
        self.assertIn("anchor not found", str(ctx.exception))

    def test_a_drifted_caller_fails_its_row_and_the_run(self):
        drifted = self.dir / "atlas-drift.sh"
        drifted.write_text("#!/usr/bin/env bash\nset -uo pipefail\n"
                           'REPORT="$(python3 publish.py report.md)"\necho "$REPORT"\n', encoding="utf-8")
        evidence = self.dir / "evidence"
        with mock.patch.object(self.cc, "ATLAS_DRIFT", drifted), mock.patch.object(self.cc, "EVIDENCE", evidence), \
                mock.patch.object(sys, "argv", ["artifact-caller-compat.py", "--only", "atlas-drift"]):
            rc = self.cc.main()
            rows = self.cc.matrix({"atlas-drift"})
        self.assertEqual(rc, 1)
        self.assertFalse(evidence.exists(), "--only must not write evidence")
        self.assertEqual([r["caller"] for r in rows], ["atlas-drift.sh"])
        self.assertFalse(rows[0]["ok"])
        for state, cell in rows[0]["states"].items():
            with self.subTest(state=state):
                self.assertFalse(cell["ok"])
                self.assertTrue(cell["status"].startswith("error: anchor not found"), cell["status"])


@unittest.skipUnless((SKILL_SCRIPTS / "receipt_fixture.py").is_file(), "skillex artifacts checkout not present")
class Judgement(unittest.TestCase):
    def setUp(self):
        self.cc = load()

    def test_verdict_table_over_every_state_and_outcome(self):
        cc = self.cc
        self.assertEqual(set(cc.STATES), {"published", "duplicate", "superseded", "pending", "failed", "rejected"})
        for state in cc.STATES:
            for got_url in (True, False):
                for failed in (True, False):
                    with self.subTest(state=state, got_url=got_url, failed=failed):
                        ok, detail, url = cc.verdict(types.SimpleNamespace(state=state), got_url, failed, "d", "u")
                        if state in ("published", "duplicate", "superseded", "pending"):
                            want = got_url and not failed  # the URL came back and the caller succeeded
                        else:
                            want = failed and not got_url  # the caller failed and accepted no URL
                        self.assertIs(ok, want)
                        self.assertEqual(url, "u")
                        self.assertEqual(detail.startswith(("caller did not succeed", "caller did NOT fail")), not want)

    def stub_probe(self, behave, spool_for_pending=True):
        """A probe that behaves like a caller: `behave(state)` -> (got_url, failed). Pending leaves a spool entry."""
        def probe(ctx, root):
            if ctx.state == "pending" and spool_for_pending:
                d = ctx.home / ".local/state/artifacts/command-spool"
                d.mkdir(parents=True)
                (d / "cmd.json").write_text("{}")
            got_url, failed = behave(ctx.state)
            return self.cc.verdict(ctx, got_url, failed, "stub", "https://x/y" if got_url else "")
        return probe

    def run_matrix(self, probe):
        with mock.patch.object(self.cc, "callers", lambda: [("stub", "where", "parse", probe)]):
            (row,) = self.cc.matrix(None)
        return row

    def test_a_correct_caller_is_ok_in_every_state(self):
        ok_states = ("published", "duplicate", "superseded", "pending")
        row = self.run_matrix(self.stub_probe(lambda st: (st in ok_states, st not in ok_states)))
        self.assertTrue(row["ok"], row)
        self.assertEqual(list(row["states"]), list(self.cc.STATES))

    def test_a_probe_that_succeeds_on_a_failure_state_fails_the_row(self):
        row = self.run_matrix(self.stub_probe(lambda st: (True, False)))  # accepts every receipt, even rejected
        self.assertFalse(row["ok"])
        for state in ("failed", "rejected"):
            cell = row["states"][state]
            self.assertFalse(cell["ok"], state)
            self.assertEqual(cell["status"], "FAIL")
            self.assertIn(f"did NOT fail on a {state} receipt", cell["detail"])
        self.assertTrue(all(row["states"][s]["ok"] for s in ("published", "duplicate", "superseded", "pending")))

    def test_a_pending_cell_with_an_empty_scratch_spool_fails(self):
        ok_states = ("published", "duplicate", "superseded", "pending")
        row = self.run_matrix(self.stub_probe(lambda st: (st in ok_states, st not in ok_states), spool_for_pending=False))
        cell = row["states"]["pending"]
        self.assertFalse(cell["ok"])
        self.assertEqual(cell["spool"], 0)
        self.assertIn("scratch spool has 0 command(s), wanted 1", cell["detail"])
        self.assertTrue(all(c["ok"] for st, c in row["states"].items() if st != "pending"))

    def test_a_spool_entry_in_a_non_pending_state_fails(self):
        def probe(ctx, root):
            d = ctx.home / ".local/state/artifacts/command-spool"
            d.mkdir(parents=True)
            (d / "cmd.json").write_text("{}")
            ok_states = ("published", "duplicate", "superseded", "pending")
            return self.cc.verdict(ctx, ctx.state in ok_states, ctx.state not in ok_states, "stub", "u")
        row = self.run_matrix(probe)
        self.assertTrue(row["states"]["pending"]["ok"])
        for state in ("published", "rejected", "failed"):
            self.assertFalse(row["states"][state]["ok"], state)
            self.assertIn("wanted 0", row["states"][state]["detail"])

    def test_a_context_that_cannot_be_built_is_an_error_cell(self):
        with mock.patch.object(self.cc, "Ctx", side_effect=OSError("disk full")):
            row = self.run_matrix(self.stub_probe(lambda st: (True, False)))
        self.assertFalse(row["ok"])
        self.assertTrue(all(c["status"].startswith("error: OSError") for c in row["states"].values()))

    def test_only_with_no_match_or_an_empty_item_exits_1_and_writes_nothing(self):
        for only in ("nosuchcaller", ",", ""):
            with self.subTest(only=only), tempfile.TemporaryDirectory() as tmp:
                ev = Path(tmp) / "evidence"
                with mock.patch.object(self.cc, "EVIDENCE", ev), \
                        mock.patch.object(self.cc, "callers", lambda: []), \
                        mock.patch.object(sys, "argv", ["artifact-caller-compat.py", "--only", only]):
                    self.assertEqual(self.cc.main(), 1)
                self.assertFalse(ev.exists())

    def test_the_table_has_a_column_per_state_and_no_change_column(self):
        rows = [{"caller": "c", "where": "w", "parse": "p", "ok": True,
                 "states": {s: {"status": "ok"} for s in self.cc.STATES}}]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(self.cc, "EVIDENCE", Path(tmp)):
            self.cc.write_table(rows)
            md = (Path(tmp) / "compat.md").read_text()
            self.assertEqual(len(json.loads((Path(tmp) / "compat.json").read_text())["rows"]), 1)
        header = next(ln for ln in md.splitlines() if ln.startswith("| caller"))
        self.assertEqual(header, "| caller | file | parse path | " + " | ".join(self.cc.STATES) + " |")
        self.assertNotIn("change", header)


if __name__ == "__main__":
    unittest.main()
