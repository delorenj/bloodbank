"""Tests for ops/live/live-gate.py. Stdlib unittest; git runs against temp repos with a bare remote.

Run: python3 -m unittest discover -s ops/live -p 'test_live_gate.py'
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location("live_gate", Path(__file__).with_name("live-gate.py"))
lg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lg)

NOW = dt.datetime(2026, 12, 12, 9, 40, tzinfo=dt.timezone.utc)
MARK = "live-gate:I-16"
LEGS = ("published", "sidecar", "vault", "vault_created", "hook", "command")

SKILL = """---
name: artifact-service
---

# artifact-service

Intro sentence.
<!-- live-gate:I-16 begin -->
Read "Construction status" below.
<!-- live-gate:I-16 end -->

<!-- live-gate:I-16 begin -->
## Construction status

| Story | State |
| --- | --- |
| 5.6 | built |
<!-- live-gate:I-16 end -->

## Which path

- Making an artifact: publish.py.
<!-- live-gate:I-16 begin -->
- Building I-16: work the story.
<!-- live-gate:I-16 end -->

Last real line.
<!-- live-gate:I-16 begin -->
Note: the gate removes these blocks.
<!-- live-gate:I-16 end -->
"""

ATLAS = """# live-gate:I-16 begin
# Stale header: partial until the soak.
# live-gate:I-16 end
id: artifact-service
name: artifact-service
status: partial
summary: The one door.
"""

INITIATIVES = """# Initiatives

## I-15 Something else

**Outcome.** Other.

## I-16 Command-first artifacts: the event makes the artifact

**Outcome.** An artifact exists because a command asked for it.

## I-17 Next
"""


def iso(dt_value: dt.datetime) -> str:
    return dt_value.isoformat(timespec="seconds")


def state(streak_days=7.1, last_run_hours_ago=0.5, legs=None, resets=0):
    start = iso(NOW - dt.timedelta(days=streak_days))
    legs = legs if legs is not None else {n: {"zero_since": start, "last_ok": iso(NOW)} for n in LEGS}
    return {"version": 1, "zero_since": start if all(isinstance(v, dict) and v["zero_since"] for v in legs.values()) else None,
            "last_full_run": iso(NOW - dt.timedelta(hours=last_run_hours_ago)), "legs": legs, "resets": resets}


class Pure(unittest.TestCase):
    def test_strip_removes_every_block_and_the_marker_lines(self):
        out = lg.strip_marker_blocks(SKILL, MARK)
        self.assertNotIn("live-gate", out)
        for gone in ("Construction status", "Story | State", "Building I-16", "gate removes", 'Read "Construction'):
            self.assertNotIn(gone, out)
        for kept in ("Intro sentence.", "## Which path", "Making an artifact", "Last real line."):
            self.assertIn(kept, out)
        self.assertNotIn("\n\n\n", out)  # no double gap where a block sat between blank lines

    def test_strip_is_idempotent_and_a_noop_without_markers(self):
        once = lg.strip_marker_blocks(SKILL, MARK)
        self.assertEqual(lg.strip_marker_blocks(once, MARK), once)
        plain = "a\n\nb\n"
        self.assertEqual(lg.strip_marker_blocks(plain, MARK), plain)

    def test_strip_ignores_other_markers_and_refuses_an_unterminated_block(self):
        text = "x\n<!-- live-gate:I-99 begin -->\nkeep\n<!-- live-gate:I-99 end -->\n"
        self.assertEqual(lg.strip_marker_blocks(text, MARK), text)
        with self.assertRaises(lg.GateError):
            lg.strip_marker_blocks("a\n<!-- live-gate:I-16 begin -->\nb\n", MARK)

    def test_only_a_line_that_is_just_the_marker_counts(self):
        prose = ("Intro.\nDo not remove blocks marked `live-gate:I-16 begin` by hand; see live-gate:I-16 end below.\n"
                 "Use <!-- live-gate:I-16 begin --> in your page.\nTail.\n")
        self.assertEqual(lg.strip_marker_blocks(prose, MARK), prose)
        text = "a\n  # live-gate:I-16 begin\nX\n# live-gate:I-16 end  \nb\nlive-gate:I-16 begin\nY\nlive-gate:I-16 end\nc\n"
        self.assertEqual(lg.strip_marker_blocks(text, MARK), "a\nb\nc\n")
        with self.assertRaises(lg.GateError):  # a begin whose end is only inline prose is unterminated
            lg.strip_marker_blocks("<!-- live-gate:I-16 begin -->\nsee live-gate:I-16 end\n", MARK)

    def test_the_tracked_skill_and_atlas_files_strip_clean_with_the_strict_marker_match(self):
        for rel in ("code/skillex/all-skills/artifact-service/SKILL.md", "code/skillex/all-skills/artifacts/SKILL.md",
                    "code/33GOD/33god-platform/components/artifact-service.yaml"):
            path = Path.home() / rel
            if not path.exists():
                self.skipTest(f"{rel} not present")
            text = path.read_text()
            lines = [ln for ln in text.split("\n")]
            begins = sum(lg._marker_line(ln, MARK, "begin") for ln in lines)
            ends = sum(lg._marker_line(ln, MARK, "end") for ln in lines)
            self.assertEqual(begins, ends, rel)
            self.assertGreaterEqual(begins, 1, rel)
            self.assertNotIn(MARK, lg.strip_marker_blocks(text, MARK), rel)  # every mention was inside a block

    def test_atlas_flip_sets_live_adds_one_comment_and_stays_valid_yaml(self):
        gate = {"id": "artifact-service", "min_days": 7, "atlas_record": "x.yaml"}
        text = lg.strip_marker_blocks(ATLAS, MARK)
        out, changed = lg.flip_atlas(text, gate, 7.13, "2026-12-12")
        self.assertTrue(changed)
        self.assertTrue(out.startswith("# Flipped to live by the scripted live gate (artifact-service) on 2026-12-12: zero streak 7.1 days"))
        self.assertEqual(sum(1 for l in out.splitlines() if l.startswith("status:")), 1)
        lg.verify_live(out, "x.yaml")
        import yaml
        self.assertEqual(yaml.safe_load(out)["status"], "live")
        self.assertEqual(yaml.safe_load(out)["summary"], "The one door.")

    def test_atlas_flip_is_a_noop_when_already_live_and_refuses_a_missing_status(self):
        gate = {"id": "g", "min_days": 7, "atlas_record": "x.yaml"}
        text = "id: a\nstatus: live\n"
        self.assertEqual(lg.flip_atlas(text, gate, 8, "2026-12-13"), (text, False))
        with self.assertRaises(lg.GateError):
            lg.flip_atlas("id: a\n", gate, 8, "2026-12-13")
        with self.assertRaises(lg.GateError):
            lg.verify_live("id: a\nstatus: partial\n", "x.yaml")

    def test_atlas_flip_keeps_a_trailing_comment_out_of_the_value(self):
        gate = {"id": "g", "min_days": 7, "atlas_record": "x.yaml"}
        out, _ = lg.flip_atlas("id: a\nstatus: partial   # soak\nx: 1\n", gate, 7, "2026-12-12")
        lg.verify_live(out, "x.yaml")
        self.assertIn("\nstatus: live\n", out)

    def test_initiative_status_is_inserted_once_under_the_heading(self):
        gate = {"marker": MARK, "initiative": "I-16", "min_days": 7, "initiatives": "i.md",
                "initiative_heading": "## I-16 Command-first artifacts"}
        out, changed = lg.insert_complete(INITIATIVES, gate, 7.13, "2026-12-12")
        self.assertTrue(changed)
        lines = out.splitlines()
        at = next(i for i, l in enumerate(lines) if l.startswith("## I-16"))
        self.assertEqual(lines[at + 1], "")
        self.assertEqual(lines[at + 2], "<!-- live-gate:I-16 complete -->")
        self.assertTrue(lines[at + 3].startswith("**Status (2026-12-12, scripted live gate): complete.**"))
        self.assertEqual(lines[at + 4], "")
        self.assertTrue(lines[at + 5].startswith("**Outcome.**"))
        self.assertEqual(lg.insert_complete(out, gate, 8, "2026-12-13"), (out, False))
        with self.assertRaises(lg.GateError):
            lg.insert_complete("# nothing\n", gate, 7, "2026-12-12")


class GateFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.skill = self.tmp / "skills" / "artifact-service" / "SKILL.md"
        self.banner = self.tmp / "skills" / "artifacts" / "SKILL.md"
        self.atlas = self.tmp / "plat" / "artifact-service.yaml"
        self.init = self.tmp / "plat" / "initiatives.md"
        for path, text in ((self.skill, SKILL), (self.banner, "# artifacts\n\n> banner\n\n<!-- live-gate:I-16 begin -->\n> Soak note.\n<!-- live-gate:I-16 end -->\n\nrest\n"),
                           (self.atlas, ATLAS), (self.init, INITIATIVES)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.state_path = self.tmp / "streak.json"
        self.gate = {
            "id": "artifact-service", "initiative": "I-16", "streak_state": str(self.state_path), "min_days": 7,
            "max_state_age_hours": 3, "marker": MARK, "atlas_record": str(self.atlas), "initiatives": str(self.init),
            "initiative_heading": "## I-16 Command-first artifacts",
            "marker_files": [str(self.skill), str(self.banner), str(self.atlas), str(self.init)]}
        self.gate_path = self.tmp / "gate.json"
        self.gate_path.write_text(json.dumps(self.gate))

    def write_state(self, **kw):
        self.state_path.write_text(json.dumps(state(**kw)))

    def go(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = lg.main(["--gate", str(self.gate_path), *extra], now=NOW)
        return code, json.loads(out.getvalue())

    def snapshot(self):
        return {p: p.read_text() for p in (self.skill, self.banner, self.atlas, self.init)}


class Exits(GateFixture):
    def test_missing_state_exits_2(self):
        code, out = self.go("--apply")
        self.assertEqual(code, 2)
        self.assertIn("missing or unreadable", out["error"])

    def test_unparseable_state_exits_2(self):
        self.state_path.write_text("{nope")
        self.assertEqual(self.go()[0], 2)
        self.state_path.write_text(json.dumps({"zero_since": iso(NOW)}))  # no last_full_run
        self.assertEqual(self.go()[0], 2)

    def test_a_stale_state_exits_2_and_changes_nothing(self):
        self.write_state(last_run_hours_ago=5)
        before = self.snapshot()
        code, out = self.go("--apply", "--no-git")
        self.assertEqual(code, 2)
        self.assertIn("5.0h old", out["error"])
        self.assertEqual(self.snapshot(), before)

    def test_not_met_exits_0_names_the_streak_and_the_blockers_and_changes_nothing(self):
        start = iso(NOW - dt.timedelta(days=3.2))
        legs = {n: {"zero_since": start, "last_ok": iso(NOW)} for n in LEGS}
        legs["hook"] = {"zero_since": None, "last_ok": iso(NOW)}
        self.write_state(legs=legs, resets=2)
        before = self.snapshot()
        code, out = self.go("--apply", "--no-git")
        self.assertEqual(code, 0)
        self.assertFalse(out["met"])
        self.assertIn({"leg": "hook", "days": 0.0}, out["blocking"])
        self.assertEqual(len(out["blocking"]), len(LEGS))  # every leg is still under 7 days
        self.assertEqual((out["streak_days"], out["resets"]), (0.0, 2))
        self.assertEqual(self.snapshot(), before)

    def test_a_streak_just_under_the_gate_is_not_met(self):
        self.write_state(streak_days=6.99)
        code, out = self.go("--apply", "--no-git")
        self.assertEqual((code, out["met"]), (0, False))
        self.assertEqual(len(out["blocking"]), len(LEGS))

    def test_met_without_apply_prints_the_plan_and_writes_nothing(self):
        self.write_state(streak_days=7.1)
        before = self.snapshot()
        code, out = self.go()
        self.assertEqual(code, 0)
        self.assertTrue(out["met"])
        self.assertIs(out["applied"], False)
        self.assertEqual(sorted(Path(p).name for p in out["plan"]),
                         sorted(["SKILL.md", "SKILL.md", "artifact-service.yaml", "initiatives.md"]))
        self.assertEqual(self.snapshot(), before)

    def test_apply_no_git_flips_everything_and_a_rerun_is_a_noop(self):
        self.write_state(streak_days=7.1)
        code, out = self.go("--apply", "--no-git")
        self.assertEqual((code, out["applied"]), (0, True))
        self.assertNotIn("git", out)
        for path in (self.skill, self.banner, self.atlas):
            self.assertNotIn("live-gate", path.read_text(), path)
        import yaml
        self.assertEqual(yaml.safe_load(self.atlas.read_text())["status"], "live")
        self.assertIn("<!-- live-gate:I-16 complete -->", self.init.read_text())
        self.assertIn("## Which path", self.skill.read_text())
        after = self.snapshot()
        code, out = self.go("--apply", "--no-git")
        self.assertEqual((code, out["applied"]), (0, "no-op: already live"))
        self.assertEqual(self.snapshot(), after)

    def test_a_failed_step_exits_1_and_leaves_every_file_alone(self):
        self.write_state(streak_days=7.1)
        self.atlas.write_text(ATLAS.replace("status: partial\n", ""))
        before = self.snapshot()
        code, out = self.go("--apply", "--no-git")
        self.assertEqual(code, 1)
        self.assertIn("no top-level status", out["error"])
        self.assertEqual(self.snapshot(), before)  # nothing is written until every edit has been planned

    def test_a_gate_file_missing_fields_is_refused(self):
        bad = self.tmp / "bad.json"
        bad.write_text(json.dumps({"id": "x"}))
        with self.assertRaises(lg.GateError):
            lg.load_gate(bad)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(lg.main(["--gate", str(bad)]), 1)  # main reports it, no traceback
        self.assertIn("lacks", json.loads(out.getvalue())["error"])

    def test_gate_file_values_are_validated(self):
        for patch in ({"min_days": "7"}, {"max_state_age_hours": None}, {"min_days": True}, {"marker_files": "x"},
                      {"marker_files": [1]}, {"required_legs": "published"}):
            bad = self.tmp / "bad.json"
            bad.write_text(json.dumps({**self.gate, **patch}))
            with self.assertRaises(lg.GateError, msg=str(patch)):
                lg.load_gate(bad)
        bad.write_text("{nope")
        with self.assertRaises(lg.GateError):
            lg.load_gate(bad)
        good = self.tmp / "good.json"
        good.write_text(json.dumps({**self.gate, "min_days": 7.5, "required_legs": ["a"]}))
        self.assertEqual(lg.load_gate(good)["min_days"], 7.5)

    def test_the_tracked_gate_file_is_complete(self):
        gate = lg.load_gate(Path(__file__).with_name("live-gates") / "artifact-service.json")
        self.assertEqual((gate["initiative"], gate["min_days"], gate["max_state_age_hours"], gate["marker"]),
                         ("I-16", 7, 3, "live-gate:I-16"))
        self.assertEqual(len(gate["marker_files"]), 4)
        self.assertEqual(gate["runner"], "artifact-live-gate")
        self.assertIn("under construction", gate["complete_note"])

    def test_the_gate_requires_exactly_the_legs_the_reconciler_has(self):
        spec = importlib.util.spec_from_file_location("artifact_parity", Path(__file__).with_name("artifact-parity.py"))
        ap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ap)
        gate = lg.load_gate(Path(__file__).with_name("live-gates") / "artifact-service.json")
        self.assertEqual(gate["required_legs"], list(ap.ALL_LEGS))

    def test_real_update_streak_output_opens_the_gate_after_seven_days_and_not_before(self):
        spec = importlib.util.spec_from_file_location("artifact_parity", Path(__file__).with_name("artifact-parity.py"))
        ap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ap)
        gate = lg.load_gate(Path(__file__).with_name("live-gates") / "artifact-service.json")
        gate["streak_state"] = str(self.state_path)
        report = {"legs": {n: {"status": "ok", "missing": 0, "all_miss_ids": []} for n in ap.ALL_LEGS}}
        streak = ap.empty_streak()
        start = NOW - dt.timedelta(days=7, hours=2)
        for hour in range(0, 7 * 24 + 3):  # an hourly Candybar, every run clean
            ap.update_streak(streak, report, start + dt.timedelta(hours=hour), 6)
        self.state_path.write_text(json.dumps(streak))
        state_now = lg.read_state(gate, NOW)
        result = lg.evaluate(gate, state_now, NOW)
        self.assertTrue(result["met"], result)
        self.assertGreaterEqual(result["streak_days"], 7)
        early = lg.evaluate(gate, state_now, NOW - dt.timedelta(days=1))
        self.assertFalse(early["met"])

    def test_a_required_leg_missing_from_the_state_blocks_and_so_does_a_malformed_entry(self):
        legs = {n: {"zero_since": iso(NOW - dt.timedelta(days=8)), "last_ok": iso(NOW)} for n in LEGS}
        del legs["hook"]
        legs["vault"] = "oops"
        st = state(streak_days=8, legs=legs)
        gate = {**self.gate, "required_legs": list(LEGS)}
        out = lg.evaluate(gate, st, NOW)
        self.assertFalse(out["met"])
        self.assertIn({"leg": "hook", "days": 0.0, "reason": "missing"}, out["blocking"])
        self.assertIn({"leg": "vault", "days": 0.0, "reason": "malformed"}, out["blocking"])
        # without required_legs a missing leg is invisible, which is what the field is for
        self.assertTrue(lg.evaluate({k: v for k, v in gate.items() if k != "required_legs"},
                                    state(streak_days=8, legs={n: legs[n] for n in LEGS if n in ("published", "sidecar")}), NOW)["met"])

    def test_complete_note_and_runner_are_gate_fields_with_todays_text_as_defaults(self):
        block = lg.complete_block({**self.gate}, 7.1, "2026-12-12")[1]
        self.assertIn('removed the "under construction" notes from the skills and closed I-16', block)
        custom = lg.complete_block({**self.gate, "complete_note": "retired the beta banner"}, 7.1, "2026-12-12")[1]
        self.assertIn("retired the beta banner and closed I-16", custom)
        self.assertNotIn("under construction", custom)

    def test_verify_live_without_pyyaml_is_an_error_not_a_regex_guess(self):
        with mock.patch.dict("sys.modules", {"yaml": None}):
            with self.assertRaises(lg.GateError) as cm:
                lg.verify_live("status: live\n", "x.yaml")
        self.assertIn("PyYAML", str(cm.exception))


ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_CONFIG_COUNT": "1",
       "GIT_CONFIG_KEY_0": "protocol.file.allow", "GIT_CONFIG_VALUE_0": "always",
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def sh(cwd, *argv):
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, env={**os.environ, **ENV})
    if proc.returncode != 0:
        raise AssertionError(f"{' '.join(argv)} in {cwd}: {proc.stderr}")
    return proc.stdout.strip()


class GitLanding(GateFixture):
    """Real repos: a plain repo with a bare remote, and a superproject whose submodule holds the skills."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        t = self.tmp
        # plat: atlas + initiatives, plus an unrelated dirty file that must stay uncommitted
        sh(t, "git", "init", "-q", "--bare", "-b", "main", "plat.git")
        sh(t, "git", "clone", "-q", str(t / "plat.git"), "plat-seed")
        shutil_copy = lambda src, dst: (dst.parent.mkdir(parents=True, exist_ok=True), dst.write_text(src.read_text()))
        shutil_copy(self.atlas, t / "plat-seed" / "artifact-service.yaml")
        shutil_copy(self.init, t / "plat-seed" / "initiatives.md")
        (t / "plat-seed" / "other.txt").write_text("v1\n")
        sh(t / "plat-seed", "git", "add", "-A")
        sh(t / "plat-seed", "git", "commit", "-q", "-m", "seed")
        sh(t / "plat-seed", "git", "push", "-q", "-u", "origin", "HEAD:main")
        # the gate edits files inside a clone of plat: point the gate at it
        sh(t, "git", "clone", "-q", str(t / "plat.git"), "plat-work")
        self.atlas, self.init = t / "plat-work" / "artifact-service.yaml", t / "plat-work" / "initiatives.md"
        (t / "plat-work" / "other.txt").write_text("dirty, not ours\n")
        # skills (submodule) inside super
        sh(t, "git", "init", "-q", "--bare", "-b", "main", "skills.git")
        sh(t, "git", "clone", "-q", str(t / "skills.git"), "skills-seed")
        for name, src in (("artifact-service", self.skill), ("artifacts", self.banner)):
            (t / "skills-seed" / name).mkdir()
            (t / "skills-seed" / name / "SKILL.md").write_text(src.read_text())
        sh(t / "skills-seed", "git", "add", "-A")
        sh(t / "skills-seed", "git", "commit", "-q", "-m", "seed")
        sh(t / "skills-seed", "git", "push", "-q", "-u", "origin", "HEAD:main")
        sh(t, "git", "init", "-q", "--bare", "-b", "main", "super.git")
        sh(t, "git", "clone", "-q", str(t / "super.git"), "super-work")
        sh(t / "super-work", "git", "submodule", "add", "-q", str(t / "skills.git"), "all-skills")
        sh(t / "super-work", "git", "commit", "-q", "-m", "add submodule")
        sh(t / "super-work", "git", "push", "-q", "-u", "origin", "HEAD:main")
        self.skill = t / "super-work" / "all-skills" / "artifact-service" / "SKILL.md"
        self.banner = t / "super-work" / "all-skills" / "artifacts" / "SKILL.md"
        self.gate.update(atlas_record=str(self.atlas), initiatives=str(self.init),
                         marker_files=[str(self.skill), str(self.banner), str(self.atlas), str(self.init)])
        self.gate_path.write_text(json.dumps(self.gate))
        self.write_state(streak_days=7.1)

    def remote_show(self, bare, ref_path):
        return sh(self.tmp, "git", "--git-dir", str(self.tmp / bare), "show", f"main:{ref_path}")

    def test_commits_and_pushes_each_repo_and_bumps_the_gitlink(self):
        code, out = self.go("--apply")
        self.assertEqual(code, 0, out)
        t = self.tmp
        # 1. the skills repo (the submodule) has the stripped files on its remote
        self.assertNotIn("live-gate", self.remote_show("skills.git", "artifact-service/SKILL.md"))
        self.assertNotIn("live-gate", self.remote_show("skills.git", "artifacts/SKILL.md"))
        # 2. plat has atlas + initiatives on its remote, and only those
        self.assertIn("status: live", self.remote_show("plat.git", "artifact-service.yaml"))
        self.assertIn("complete -->", self.remote_show("plat.git", "initiatives.md"))
        self.assertEqual(self.remote_show("plat.git", "other.txt"), "v1")  # the dirty file was not swept in
        self.assertEqual((t / "plat-work" / "other.txt").read_text(), "dirty, not ours\n")
        # 3. the superproject's remote records the new submodule commit
        sub_head = sh(t / "super-work" / "all-skills", "git", "rev-parse", "HEAD")
        gitlink = sh(t, "git", "--git-dir", str(t / "super.git"), "ls-tree", "main", "all-skills").split()[2]
        self.assertEqual(gitlink, sub_head)
        self.assertEqual(sh(t, "git", "--git-dir", str(t / "skills.git"), "rev-parse", "main"), sub_head)
        repos = [Path(l["repo"]).name for g in out["git"] for l in g["landed"]]
        self.assertEqual(sorted(repos), sorted(["all-skills", "super-work", "plat-work"]))
        # 4. a rerun changes nothing and commits nothing
        head = sh(t, "git", "--git-dir", str(t / "plat.git"), "rev-parse", "main")
        code, out = self.go("--apply")
        self.assertEqual((code, out["applied"]), (0, "no-op: already live"))
        self.assertEqual(sh(t, "git", "--git-dir", str(t / "plat.git"), "rev-parse", "main"), head)

    def test_a_rejected_push_is_rebased_and_retried(self):
        t = self.tmp
        sh(t, "git", "clone", "-q", str(t / "plat.git"), "plat-other")
        (t / "plat-other" / "elsewhere.txt").write_text("someone else\n")
        sh(t / "plat-other", "git", "add", "-A")
        sh(t / "plat-other", "git", "commit", "-q", "-m", "concurrent")
        sh(t / "plat-other", "git", "push", "-q", "origin", "HEAD:main")
        code, out = self.go("--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("status: live", self.remote_show("plat.git", "artifact-service.yaml"))
        self.assertEqual(self.remote_show("plat.git", "elsewhere.txt"), "someone else")  # theirs survived

    def test_a_push_that_cannot_land_exits_1(self):
        sh(self.tmp / "plat-work", "git", "remote", "set-url", "origin", str(self.tmp / "nowhere.git"))
        code, out = self.go("--apply")
        self.assertEqual(code, 1)
        self.assertIn("git", out["error"])

    def test_a_rebase_conflict_is_aborted_and_exits_1(self):
        t = self.tmp
        sh(t, "git", "clone", "-q", str(t / "plat.git"), "plat-other")
        atlas = t / "plat-other" / "artifact-service.yaml"
        atlas.write_text("# someone else's header\n" + atlas.read_text())  # the gate prepends a line here too
        sh(t / "plat-other", "git", "commit", "-q", "-am", "concurrent header")
        sh(t / "plat-other", "git", "push", "-q", "origin", "HEAD:main")
        code, out = self.go("--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("rebase", out["error"])
        git_dir = t / "plat-work" / ".git"
        self.assertFalse((git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists())
        self.assertEqual((t / "plat-work" / "other.txt").read_text(), "dirty, not ours\n")  # autostash restored

    def test_unrelated_dirt_in_the_submodule_neither_blocks_the_flip_nor_the_noop_rerun(self):
        t = self.tmp
        sub = t / "super-work" / "all-skills"
        (sub / "scratch.txt").write_text("someone else's work in progress\n")
        code, out = self.go("--apply")
        self.assertEqual(code, 0, out)
        self.assertNotIn("live-gate", self.remote_show("skills.git", "artifact-service/SKILL.md"))
        gitlink = sh(t, "git", "--git-dir", str(t / "super.git"), "ls-tree", "main", "all-skills").split()[2]
        self.assertEqual(gitlink, sh(sub, "git", "rev-parse", "HEAD"))
        subject = sh(t, "git", "--git-dir", str(t / "super.git"), "log", "-1", "--format=%s", "main")
        self.assertEqual(subject.count(": bump "), 1, subject)
        code, out = self.go("--apply")  # dirt still there: the rerun is still a no-op, not "landed pending"
        self.assertEqual((code, out["applied"]), (0, "no-op: already live"), out)
        self.assertTrue((sub / "scratch.txt").exists())

    def test_a_first_apply_whose_push_failed_is_finished_by_the_rerun(self):
        t = self.tmp
        good = sh(t / "plat-work", "git", "remote", "get-url", "origin")
        sh(t / "plat-work", "git", "remote", "set-url", "origin", str(t / "nowhere.git"))
        code, out = self.go("--apply")
        self.assertEqual(code, 1, out)  # the files are written and committed locally, the push failed
        self.assertIn("status: live", self.atlas.read_text())
        self.assertNotIn("status: live", self.remote_show("plat.git", "artifact-service.yaml"))
        sh(t / "plat-work", "git", "remote", "set-url", "origin", good)  # the remote is fixed
        code, out = self.go("--apply")
        self.assertEqual((code, out["applied"]), (0, "landed pending"), out)
        self.assertIn("pending_git", out)
        self.assertIn("status: live", self.remote_show("plat.git", "artifact-service.yaml"))
        self.assertNotIn("live-gate", self.remote_show("skills.git", "artifact-service/SKILL.md"))
        sub_head = sh(t / "super-work" / "all-skills", "git", "rev-parse", "HEAD")
        gitlink = sh(t, "git", "--git-dir", str(t / "super.git"), "ls-tree", "main", "all-skills").split()[2]
        self.assertEqual(gitlink, sub_head)  # the gitlink bump landed too
        code, out = self.go("--apply")  # and now it really is a no-op
        self.assertEqual((code, out["applied"]), (0, "no-op: already live"))

    def test_uncommitted_target_files_from_a_crash_are_committed_by_the_rerun(self):
        self.go("--apply", "--no-git")  # the crash: files edited, nothing committed
        code, out = self.go("--apply")
        self.assertEqual((code, out["applied"]), (0, "landed pending"), out)
        self.assertIn("status: live", self.remote_show("plat.git", "artifact-service.yaml"))
        self.assertEqual(self.remote_show("plat.git", "other.txt"), "v1")
        code, out = self.go()  # a dry run reports a no-op once everything is landed
        self.assertEqual(out["applied"], "no-op: already live")

    def test_a_foreign_hunk_in_a_target_file_stops_the_flip_and_is_never_committed(self):
        t = self.tmp
        before = self.init.read_text()
        self.init.write_text(before + "\nOTHER AGENT WIP HUNK\n")
        code, out = self.go("--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("initiatives.md", out["error"])
        self.assertIn("did not write", out["error"])
        self.assertNotIn("status: live", self.atlas.read_text())  # nothing was edited
        self.assertNotIn("WIP HUNK", self.remote_show("plat.git", "initiatives.md"))
        self.assertIn("OTHER AGENT WIP HUNK", self.init.read_text())  # their work is untouched
        self.init.write_text(before)  # they commit or stash it: the gate goes through
        code, out = self.go("--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("status: live", self.remote_show("plat.git", "artifact-service.yaml"))

    def test_a_foreign_hunk_after_the_flip_is_not_swept_in_by_the_daily_rerun(self):
        code, out = self.go("--apply")
        self.assertEqual(code, 0, out)
        self.init.write_text(self.init.read_text() + "\nOTHER AGENT WIP HUNK\n")
        code, out = self.go("--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("did not write", out["error"])
        self.assertNotIn("WIP HUNK", self.remote_show("plat.git", "initiatives.md"))
        self.assertIn("OTHER AGENT WIP HUNK", self.init.read_text())

    def test_a_crash_rerun_does_not_commit_a_foreign_hunk_added_after_the_crash(self):
        self.go("--apply", "--no-git")  # the crash: our files written, journaled, not committed
        self.init.write_text(self.init.read_text() + "\nOTHER AGENT WIP HUNK\n")
        code, out = self.go("--apply")
        self.assertEqual(code, 1, out)
        self.assertNotIn("WIP HUNK", self.remote_show("plat.git", "initiatives.md"))

    def test_a_detached_submodule_pushes_to_its_default_branch_and_rebases_a_rejection(self):
        t = self.tmp
        sub = t / "super-work" / "all-skills"
        sh(sub, "git", "checkout", "-q", "--detach")  # what `git submodule update` leaves behind
        sh(sub, "git", "remote", "set-head", "origin", "main")
        self.assertEqual(lg.branch_of(sub, ENV), "main")
        sh(t, "git", "clone", "-q", str(t / "skills.git"), "skills-other")
        (t / "skills-other" / "elsewhere.txt").write_text("someone else\n")
        sh(t / "skills-other", "git", "add", "-A")
        sh(t / "skills-other", "git", "commit", "-q", "-m", "concurrent")
        sh(t / "skills-other", "git", "push", "-q", "origin", "HEAD:main")
        code, out = self.go("--apply")
        self.assertEqual(code, 0, out)
        self.assertNotIn("live-gate", self.remote_show("skills.git", "artifact-service/SKILL.md"))
        self.assertEqual(self.remote_show("skills.git", "elsewhere.txt"), "someone else")
        sub_head = sh(sub, "git", "rev-parse", "HEAD")
        self.assertEqual(sh(t, "git", "--git-dir", str(t / "skills.git"), "rev-parse", "main"), sub_head)
        gitlink = sh(t, "git", "--git-dir", str(t / "super.git"), "ls-tree", "main", "all-skills").split()[2]
        self.assertEqual(gitlink, sub_head)

    def test_branch_of_falls_back_to_main_with_no_origin_head(self):
        sub = self.tmp / "super-work" / "all-skills"
        sh(sub, "git", "checkout", "-q", "--detach")
        sh(sub, "git", "remote", "set-head", "origin", "-d")
        self.assertEqual(lg.branch_of(sub, ENV), "main")

    def test_a_target_path_through_a_symlink_resolves_relative_to_its_repo(self):
        link = self.tmp / "linkdir"
        link.symlink_to(self.tmp / "plat-work")
        got = lg.git_targets([link / "artifact-service.yaml"])
        self.assertEqual(list(got.values()), [["artifact-service.yaml"]])


if __name__ == "__main__":
    unittest.main()
