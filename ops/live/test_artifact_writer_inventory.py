"""Tests for ops/live/artifact-writer-inventory.py. Stdlib unittest; touches only a temp home.

Run: python3 -m pytest ops/live/test_artifact_writer_inventory.py -q -p no:cacheprovider
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("artifact_writer_inventory", HERE / "artifact-writer-inventory.py")
inv = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(inv)

ROOT_HIT = "mc cp ./x delo/projects/demo/x\n"
SHARED_ITEM = "op://DeLoSecrets/yd5qvshbstx2kfn2gualwm2jwa/secret_access_key\n"


def registry(entries=None, **over):
    reg = {"version": 1, "roots": ["code", ".local/bin"], "skip_dirs": ["node_modules", "_bmad-output", ".git", "evidence", ".venv"],
           "skip_paths": ["code/appdata"], "scan_extensions": ["", ".sh", ".py", ".json"],
           "patterns": [{"id": "root-alias-bucket", "regex": r"\b(?:delo|deloroot|delodrive)/(?:projects|share)\b"},
                        {"id": "mc-alias-env", "regex": "ARTIFACTS_MC_ALIAS"},
                        {"id": "shared-r2-item", "regex": "yd5qvshbstx2kfn2gualwm2jwa"},
                        {"id": "r2-secret-env", "regex": "R2_VIDEO_SECRET_ACCESS_KEY"}],
           "entries": entries if entries is not None else []}
    reg.update(over)
    return reg


def entry(id, globs, disposition, **extra):
    return {"id": id, "globs": globs, "disposition": disposition, **extra}


class InventoryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.reg_path = Path(self.tmp.name) / "registry.json"

    def write(self, rel, text="", data=None):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if data is not None:
            path.write_bytes(data)
        else:
            path.write_text(text)
        return path

    def run_inv(self, reg, crontab=None, scan_cron=True):
        self.reg_path.write_text(json.dumps(reg))
        return inv.run(self.home, self.reg_path, crontab, scan_cron=scan_cron)

    def cli(self, reg, *extra):
        self.reg_path.write_text(json.dumps(reg))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(inv.direct, 'scan', return_value=[]):
            code = inv.main(["--registry", str(self.reg_path), "--home", str(self.home), "--no-crontab", *extra])
        return code, out.getvalue(), err.getvalue()


class Classification(InventoryCase):
    def test_a_registered_hit_is_classified_and_the_run_passes(self):
        self.write("code/tool/upload.sh", ROOT_HIT)
        report = self.run_inv(registry([entry("tool", ["code/tool/*"], "scoped-grant", needs="a grant")]))
        self.assertTrue(report["ok"])
        self.assertEqual([(h["path"], h["entry"], h["disposition"]) for h in report["hits"]],
                         [("code/tool/upload.sh", "tool", "scoped-grant")])
        self.assertEqual(report["hits"][0]["patterns"], ["root-alias-bucket"])

    def test_an_unregistered_writer_is_unclassified_and_fails(self):
        self.write("code/rogue/push.py", "run('mc cp f deloroot/share/x')\n")
        report = self.run_inv(registry([entry("tool", ["code/tool/*"], "migrated")]))
        self.assertFalse(report["ok"])
        self.assertEqual(report["unclassified"], ["code/rogue/push.py"])
        self.assertEqual(report["hits"][0]["disposition"], "unclassified")

    def test_an_open_entry_that_hits_fails(self):
        self.write("code/tool/upload.sh", ROOT_HIT)
        report = self.run_inv(registry([entry("tool", ["code/tool/*"], "open")]))
        self.assertFalse(report["ok"])
        self.assertEqual(report["open"], ["tool"])
        self.assertEqual(report["unclassified"], [])

    def test_an_entry_with_no_hits_is_gone_and_does_not_fail(self):
        self.write("code/tool/upload.sh", "echo clean\n")
        report = self.run_inv(registry([entry("old", ["code/old/*"], "open"), entry("tool", ["code/tool/*"], "migrated")]))
        self.assertTrue(report["ok"])
        self.assertEqual({s["entry"]: s["status"] for s in report["entries"]}, {"old": "gone", "tool": "gone"})
        self.assertEqual(report["counts"], {"files": 0, "unclassified": 0, "gone": 2})

    def test_each_pattern_is_found_and_only_ids_are_reported(self):
        self.write("code/a/one.sh", ROOT_HIT)
        self.write("code/a/two.py", "os.environ.get('ARTIFACTS_MC_ALIAS')\n")
        self.write("code/a/three.sh", SHARED_ITEM)
        self.write("code/a/four.py", "R2_VIDEO_SECRET_ACCESS_KEY = 1\n")
        self.write("code/a/five.sh", "mc cp f delo/recordings/x\n")  # another bucket: not a pattern hit
        report = self.run_inv(registry([entry("a", ["code/a/*"], "read-only")]))
        got = {h["path"]: h["patterns"] for h in report["hits"]}
        self.assertEqual(got, {"code/a/one.sh": ["root-alias-bucket"], "code/a/two.py": ["mc-alias-env"],
                               "code/a/three.sh": ["shared-r2-item"], "code/a/four.py": ["r2-secret-env"]})
        self.assertNotIn("matched", json.dumps(report))
        self.assertNotIn("delo/projects/demo", json.dumps(report))  # never a matched line

    def test_the_first_matching_entry_wins(self):
        self.write("code/tool/upload.sh", ROOT_HIT)
        report = self.run_inv(registry([entry("specific", ["code/tool/upload.sh"], "scoped-grant"),
                                        entry("broad", ["code/*"], "open")]))
        self.assertTrue(report["ok"])
        self.assertEqual(report["hits"][0]["entry"], "specific")


class Scanning(InventoryCase):
    def test_skipped_dirs_are_never_read(self):
        for skipped in ("node_modules/pkg", "_bmad-output/x", ".git/hooks", "evidence/run", ".venv/lib", "appdata"):
            self.write(f"code/proj/{skipped}/leak.sh" if skipped != "appdata" else "code/appdata/leak.sh", ROOT_HIT)
        self.write("code/proj/src/real.sh", ROOT_HIT)
        report = self.run_inv(registry([entry("proj", ["code/proj/*"], "read-only")]))
        self.assertEqual([h["path"] for h in report["hits"]], ["code/proj/src/real.sh"])

    def test_symlinks_are_not_followed(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "root.sh").write_text(ROOT_HIT)
        (self.home / "code").mkdir()
        os.symlink(outside, self.home / "code" / "linked-dir")
        os.symlink(outside / "root.sh", self.home / "code" / "linked-file.sh")
        report = self.run_inv(registry())
        self.assertEqual(report["hits"], [])

    def test_a_symlinked_root_is_not_followed(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "root.sh").write_text(ROOT_HIT)
        os.symlink(outside, self.home / "code")
        self.assertEqual(self.run_inv(registry())["hits"], [])

    def test_only_scripts_and_config_are_read(self):
        self.write("code/p/notes.md", ROOT_HIT)
        self.write("code/p/run.log", ROOT_HIT)
        self.write("code/p/image.png", ROOT_HIT)
        self.write("code/p/data.json", ROOT_HIT)
        self.write("code/p/tool", ROOT_HIT)   # no extension: a script such as ~/.local/bin/x
        self.write("code/p/.env.local", SHARED_ITEM)
        report = self.run_inv(registry([entry("p", ["code/p/*"], "read-only")], scan_extensions=["", ".json"]))
        self.assertEqual(sorted(h["path"] for h in report["hits"]),
                         ["code/p/.env.local", "code/p/data.json", "code/p/tool"])

    def test_binary_and_oversized_files_are_skipped(self):
        self.write("code/p/blob.py", data=b"\x00\x01" + ROOT_HIT.encode())
        self.write("code/p/big.json", data=ROOT_HIT.encode() + b" " * (inv.MAX_FILE_BYTES + 10))
        self.write("code/p/ok.json", ROOT_HIT)
        report = self.run_inv(registry())
        self.assertEqual([h["path"] for h in report["hits"]], ["code/p/ok.json"])

    def test_the_local_bin_root_is_scanned(self):
        self.write(".local/bin/backup-tool", "mc mirror x delodrive/share/y\n")
        report = self.run_inv(registry())
        self.assertEqual([h["path"] for h in report["hits"]], [".local/bin/backup-tool"])

    def test_a_missing_root_is_fine(self):
        self.assertEqual(self.run_inv(registry(roots=["nowhere"]))["hits"], [])

    def test_utf8_noise_in_a_script_does_not_break_the_scan(self):
        self.write("code/p/odd.sh", data=b"\xff\xfe weird \xc3\x28\n" + ROOT_HIT.encode())
        self.assertEqual([h["path"] for h in self.run_inv(registry())["hits"]], ["code/p/odd.sh"])


class Crontab(InventoryCase):
    def test_a_crontab_line_is_a_hit_on_the_pseudo_path(self):
        text = "0 3 * * * mc cp /tmp/x delo/projects/nightly/x\n"
        report = self.run_inv(registry([entry("cron", ["crontab:*"], "read-only")]), crontab=text)
        self.assertEqual([(h["path"].split(":")[0], h["entry"]) for h in report["hits"]], [("crontab", "cron")])
        self.assertTrue(report["ok"])

    def test_an_unregistered_crontab_hit_fails(self):
        report = self.run_inv(registry(), crontab="@daily ARTIFACTS_MC_ALIAS=delo publish.py x\n")
        self.assertFalse(report["ok"])
        self.assertTrue(report["unclassified"][0].startswith("crontab:"))

    def test_a_clean_or_missing_crontab_adds_nothing(self):
        self.assertEqual(self.run_inv(registry(), crontab="0 * * * * echo hi\n")["hits"], [])
        self.assertEqual(self.run_inv(registry(), crontab=None)["hits"], [])

    def test_no_crontab_flag_skips_it(self):
        self.assertEqual(self.run_inv(registry(), crontab=ROOT_HIT, scan_cron=False)["hits"], [])

    def test_crontab_file_option(self):
        cron = Path(self.tmp.name) / "cron.txt"
        cron.write_text(ROOT_HIT)
        self.assertEqual(inv.read_crontab(cron), ROOT_HIT)
        self.assertIsNone(inv.read_crontab(Path(self.tmp.name) / "missing"))


class Cli(InventoryCase):
    def test_exit_codes_and_markdown(self):
        self.write("code/tool/upload.sh", ROOT_HIT)
        code, out, _ = self.cli(registry([entry("tool", ["code/tool/*"], "scoped-grant", needs="a grant")]))
        self.assertEqual(code, 0)
        self.assertIn("Result: PASS", out)
        self.assertIn("| tool | scoped-grant | hit | 1 | a grant |", out)
        self.assertIn("| code/tool/upload.sh | root-alias-bucket | tool | scoped-grant |", out)
        code, out, _ = self.cli(registry())
        self.assertEqual(code, 1)
        self.assertIn("Result: FAIL", out)
        self.assertIn("| code/tool/upload.sh | root-alias-bucket | - | unclassified |", out)

    def test_json_output(self):
        self.write("code/tool/upload.sh", ROOT_HIT)
        code, out, _ = self.cli(registry([entry("tool", ["code/tool/*"], "open")]), "--json")
        doc = json.loads(out)
        self.assertEqual((code, doc["ok"], doc["open"]), (1, False, ["tool"]))

    def test_strict_fails_on_a_lock_blocker_that_hits_and_default_mode_does_not(self):
        self.write("code/tool/upload.sh", ROOT_HIT)
        blocked = registry([entry("tool", ["code/tool/*"], "migrated", lock_blocker="still reads root")])
        code, out, _ = self.cli(blocked)
        self.assertEqual(code, 0)  # the default mode is unchanged
        self.assertIn("Result: PASS", out)
        code, out, _ = self.cli(blocked, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("Result: FAIL (strict)", out)
        self.assertIn("| tool | still reads root |", out)
        code, out, _ = self.cli(blocked, "--strict", "--json")
        doc = json.loads(out)
        self.assertEqual((code, doc["ok"], doc["passed"], doc["strict"]), (1, True, False, True))
        self.assertEqual(doc["lock_blockers"], [{"entry": "tool", "blocker": "still reads root"}])

    def test_strict_passes_with_an_empty_missing_or_unhit_blocker(self):
        self.write("code/tool/upload.sh", ROOT_HIT)
        for extra in ({"lock_blocker": ""}, {"lock_blocker": "   "}, {}):
            code, out, _ = self.cli(registry([entry("tool", ["code/tool/*"], "migrated", **extra)]), "--strict")
            self.assertEqual(code, 0, extra)
            self.assertIn("Result: PASS (strict)", out)
        # a blocker on an entry that no longer hits (the code was removed) does not hold the lock
        gone = registry([entry("tool", ["code/tool/*"], "migrated"),
                         entry("old", ["code/old/*"], "migrated", lock_blocker="was root")])
        code, out, _ = self.cli(gone, "--strict")
        self.assertEqual(code, 0)

    def test_strict_still_fails_on_unclassified_and_open(self):
        self.write("code/tool/upload.sh", ROOT_HIT)
        self.assertEqual(self.cli(registry(), "--strict")[0], 1)
        self.assertEqual(self.cli(registry([entry("tool", ["code/tool/*"], "open")]), "--strict")[0], 1)

    def test_a_non_string_lock_blocker_is_a_bad_registry(self):
        code, _, err = self.cli(registry([entry("x", ["a"], "migrated", lock_blocker=True)]), "--strict")
        self.assertEqual(code, 2)
        self.assertTrue(err.startswith("error:"))

    def test_a_bad_registry_is_exit_2(self):
        for reg in (registry([entry("x", ["a"], "banana")]), registry([entry("x", [], "open")]),
                    registry([entry("x", ["a"], "open"), entry("x", ["b"], "open")]),
                    registry(patterns=[{"id": "bad", "regex": "("}])):
            code, _, err = self.cli(reg)
            self.assertEqual(code, 2, reg)
            self.assertTrue(err.startswith("error:"))
        self.reg_path.write_text("not json")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(inv.main(["--registry", str(self.reg_path), "--home", str(self.home), "--no-crontab"]), 2)


class ShippedRegistry(unittest.TestCase):
    def test_the_committed_registry_loads_and_has_every_disposition_known(self):
        reg = inv.load_registry(inv.DEFAULT_REGISTRY)
        self.assertTrue(all(e["disposition"] in inv.DISPOSITIONS for e in reg["entries"]))
        self.assertFalse([e["id"] for e in reg["entries"] if e["disposition"] == "open"],
                         "an `open` entry fails the gate by design; the committed registry must have none")
        for pat in ("root-alias-bucket", "mc-alias-env", "shared-r2-item", "r2-secret-env"):
            self.assertIn(pat, {p["id"] for p in reg["patterns"]})
        for skipped in (".git", "node_modules", "_bmad-output", "evidence"):
            self.assertIn(skipped, reg["skip_dirs"])

    def test_the_shipped_registry_has_no_lock_blocker_and_no_retired_disposition(self):
        reg = inv.load_registry(inv.DEFAULT_REGISTRY)
        self.assertNotIn("legacy-until-5.5", inv.DISPOSITIONS)
        self.assertFalse([e["id"] for e in reg["entries"] if e.get("lock_blocker", "").strip()],
                         "story 5.5's lock needs --strict to pass: every reader has moved off root")
        for entry_id in ("client-publish", "client-video", "client-backfill", "waybill-audit",
                         "holocene-artifacts-api", "parity-and-proofs"):
            e = next(x for x in reg["entries"] if x["id"] == entry_id)
            self.assertEqual(e["disposition"], "migrated", entry_id)
            self.assertEqual(e.get("lock_blocker"), "", entry_id)
        publish = next(x for x in reg["entries"] if x["id"] == "client-publish")
        self.assertTrue(publish["needs"].startswith("nothing"))

    def test_the_shipped_registry_classifies_the_known_writers(self):
        reg = inv.load_registry(inv.DEFAULT_REGISTRY)
        known = {
            "code/skillex/all-skills/artifacts/scripts/bus.py": "migrated",
            "code/skillex/all-skills/artifacts/scripts/publish.py": "migrated",
            "code/skillex/all-skills/artifacts/scripts/video.py": "migrated",
            "code/33GOD/33god-platform/aperture/scripts/update-ship-board.sh": "scoped-grant",
            "code/skillex/all-skills/html-artifact-delivery/scripts/publish_html_artifact.py": "migrated",
            "code/33GOD/33god-platform/waybill/waybill/audit_sources.py": "migrated",
            "code/33GOD/holocene/apps/api/src/artifacts.ts": "migrated",
            "code/33GOD/holocene/apps/api/dist/artifacts.js": "migrated",
            "code/skillex/all-skills/artifacts/scripts/backfill_events.py": "migrated",
            "code/bloodbank-loop/ops/live/artifact-parity.py": "migrated",
            "code/bloodbank-loop/ops/systemd/artifact-service/artifact-service.env.op": "service-own-credential",
        }
        for rel, disposition in known.items():
            entry_ = inv.match_entry(rel, reg["entries"])
            self.assertIsNotNone(entry_, rel)
            self.assertEqual(entry_["disposition"], disposition, rel)

    def test_every_file_of_this_checkout_that_hits_a_pattern_is_classified(self):
        """The gate runs in the [verify] step: a story that adds a file naming a pattern must register it."""
        reg = inv.load_registry(inv.DEFAULT_REGISTRY)
        patterns = inv.compile_patterns(reg)
        repo = HERE.parent.parent
        skip = set(reg["skip_dirs"]) | {"__pycache__", "node_modules", ".venv"}
        hits = {}
        for sub in ("ops", "services", "schemas", "scripts", "docs"):
            base = repo / sub
            for path in (base.rglob("*") if base.is_dir() else []):
                if not path.is_file() or path.is_symlink() or skip & set(path.relative_to(repo).parts):
                    continue
                if not inv.wanted(path.name, set(reg["scan_extensions"])):
                    continue
                try:
                    data = path.read_bytes()
                except OSError:
                    continue
                if not inv.is_text(data[:4096]):
                    continue
                found = inv.scan_text(data, patterns)
                if found:
                    hits[f"code/bloodbank/{path.relative_to(repo).as_posix()}"] = found
        report = inv.build_report(hits, reg)
        self.assertEqual(report["unclassified"], [])
        self.assertEqual(report["open"], [])


if __name__ == "__main__":
    unittest.main()
