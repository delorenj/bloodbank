"""Tests for redeploy-landed.py: plan() covers every redeploy row of the story 2.5 matrix, apply() runs
against a fake System.

    python3 -m unittest discover -s ops/systemd -p 'test_redeploy_landed.py'
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("redeploy_landed", HERE / "redeploy-landed.py")
rl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rl)

SHARED = "/h/code/33GOD/bloodbank"
CLONE = "/h/code/bloodbank-loop"
BRIDGE = "/h/.config/systemd/user/bloodbank-artifact-service.service.d/loop-clone.conf"


def unit(name="bloodbank-artifact-service.service", active=True, entered=1000.0, newest=900.0,
         workdir=SHARED + "/services/artifact-service", dropins=(), dirty=None):
    return {"name": name, "active": active, "entered": entered, "newest": newest,
            "workdir": workdir, "dropins": list(dropins), "dirty": dirty}


def run_plan(u, landed=None):
    return rl.plan([u], {"shared": SHARED, "clone": CLONE, "landed": landed or {}})[0]


class Plan(unittest.TestCase):
    def test_bridge_landed_is_retired_and_restarted(self):
        u = unit(workdir=CLONE + "/services/artifact-service", dropins=[BRIDGE])
        s = run_plan(u, {u["name"]: (True, "clone HEAD abc1234 is in the shared checkout")})
        self.assertEqual((s["action"], s["dropin"], s["restart"]), ("retire-bridge", BRIDGE, True))

    def test_bridge_landed_but_stopped_is_not_started(self):
        u = unit(active=False, workdir=CLONE + "/services/artifact-service", dropins=[BRIDGE])
        s = run_plan(u, {u["name"]: (True, "identical")})
        self.assertEqual((s["action"], s["restart"]), ("retire-bridge", False))
        self.assertIn("not started", s["reason"])

    def test_bridge_not_landed_is_kept_with_the_reason(self):
        u = unit(workdir=CLONE + "/services/artifact-service", dropins=[BRIDGE])
        s = run_plan(u, {u["name"]: (False, "clone HEAD is not in the shared checkout and the subtree differs")})
        self.assertEqual(s["action"], "keep-bridge")
        self.assertIn("subtree differs", s["reason"])
        self.assertNotIn("dropin", s)

    def test_bridge_without_a_landing_check_is_kept(self):
        u = unit(workdir=CLONE + "/services/artifact-service", dropins=[BRIDGE])
        self.assertEqual(run_plan(u)["action"], "keep-bridge")

    def test_other_dropins_are_not_a_bridge(self):
        u = unit(dropins=["/h/.config/systemd/user/x.service.d/env.conf"])
        self.assertEqual(run_plan(u)["action"], "current")

    def test_stale_active_unit_is_restarted(self):
        self.assertEqual(run_plan(unit(entered=1000.0, newest=1500.0))["action"], "restart")

    def test_current_unit_is_left_alone(self):
        self.assertEqual(run_plan(unit(entered=1000.0, newest=1000.0))["action"], "current")
        self.assertEqual(run_plan(unit(entered=1000.0, newest=10.0))["action"], "current")

    def test_stopped_and_failed_units_are_never_started(self):
        # `active` is false for inactive and failed alike; newer code must not matter
        s = run_plan(unit(active=False, entered=None, newest=99999.0))
        self.assertEqual(s["action"], "skip-stopped")
        s = run_plan(unit(active=False, entered=1000.0, newest=99999.0, dirty="x"))
        self.assertEqual(s["action"], "skip-stopped")

    def test_stale_unit_with_a_dirty_shared_checkout_is_not_restarted(self):
        s = run_plan(unit(entered=1000.0, newest=1500.0, dirty="2 tracked file(s) under services/x modified"))
        self.assertEqual(s["action"], "dirty")
        self.assertIn("2 tracked file(s)", s["reason"])
        self.assertNotIn("dropin", s)

    def test_dirty_does_not_touch_a_current_unit(self):
        self.assertEqual(run_plan(unit(entered=1000.0, newest=900.0, dirty="mid-rebase"))["action"], "current")

    def test_landed_bridge_with_a_dirty_checkout_is_kept_with_the_reason(self):
        u = unit(workdir=CLONE + "/services/artifact-service", dropins=[BRIDGE],
                 dirty="the shared checkout is mid-rebase (rebase-merge)")
        s = run_plan(u, {u["name"]: (True, "clone HEAD abc1234 is in the shared checkout")})
        self.assertEqual(s["action"], "keep-bridge")
        self.assertIn("mid-rebase", s["reason"])
        self.assertNotIn("dropin", s)

    def test_dirty_is_not_a_failure_in_apply(self):
        fake = FakeSystem()
        results = rl.apply(rl.plan([unit(newest=5000.0, dirty="mid-rebase")],
                                   {"shared": SHARED, "clone": CLONE, "landed": {}}), fake)
        self.assertEqual((fake.calls, [r[3] for r in results]), ([], [True]))

    def test_unit_outside_the_shared_checkout_is_skipped(self):
        s = run_plan(unit(workdir="/h/elsewhere/svc"))
        self.assertEqual(s["action"], "skip-foreign")
        self.assertEqual(run_plan(unit(workdir=""))["action"], "skip-foreign")

    def test_sibling_prefix_is_not_inside_the_shared_checkout(self):
        self.assertEqual(run_plan(unit(workdir=SHARED + "-old/services/x"))["action"], "skip-foreign")

    def test_missing_times_do_not_restart(self):
        self.assertEqual(run_plan(unit(entered=None))["action"], "current")
        self.assertEqual(run_plan(unit(newest=None))["action"], "current")

    def test_one_line_per_unit_in_order(self):
        units = [unit("a.service"), unit("b.service", active=False), unit("c.service", newest=5000.0)]
        out = rl.plan(units, {"shared": SHARED, "clone": CLONE, "landed": {}})
        self.assertEqual([(s["unit"], s["action"]) for s in out],
                         [("a.service", "current"), ("b.service", "skip-stopped"), ("c.service", "restart")])


class FakeSystem:
    def __init__(self, restart_ok=True, reload_ok=True):
        self.calls, self.restart_ok, self.reload_ok = [], restart_ok, reload_ok

    def remove_dropin(self, path):
        self.calls.append(("remove", path))

    def daemon_reload(self):
        self.calls.append(("reload",))
        return self.reload_ok, "" if self.reload_ok else "reload boom"

    def restart(self, name):
        self.calls.append(("restart", name))
        return self.restart_ok, "" if self.restart_ok else "restart boom"


class Apply(unittest.TestCase):
    def steps(self):
        bridged = unit(workdir=CLONE + "/services/artifact-service", dropins=[BRIDGE])
        units = [bridged, unit("stale.service", newest=5000.0), unit("stopped.service", active=False),
                 unit("fine.service")]
        return rl.plan(units, {"shared": SHARED, "clone": CLONE, "landed": {bridged["name"]: (True, "landed")}})

    def test_apply_runs_each_action_and_never_starts_the_stopped_one(self):
        fake = FakeSystem()
        results = rl.apply(self.steps(), fake)
        self.assertEqual(fake.calls, [("remove", BRIDGE), ("reload",), ("restart", "bloodbank-artifact-service.service"),
                                      ("restart", "stale.service")])
        self.assertTrue(all(ok for *_, ok in results))
        self.assertNotIn(("restart", "stopped.service"), fake.calls)

    def test_a_failed_restart_is_reported(self):
        results = rl.apply(self.steps(), FakeSystem(restart_ok=False))
        self.assertEqual([r[3] for r in results], [False, False, True, True])
        self.assertIn("FAILED", results[1][2])

    def test_a_failed_reload_does_not_restart_the_bridged_unit(self):
        fake = FakeSystem(reload_ok=False)
        results = rl.apply(self.steps()[:1], fake)
        self.assertFalse(results[0][3])
        self.assertNotIn(("restart", "bloodbank-artifact-service.service"), fake.calls)


class Main(unittest.TestCase):
    """main() exit codes: 1 when a restart failed under --apply, 0 for a dry run of the same plan."""

    def run_main(self, argv, restart_ok):
        stale = unit("stale.service", workdir=str(Path(rl.DEFAULT_SHARED).expanduser().resolve()) + "/services/x",
                     newest=5000.0)

        class Fake(FakeSystem):
            def __init__(self, shared, clone):
                super().__init__(restart_ok=restart_ok)

            def units(self):
                return [stale]

            def landed(self, u):
                return False, "n/a"

        orig = rl.System
        rl.System = Fake
        try:
            with open(os.devnull, "w") as sink, unittest.mock.patch("sys.stdout", sink):
                return rl.main(argv)
        finally:
            rl.System = orig

    def test_failed_restart_exits_1(self):
        self.assertEqual(self.run_main(["--apply"], restart_ok=False), 1)

    def test_successful_apply_exits_0(self):
        self.assertEqual(self.run_main(["--apply"], restart_ok=True), 0)

    def test_dry_run_exits_0_and_restarts_nothing(self):
        self.assertEqual(self.run_main([], restart_ok=False), 0)


class Cmd:
    """A canned subprocess result."""

    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


class Units(unittest.TestCase):
    """System.units() parsing, with systemctl and git replaced by canned output."""

    def system(self, handler):
        sysm = rl.System(SHARED, CLONE)
        sysm._run = lambda cmd, cwd=None: handler(cmd)
        sysm.newest_tracked = lambda workdir, name='': 123.0
        sysm.dirty = lambda workdir, name='': None
        return sysm

    def test_parses_listing_and_show(self):
        shows = {
            "bloodbank-a.service": "WorkingDirectory=/h/code/33GOD/bloodbank/services/a\nActiveState=active\n"
                                   "ActiveEnterTimestamp=@1796435781\nDropInPaths=/d/env.conf /d/loop-clone.conf\n",
            "bloodbank-b.service": "WorkingDirectory=!/h/code/33GOD/bloodbank/services/b\nActiveState=failed\n"
                                   "ActiveEnterTimestamp=\nDropInPaths=\n",
        }

        def handler(cmd):
            if "list-unit-files" in cmd:
                return Cmd("bloodbank-b.service   enabled enabled\nbloodbank-a.service   enabled enabled\n")
            return Cmd(shows[cmd[3]])

        got = self.system(handler).units()
        self.assertEqual([u["name"] for u in got], ["bloodbank-a.service", "bloodbank-b.service"])
        a, b = got
        self.assertEqual((a["active"], a["entered"], a["dropins"], a["newest"], a["dirty"]),
                         (True, 1796435781.0, ["/d/env.conf", "/d/loop-clone.conf"], 123.0, None))
        self.assertEqual(a["workdir"], str(Path("/h/code/33GOD/bloodbank/services/a").resolve()))
        self.assertEqual((b["active"], b["entered"], b["dropins"]), (False, None, []))
        self.assertEqual(b["workdir"], str(Path("/h/code/33GOD/bloodbank/services/b").resolve()))  # "!" stripped

    def test_show_is_asked_for_unix_timestamps(self):
        seen = []

        def handler(cmd):
            seen.append(cmd)
            return Cmd("bloodbank-a.service enabled enabled\n" if "list-unit-files" in cmd else "ActiveState=active\n")

        self.system(handler).units()
        self.assertIn("--timestamp=unix", seen[1])

    def test_no_matching_units_is_an_empty_list(self):
        self.assertEqual(self.system(lambda cmd: Cmd("", returncode=1)).units(), [])

    def test_a_failing_list_unit_files_is_an_error_not_an_empty_list(self):
        sysm = self.system(lambda cmd: Cmd("", returncode=1, stderr="Failed to connect to user scope bus"))
        with self.assertRaises(rl.SystemdError) as cm:
            sysm.units()
        self.assertIn("user scope bus", str(cm.exception))

    def test_main_exits_2_and_prints_stderr_when_systemd_is_unreachable(self):
        import contextlib
        import io
        from unittest import mock
        err, out = io.StringIO(), io.StringIO()
        with mock.patch.object(rl.System, "_run", lambda self, cmd, cwd=None: Cmd("", 1, "no user bus")), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = rl.main(["--apply", "--shared", "/tmp", "--clone", "/tmp"])
        self.assertEqual((code, out.getvalue()), (2, ""))
        self.assertIn("no user bus", err.getvalue())

    def test_a_symlinked_working_directory_is_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp).resolve() / "shared"
            (real / "services" / "a").mkdir(parents=True)
            link = Path(tmp) / "link"
            link.symlink_to(real)
            sysm = rl.System(str(real), None)
            sysm._run = lambda cmd, cwd=None: (Cmd("bloodbank-a.service x x\n") if "list-unit-files" in cmd else
                                              Cmd(f"WorkingDirectory={link}/services/a\nActiveState=active\n"))
            sysm.newest_tracked = lambda w, name="": None
            sysm.dirty = lambda w, name="": None
            got = sysm.units()
            self.assertEqual(got[0]["workdir"], str(real / "services" / "a"))
            step = rl.plan(got, {"shared": str(real), "clone": None, "landed": {}})[0]
            self.assertNotEqual(step["action"], "skip-foreign")


class Restart(unittest.TestCase):
    def system(self, states):
        sysm = rl.System(SHARED, CLONE)
        sysm.SETTLE_S, sysm.GIVE_UP_S = 0.0, 3.0
        self.polls, queue = 0, list(states)

        def run(cmd, cwd=None):
            if "restart" in cmd:
                return Cmd("", 0)
            self.polls += 1
            return Cmd((queue.pop(0) if len(queue) > 1 else queue[0]) + "\n", 0)

        sysm._run = run
        return sysm

    def test_an_active_unit_after_the_settle_is_ok(self):
        from unittest import mock
        with mock.patch.object(rl.time, "sleep"):
            self.assertEqual(self.system(["active"]).restart("u.service"), (True, ""))

    def test_a_unit_that_comes_up_late_is_ok(self):
        from unittest import mock
        with mock.patch.object(rl.time, "sleep"):
            ok, _ = self.system(["activating", "activating", "active"]).restart("u.service")
        self.assertTrue(ok)

    def test_a_crash_looping_unit_is_a_failure(self):
        from unittest import mock
        for state in ("activating", "failed", "inactive"):
            with self.subTest(state), mock.patch.object(rl.time, "sleep"):
                ok, msg = self.system([state]).restart("u.service")
                self.assertFalse(ok)
                self.assertIn(state, msg)

    def test_a_refused_restart_is_a_failure_without_polling(self):
        sysm = rl.System(SHARED, CLONE)
        sysm._run = lambda cmd, cwd=None: Cmd("", 1, "Unit not found")
        self.assertEqual(sysm.restart("u.service"), (False, "Unit not found"))


def git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True).stdout.strip()


class Landing(unittest.TestCase):
    """System.landed() against two real throwaway repos (no systemd involved)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.shared, self.clone = root / "shared", root / "clone"
        self.shared.mkdir()
        git(self.shared, "init", "-q", "-b", "main")
        git(self.shared, "config", "user.email", "t@t")
        git(self.shared, "config", "user.name", "t")
        (self.shared / "services" / "svc").mkdir(parents=True)
        (self.shared / "services" / "svc" / "a.py").write_text("1\n")
        git(self.shared, "add", "-A")
        git(self.shared, "commit", "-qm", "base")
        subprocess.run(["git", "clone", "-q", str(self.shared), str(self.clone)], check=True)
        git(self.clone, "config", "user.email", "t@t")
        git(self.clone, "config", "user.name", "t")
        self.sys = rl.System(str(self.shared), str(self.clone))
        self.unit = {"workdir": str(self.clone / "services" / "svc")}

    def commit(self, repo, text, other=None):
        (repo / "services" / "svc" / "a.py").write_text(text)
        if other:
            (repo / "other.txt").write_text(other)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", text.strip())

    def test_clone_head_in_shared_history_is_landed(self):
        ok, why = self.sys.landed(self.unit)
        self.assertTrue(ok, why)

    def test_clone_ahead_with_a_different_subtree_is_not_landed(self):
        self.commit(self.clone, "2\n")
        ok, why = self.sys.landed(self.unit)
        self.assertFalse(ok)
        self.assertIn("differs", why)

    def test_identical_subtree_under_a_different_history_is_landed(self):
        self.commit(self.clone, "2\n", other="x")  # the clone has its own commit...
        self.commit(self.shared, "2\n", other="y")  # ...the shared checkout reached the same subtree otherwise
        ok, why = self.sys.landed(self.unit)
        self.assertTrue(ok, why)
        self.assertIn("identical", why)

    def test_workdir_outside_the_clone_is_not_landed(self):
        ok, _ = self.sys.landed({"workdir": "/nowhere/svc"})
        self.assertFalse(ok)

    def test_newest_tracked_ignores_untracked_files(self):
        wd = self.shared / "services" / "svc"
        base = os.stat(wd / "a.py").st_mtime
        junk = wd / "junk.log"
        junk.write_text("x")
        os.utime(junk, (base + 500, base + 500))
        self.assertEqual(self.sys.newest_tracked(str(wd)), base)
        os.utime(wd / "a.py", (base + 100, base + 100))
        self.assertEqual(self.sys.newest_tracked(str(wd)), base + 100)
        self.assertIsNone(self.sys.newest_tracked(str(self.shared / "missing")))

    def test_dirty_reports_tracked_modifications_under_the_subtree_only(self):
        wd = str(self.shared / "services" / "svc")
        self.assertIsNone(self.sys.dirty(wd))
        (self.shared / "untracked.txt").write_text("x")
        (self.shared / "services" / "svc" / "new.txt").write_text("x")  # untracked: ignored
        self.assertIsNone(self.sys.dirty(wd))
        (self.shared / "services" / "svc" / "a.py").write_text("edited\n")
        self.assertIn("1 tracked file(s) under services/svc", self.sys.dirty(wd))
        git(self.shared, "checkout", "--", ".")
        (self.shared / "other.txt").write_text("a\n")
        git(self.shared, "add", "other.txt")
        git(self.shared, "commit", "-qm", "other")
        (self.shared / "other.txt").write_text("b\n")  # modified, but outside the unit's subtree
        self.assertIsNone(self.sys.dirty(wd))

    def test_dirty_for_a_bridged_unit_looks_at_the_same_subtree_in_the_shared_checkout(self):
        (self.shared / "services" / "svc" / "a.py").write_text("edited\n")
        self.assertIn("services/svc", self.sys.dirty(str(self.clone / "services" / "svc")))

    def test_dirty_when_the_shared_checkout_is_mid_rebase(self):
        wd = str(self.shared / "services" / "svc")
        (self.shared / ".git" / "rebase-merge").mkdir()
        self.assertIn("mid-rebase", self.sys.dirty(wd))
        (self.shared / ".git" / "rebase-merge").rmdir()
        (self.shared / ".git" / "rebase-apply").mkdir()
        self.assertIn("rebase-apply", self.sys.dirty(wd))

    def test_dirty_of_a_foreign_or_empty_workdir_is_none(self):
        self.assertIsNone(self.sys.dirty(""))
        self.assertIsNone(self.sys.dirty("/nowhere/svc"))

    # --- a unit's code outside its WorkingDirectory (finding: epic 2 gate) ---

    NAME = "bloodbank-svc.service"

    def watch(self, *rels):
        patcher = unittest.mock.patch.dict(rl.WATCH, {self.NAME: tuple(rels)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for rel in rels:
            (self.shared / rel).mkdir(parents=True, exist_ok=True)
            (self.shared / rel / "dep.py").write_text("1\n")
        git(self.shared, "add", "-A")
        git(self.shared, "commit", "-qm", "deps")

    def test_a_dependency_newer_than_the_process_is_newer_code(self):
        self.watch("services/dep")
        wd = str(self.shared / "services" / "svc")
        own = os.stat(Path(wd) / "a.py").st_mtime
        dep = self.shared / "services" / "dep" / "dep.py"
        os.utime(dep, (own + 900, own + 900))
        self.assertEqual(self.sys.newest_tracked(wd, self.NAME), own + 900)
        self.assertEqual(self.sys.newest_tracked(wd), own)  # a unit with no WATCH row sees only its own tree
        step = rl.plan([{"name": self.NAME, "active": True, "entered": own + 10, "workdir": wd, "dropins": [],
                         "newest": self.sys.newest_tracked(wd, self.NAME), "dirty": None}],
                       {"shared": str(self.shared), "clone": str(self.clone), "landed": {}})[0]
        self.assertEqual(step["action"], "restart")  # only the dependency changed

    def test_an_untracked_or_missing_dependency_is_ignored(self):
        self.watch("services/dep")
        rl.WATCH[self.NAME] = ("services/dep", "services/not-there")
        wd = str(self.shared / "services" / "svc")
        junk = self.shared / "services" / "dep" / "junk.log"
        junk.write_text("x")
        own = os.stat(Path(wd) / "a.py").st_mtime
        os.utime(junk, (own + 500, own + 500))
        self.assertNotEqual(self.sys.newest_tracked(wd, self.NAME), own + 500)

    def test_a_modified_dependency_holds_the_unit_as_dirty(self):
        self.watch("services/dep", "schemas/x")
        wd = str(self.shared / "services" / "svc")
        self.assertIsNone(self.sys.dirty(wd, self.NAME))
        (self.shared / "schemas" / "x" / "dep.py").write_text("edited\n")
        why = self.sys.dirty(wd, self.NAME)
        self.assertIn("schemas/x", why)
        self.assertIsNone(self.sys.dirty(wd))  # not watched by a unit without the row

    def test_a_bridged_unit_watches_the_dependency_in_the_clone_root_and_checks_it_in_the_shared_one(self):
        self.watch("services/dep")
        git(self.clone, "pull", "-q")
        (self.shared / "services" / "dep" / "dep.py").write_text("edited\n")
        self.assertIn("services/dep", self.sys.dirty(str(self.clone / "services" / "svc"), self.NAME))

    def test_every_artifact_unit_that_imports_the_validator_watches_it_and_the_schemas(self):
        for name in ("bloodbank-artifact-service.service", "bloodbank-artifact-sidecar.service",
                     "bloodbank-artifact-vault-projector.service"):
            rows = rl.WATCH[name]
            self.assertIn("services/agent-hooks/core", rows, name)
            self.assertIn("schemas/bloodbank/project", rows, name)
        self.assertIn("ops/systemd/artifact-vault-projector", rl.WATCH["bloodbank-artifact-vault-projector.service"])
        for name, rows in rl.WATCH.items():
            for rel in rows:  # every row exists in this checkout, so a typo cannot silently watch nothing
                self.assertTrue((HERE.parents[1] / rel).exists(), f"{name}: {rel}")

    def test_remove_dropin_removes_an_empty_directory_only(self):
        d = Path(self.tmp.name) / "x.service.d"
        d.mkdir()
        (d / "loop-clone.conf").write_text("[Service]\n")
        (d / "env.conf").write_text("[Service]\n")
        self.sys.remove_dropin(str(d / "loop-clone.conf"))
        self.assertTrue(d.exists())
        self.sys.remove_dropin(str(d / "env.conf"))
        self.assertFalse(d.exists())


class LandingScript(unittest.TestCase):
    """The landing hook must live in a script started by path, before the run and after the push."""

    def test_epic_script_calls_the_landed_script_before_the_run_and_after_the_push(self):
        text = (HERE.parent / "bmad-loop-epic.sh").read_text()
        call = 'ops/bmad-loop-landed.sh" "$DST"'
        self.assertEqual(text.count(call), 2)
        first, last = text.index(call), text.rindex(call)
        self.assertLess(first, text.index("bmad-loop run"))
        self.assertGreater(last, text.index("git push"))
        self.assertNotIn("redeploy-landed.py", text)  # the call itself is in the fresh-read script

    def test_landed_script_pulls_then_applies_and_never_fails_the_caller(self):
        text = (HERE.parent / "bmad-loop-landed.sh").read_text()
        self.assertLess(text.index("pull"), text.index("redeploy-landed.py --apply"))
        self.assertEqual(text.count("|| true"), 3)  # pull, redeploy, hold dismissal: none may fail the caller
        self.assertLess(text.index("redeploy-landed.py --apply"), text.index("--hold-dismiss-workdir"))
        subprocess.run(["bash", "-n", str(HERE.parent / "bmad-loop-landed.sh")], check=True)


if __name__ == "__main__":
    unittest.main()
