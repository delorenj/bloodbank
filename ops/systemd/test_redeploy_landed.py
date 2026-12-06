"""Tests for redeploy-landed.py: plan() covers every redeploy row of the story 2.5 matrix, apply() runs
against a fake System.

    python3 -m unittest discover -s ops/systemd -p 'test_redeploy_landed.py'
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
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


def show_block(name, workdir="", active="active", entered="@1796435781", dropins="", execs=(), type_="simple",
               reload="no"):
    lines = [f"Id={name}", f"Type={type_}", f"WorkingDirectory={workdir}", f"ActiveState={active}",
             f"ActiveEnterTimestamp={entered}", f"DropInPaths={dropins}", f"NeedDaemonReload={reload}"]
    lines += ["ExecStart={ path=%s ; argv[]=%s ; ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; "
              "code=(null) ; status=0/0 }" % (argv.split()[0], argv) for argv in execs]
    return "\n".join(lines) + "\n"


class Units(unittest.TestCase):
    """System.units(): every --user service whose code is in the shared checkout or the clone, from one
    list-unit-files and one batched `systemctl show`, with systemctl and git replaced by canned output."""

    def system(self, handler, shared=SHARED, clone=CLONE):
        sysm = rl.System(shared, clone)
        sysm._run = lambda cmd, cwd=None: handler(cmd)
        sysm.newest_tracked = lambda workdir, name='': 123.0
        sysm.dirty = lambda workdir, name='': None
        return sysm

    def listing_and_show(self, blocks, names=None):
        names = names or [b.split("\n", 1)[0][3:] for b in blocks]
        seen = []

        def handler(cmd):
            seen.append(cmd)
            if "list-unit-files" in cmd:
                return Cmd("".join(f"{n}   enabled enabled\n" for n in names))
            return Cmd("\n".join(blocks))
        return handler, seen

    def test_parses_listing_and_show(self):
        handler, _ = self.listing_and_show([
            show_block("bloodbank-a.service", "/h/code/33GOD/bloodbank/services/a",
                       dropins="/d/env.conf /d/loop-clone.conf"),
            show_block("bloodbank-b.service", "!/h/code/33GOD/bloodbank/services/b", active="failed", entered=""),
        ], names=["bloodbank-b.service", "bloodbank-a.service"])
        got = self.system(handler).units()
        self.assertEqual([u["name"] for u in got], ["bloodbank-a.service", "bloodbank-b.service"])
        a, b = got
        self.assertEqual((a["active"], a["entered"], a["dropins"], a["newest"], a["dirty"], a["source"]),
                         (True, 1796435781.0, ["/d/env.conf", "/d/loop-clone.conf"], 123.0, None, "WorkingDirectory"))
        self.assertEqual(a["workdir"], str(Path("/h/code/33GOD/bloodbank/services/a").resolve()))
        self.assertEqual((b["active"], b["entered"], b["dropins"]), (False, None, []))
        self.assertEqual(b["workdir"], str(Path("/h/code/33GOD/bloodbank/services/b").resolve()))  # "!" stripped

    def test_every_user_unit_is_considered_in_one_show_call_not_only_bloodbank_ones(self):
        handler, seen = self.listing_and_show([
            show_block("hook-hub.service", "!/h", execs=["/usr/bin/python3 " + SHARED + "/services/hook-hub/hub.py"]),
            show_block("pipewire.service", "!/h", execs=["/usr/bin/pipewire"]),
            show_block("bloodbank-x.service", SHARED + "/services/x"),
        ], names=["hook-hub.service", "pipewire.service", "bloodbank-x.service", "getty@.service"])
        got = self.system(handler).units()
        self.assertEqual(sorted(u["name"] for u in got), ["bloodbank-x.service", "hook-hub.service"])
        listing, show = seen
        self.assertIn("--type=service", listing)
        self.assertNotIn("bloodbank-*.service", listing)
        self.assertIn("--timestamp=unix", show)
        self.assertIn("pipewire.service", show)
        self.assertNotIn("getty@.service", show)  # a template has no state of its own
        hub = next(u for u in got if u["name"] == "hook-hub.service")
        self.assertEqual((hub["workdir"], hub["source"]),
                         (str(Path(SHARED + "/services/hook-hub").resolve()), "ExecStart"))

    def test_a_unit_running_clone_code_without_a_working_directory_is_found(self):
        handler, _ = self.listing_and_show([
            show_block("hook-hub.service", "!/h", dropins="/d/hook-hub.service.d/loop-clone.conf",
                       execs=["/usr/bin/python3 " + CLONE + "/services/hook-hub/hub.py"])])
        (u,) = self.system(handler).units()
        self.assertEqual(u["workdir"], str(Path(CLONE + "/services/hook-hub").resolve()))

    def test_a_foreign_unit_with_a_bridge_drop_in_is_still_reported(self):
        handler, _ = self.listing_and_show([show_block("odd.service", "/elsewhere", dropins="/d/loop-clone.conf")])
        (u,) = self.system(handler).units()
        self.assertEqual(rl.plan([u], {"shared": SHARED, "clone": CLONE, "landed": {}})[0]["action"], "keep-bridge")

    def test_type_and_pending_daemon_reload_are_read(self):
        handler, _ = self.listing_and_show([show_block("s.service", SHARED + "/x", type_="oneshot", reload="yes")])
        (u,) = self.system(handler).units()
        self.assertEqual((u["type"], u["need_reload"]), ("oneshot", True))

    def test_no_matching_units_is_an_empty_list(self):
        self.assertEqual(self.system(lambda cmd: Cmd("", returncode=1)).units(), [])

    def test_a_failing_list_unit_files_is_an_error_not_an_empty_list(self):
        sysm = self.system(lambda cmd: Cmd("", returncode=1, stderr="Failed to connect to user scope bus"))
        with self.assertRaises(rl.SystemdError) as cm:
            sysm.units()
        self.assertIn("user scope bus", str(cm.exception))

    def test_a_failing_show_is_an_error(self):
        def handler(cmd):
            return Cmd("a.service enabled enabled\n") if "list-unit-files" in cmd else Cmd("", 1, "no bus")
        with self.assertRaises(rl.SystemdError):
            self.system(handler).units()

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
            handler, _ = self.listing_and_show([show_block("bloodbank-a.service", f"{link}/services/a")])
            sysm = self.system(handler, shared=str(real), clone=None)
            got = sysm.units()
            self.assertEqual(got[0]["workdir"], str(real / "services" / "a"))
            step = rl.plan(got, {"shared": str(real), "clone": None, "landed": {}})[0]
            self.assertNotEqual(step["action"], "skip-foreign")


class CodeTree(unittest.TestCase):
    """code_tree(): the WorkingDirectory when it is in a checkout, else the ExecStart script's directory."""

    ROOTS = (SHARED, CLONE)

    def test_working_directory_in_the_checkout_wins(self):
        self.assertEqual(rl.code_tree(SHARED + "/services/a", ["/usr/bin/python3", SHARED + "/services/b/x.py"],
                                      self.ROOTS), (SHARED + "/services/a", "WorkingDirectory"))

    def test_no_working_directory_uses_the_script_directory(self):
        # hook-hub.service: ExecStart=/usr/bin/python3 %h/.../services/hook-hub/hub.py, no WorkingDirectory
        for workdir in ("", "/h", "/"):
            self.assertEqual(rl.code_tree(workdir, ["/usr/bin/python3", SHARED + "/services/hook-hub/hub.py"],
                                          self.ROOTS), (SHARED + "/services/hook-hub", "ExecStart"))

    def test_the_clone_counts_for_a_bridged_unit(self):
        self.assertEqual(rl.code_tree("/h", ["/usr/bin/python3", CLONE + "/services/hook-hub/hub.py"], self.ROOTS)[0],
                         CLONE + "/services/hook-hub")

    def test_a_directory_argument_is_its_own_tree(self):
        tree = rl.code_tree("/h", ["/x/uv", "run", SHARED + "/services/s"], self.ROOTS,
                            is_dir=lambda p: p == SHARED + "/services/s")
        self.assertEqual(tree, (SHARED + "/services/s", "ExecStart"))

    def test_nothing_in_a_checkout_is_no_tree(self):
        self.assertEqual(rl.code_tree("/h", ["/usr/bin/pipewire", "--env-file=" + SHARED + "/x.env"], self.ROOTS),
                         (None, "none"))
        self.assertEqual(rl.code_tree("", [], self.ROOTS), (None, "none"))
        self.assertEqual(rl.code_tree(SHARED + "-old/x", [SHARED + "-old/x/a.py"], self.ROOTS), (None, "none"))

    def test_exec_argv_reads_every_exec_start_line(self):
        values = [show_block("u", execs=["/usr/bin/python3 /a/session_capture.py sweep"]).splitlines()[-1][10:],
                  show_block("u", execs=["/usr/bin/python3 /a/jot_flush.py sweep"]).splitlines()[-1][10:]]
        self.assertEqual(rl.exec_argv(values), ["/usr/bin/python3", "/a/session_capture.py", "sweep",
                                                "/usr/bin/python3", "/a/jot_flush.py", "sweep"])
        self.assertEqual(rl.exec_argv([]), [])

    def test_parse_show_splits_units_and_keeps_repeated_exec_start(self):
        text = show_block("a.service", execs=["/bin/a 1", "/bin/a 2"]) + "\n" + show_block("b.service")
        a, b = rl.parse_show(text)
        self.assertEqual((a["Id"], len(a["ExecStart"]), b["Id"], b.get("ExecStart", [])),
                         ("a.service", 2, "b.service", []))


class NewPlanRows(unittest.TestCase):
    def test_a_oneshot_unit_is_never_restarted(self):
        s = run_plan(unit(newest=5000.0) | {"type": "oneshot"})
        self.assertEqual(s["action"], "skip-oneshot")

    def test_a_pending_daemon_reload_rides_on_the_restart(self):
        s = run_plan(unit(newest=5000.0) | {"need_reload": True})
        self.assertEqual((s["action"], s["reload"]), ("restart", True))
        self.assertFalse(run_plan(unit(newest=5000.0))["reload"])

    def test_apply_reloads_once_before_the_first_restart_that_needs_it(self):
        units = [unit("a.service", newest=5000.0) | {"need_reload": True},
                 unit("b.service", newest=5000.0) | {"need_reload": True}, unit("c.service", newest=5000.0)]
        fake = FakeSystem()
        rl.apply(rl.plan(units, {"shared": SHARED, "clone": CLONE, "landed": {}}), fake)
        self.assertEqual(fake.calls, [("reload",), ("restart", "a.service"), ("restart", "b.service"),
                                      ("restart", "c.service")])

    def test_a_failed_reload_fails_the_restart_it_was_for(self):
        fake = FakeSystem(reload_ok=False)
        results = rl.apply(rl.plan([unit("a.service", newest=5000.0) | {"need_reload": True}],
                                   {"shared": SHARED, "clone": CLONE, "landed": {}}), fake)
        self.assertEqual((fake.calls, results[0][3]), ([("reload",)], False))

    def test_a_self_reloading_daemon_is_current_although_systemd_saw_no_restart(self):
        s = run_plan(unit(newest=5000.0) | {"self_reloads": True})
        self.assertEqual(s["action"], "current")
        self.assertIn("hotreload", s["reason"])
        self.assertTrue({"asm-orcapaint.service", "asm-tabpaint.service"} <= rl.SELF_RELOADING)

    def test_skip_foreign_names_where_the_code_tree_came_from(self):
        s = run_plan(unit(workdir="/h/elsewhere") | {"source": "ExecStart"})
        self.assertIn("ExecStart", s["reason"])


class HookHubWatch(unittest.TestCase):
    """hook-hub runs services/hook-hub/hub.py with no WorkingDirectory and imports from services/agent-hooks."""

    def test_every_module_the_hub_imports_from_outside_its_tree_is_watched(self):
        repo = HERE.parents[1]
        hub_dir = repo / "services" / "hook-hub"
        probe = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(hub_dir)!r})\n"
            "import hub, orca_retirement\n"  # orca_retirement: imported by dispatch on first use
            f"sys.path.insert(0, {str(repo / 'services' / 'agent-hooks')!r})\n"
            # imported inside functions the hub calls: direct_owner_present -> codex_native,
            # the installed-inventory collector -> cli_paths (sync.py is reloaded per collection)
            "import codex_native, cli_paths\n"
            "print(json.dumps([getattr(m, '__file__', None) for m in list(sys.modules.values())]))\n")
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "HOOK_HUB_LOG": f"{tmp}/hub.log", "XDG_STATE_HOME": tmp}
            out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=env, check=True,
                                 stdin=subprocess.DEVNULL, timeout=60)
        import json as _json
        loaded = {str(Path(f).resolve()) for f in _json.loads(out.stdout) if f}
        outside = sorted(f for f in loaded if rl._under(f, str(repo)) and not rl._under(f, str(hub_dir)))
        self.assertTrue(outside, "the probe should load agent-hooks modules")
        rows = [str(repo / rel) for rel in rl.WATCH["hook-hub.service"]]
        unwatched = [f for f in outside if not any(f == r or rl._under(f, r) for r in rows)]
        self.assertEqual(unwatched, [], "hook-hub imports these once and would keep running stale copies")


class TargetWatchWatch(unittest.TestCase):
    """target-watch-match and -sink run services/target-watch/.venv/bin/target-watch from the checkout and
    import the validator (services/agent-hooks/core) once, and read the schemas tree, from the same checkout."""

    UNITS = ("target-watch-match.service", "target-watch-sink.service")

    def test_every_module_target_watch_loads_from_outside_its_tree_is_watched(self):
        repo = HERE.parents[1]
        tw_dir = repo / "services" / "target-watch"
        probe = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(tw_dir)!r})\n"
            "from target_watch import envelope\n"
            "envelope._validator()\n"  # what match_service.py and sink.py call on every envelope
            "print(json.dumps([getattr(m, '__file__', None) for m in list(sys.modules.values())]))\n")
        out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True,
                             stdin=subprocess.DEVNULL, timeout=60)
        import json as _json
        loaded = {str(Path(f).resolve()) for f in _json.loads(out.stdout) if f}
        outside = sorted(f for f in loaded if rl._under(f, str(repo)) and not rl._under(f, str(tw_dir)))
        self.assertTrue(outside, "the probe should load agent-hooks modules")
        for name in self.UNITS:
            rows = [str(repo / rel) for rel in rl.WATCH[name]]
            unwatched = [f for f in outside if not any(f == r or rl._under(f, r) for r in rows)]
            self.assertEqual(unwatched, [], f"{name} imports these once and would keep running stale copies")

    def test_both_units_watch_the_schema_tree_they_index_and_validate_against(self):
        for name in self.UNITS:
            self.assertIn("schemas", rl.WATCH[name], name)  # xsender.py scans it; core.validate loads its JSON

    def test_a_landing_that_touches_only_the_validator_restarts_both_units(self):
        repo = HERE.parents[1]
        for name in self.UNITS:
            watched = rl.WATCH[name]
            self.assertTrue(any(rl._under("services/agent-hooks/core/validate.py", rel) for rel in watched), name)
            self.assertTrue(any(rl._under("schemas/bloodbank/project/x.json", rel) for rel in watched), name)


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

    def test_a_watched_file_counts_like_a_watched_tree(self):
        (self.shared / "services" / "dep").mkdir(parents=True)
        (self.shared / "services" / "dep" / "one.py").write_text("1\n")
        (self.shared / "services" / "dep" / "other.py").write_text("1\n")
        git(self.shared, "add", "-A")
        git(self.shared, "commit", "-qm", "dep files")
        patcher = unittest.mock.patch.dict(rl.WATCH, {self.NAME: ("services/dep/one.py",)})
        patcher.start()
        self.addCleanup(patcher.stop)
        wd = str(self.shared / "services" / "svc")
        own = os.stat(Path(wd) / "a.py").st_mtime
        os.utime(self.shared / "services" / "dep" / "one.py", (own - 5, own - 5))
        os.utime(self.shared / "services" / "dep" / "other.py", (own + 700, own + 700))  # not watched
        self.assertEqual(self.sys.newest_tracked(wd, self.NAME), own)
        os.utime(self.shared / "services" / "dep" / "one.py", (own + 900, own + 900))
        self.assertEqual(self.sys.newest_tracked(wd, self.NAME), own + 900)
        self.assertIsNone(self.sys.dirty(wd, self.NAME))
        (self.shared / "services" / "dep" / "one.py").write_text("edited\n")
        self.assertIn("services/dep/one.py", self.sys.dirty(wd, self.NAME))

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


class WatchCoverage(unittest.TestCase):
    """DW-23: WATCH is hand-kept, so the code itself is checked against it."""

    def fake_repo(self, with_core=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        core = root / "services" / "agent-hooks" / "core"
        core.mkdir(parents=True)
        (core / "validate.py").write_text("def validate_envelope(e):\n    pass\n")
        (core / "envelope.py").write_text("from .validate import validate_envelope\n")
        (core / "nats_publish.py").write_text("import queue\n")
        (root / "schemas").mkdir()
        return root

    def service(self, root, name, source, filename="main.py"):
        d = root / "services" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / filename).write_text(source)
        return d

    def test_a_service_importing_core_validate_needs_core_and_schemas(self):
        root = self.fake_repo()
        d = self.service(root, "svc", "import sys\nfrom core.validate import validate_envelope\n")
        gaps = rl.unwatched(str(root), str(d), "svc.service", {})
        self.assertEqual([g[0] for g in gaps], ["schemas", "services/agent-hooks/core"])

    def test_core_envelope_reaches_the_schemas_through_its_own_import_of_validate(self):
        root = self.fake_repo()
        d = self.service(root, "svc", "from core import envelope\n")
        self.assertEqual([g[0] for g in rl.unwatched(str(root), str(d), "x.service", {})],
                         ["schemas", "services/agent-hooks/core"])

    def test_core_nats_publish_alone_does_not_reach_the_schemas(self):
        root = self.fake_repo()
        d = self.service(root, "svc", "from core.nats_publish import publish\n")
        self.assertEqual([g[0] for g in rl.unwatched(str(root), str(d), "x.service", {})],
                         ["services/agent-hooks/core"])

    def test_aliased_parenthesised_and_continued_core_imports_are_all_seen(self):
        both = ["schemas", "services/agent-hooks/core"]
        for source in ("from core import validate as v\n",
                       "from core import (\n    validate,\n)\n",
                       "from core import (\n    nats_publish as np,\n    validate as v,\n)\n",
                       "from core.validate import (\n    validate_envelope,\n)\n",
                       "import core.validate as v\n",
                       "from core import \\\n    validate\n",
                       "def f():\n    from core import validate as v\n"):
            root = self.fake_repo()
            d = self.service(root, "svc", source)
            self.assertEqual([g[0] for g in rl.unwatched(str(root), str(d), "x.service", {})], both, source)

    def test_a_parenthesised_core_import_of_a_module_without_validate_is_core_only(self):
        root = self.fake_repo()
        d = self.service(root, "svc", "from core import (\n    nats_publish,\n)\n")
        self.assertEqual([g[0] for g in rl.unwatched(str(root), str(d), "x.service", {})],
                         ["services/agent-hooks/core"])

    def test_a_core_module_reaches_validate_through_an_aliased_or_parenthesised_relative_import(self):
        for body in ("from .validate import validate_envelope as v\n",
                     "from . import (\n    validate,\n)\n",
                     "from . import validate as v\n"):
            root = self.fake_repo()
            (root / "services" / "agent-hooks" / "core" / "envelope.py").write_text(body)
            d = self.service(root, "svc", "from core import envelope\n")
            self.assertEqual([g[0] for g in rl.unwatched(str(root), str(d), "x.service", {})],
                             ["schemas", "services/agent-hooks/core"], body)

    def test_a_file_that_does_not_parse_still_gets_the_line_regex(self):
        root = self.fake_repo()
        d = self.service(root, "svc", "from core.validate import x\nthis is not python (\n")
        self.assertEqual([g[0] for g in rl.unwatched(str(root), str(d), "x.service", {})],
                         ["schemas", "services/agent-hooks/core"])

    def test_a_schemas_literal_is_a_schemas_dependency_without_core(self):
        root = self.fake_repo()
        d = self.service(root, "svc", 'return repo_root() / "schemas"\n')
        self.assertEqual([g[0] for g in rl.unwatched(str(root), str(d), "x.service", {})], ["schemas"])

    def test_rows_that_address_every_dependency_leave_no_gap(self):
        root = self.fake_repo()
        d = self.service(root, "svc", "from core.validate import validate_envelope\n")
        for rows in (("services/agent-hooks/core", "schemas"),
                     ("services/agent-hooks", "schemas/bloodbank/project"),  # ancestor, deliberate narrower part
                     ("services/agent-hooks/core/validate.py", "schemas")):
            self.assertEqual(rl.unwatched(str(root), str(d), "svc.service", {"svc.service": rows}), [], rows)

    def test_one_missing_row_is_named_with_the_file_that_reaches_it(self):
        root = self.fake_repo()
        d = self.service(root, "svc", "from core.validate import validate_envelope\n", filename="contract.py")
        gaps = rl.unwatched(str(root), str(d), "svc.service", {"svc.service": ("services/agent-hooks/core",)})
        self.assertEqual(gaps, [("schemas", "contract.py")])

    def test_tests_comments_venvs_and_a_trees_own_core_are_not_dependencies(self):
        root = self.fake_repo()
        d = self.service(root, "svc", "# from core.validate import x\nimport os\n")
        (d / "tests").mkdir()
        (d / "tests" / "t.py").write_text("from core.validate import x\n")
        (d / "test_a.py").write_text('p = "schemas"\n')
        (d / ".venv").mkdir()
        (d / ".venv" / "v.py").write_text("from core.validate import x\n")
        self.assertEqual(rl.unwatched(str(root), str(d), "x.service", {}), [])
        own = self.service(root, "owncore", "from core.validate import x\n")
        (own / "core").mkdir()
        self.assertEqual(rl.unwatched(str(root), str(own), "y.service", {}), [])

    def test_the_dry_run_warns_per_gap_and_skips_oneshot_self_reloading_and_foreign_units(self):
        root = self.fake_repo()
        d = self.service(root, "svc", "from core.validate import validate_envelope\n")
        base = {"name": "svc.service", "workdir": str(d), "type": "simple"}
        lines = rl.watch_warnings([base], str(root), {})
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(line.startswith("warn: svc.service imports ") for line in lines), lines)
        for skipped in ({**base, "type": "oneshot"}, {**base, "self_reloads": True},
                        {**base, "workdir": "/elsewhere/svc"}):
            self.assertEqual(rl.watch_warnings([skipped], str(root), {}), [])
        self.assertEqual(rl.watch_warnings([base], str(root), {"svc.service": rl._CONTRACT}), [])

    def test_every_tracked_unit_template_watches_what_its_code_imports(self):
        repo = HERE.parents[1]
        templates = [p for p in repo.rglob("*.service")
                     if not (set(p.relative_to(repo).parts) & {".venv", "node_modules", ".git", ".worktrees"})]
        self.assertGreaterEqual(len(templates), 8, "found no unit templates: the glob rotted")
        checked = 0
        for path in sorted(templates):
            text = path.read_text()
            if "Type=oneshot" in text or path.name in rl.SELF_RELOADING:
                continue
            text = text.replace("%h/code/33GOD/bloodbank", str(repo))
            workdir = next((ln.split("=", 1)[1].strip() for ln in text.splitlines()
                            if ln.startswith("WorkingDirectory=")), "")
            argv = rl.exec_argv([f"argv[]={ln.split('=', 1)[1].strip()} ;" for ln in text.splitlines()
                                 if ln.startswith("ExecStart=")])
            tree, _ = rl.code_tree(workdir, argv, [str(repo)], is_dir=lambda a: Path(a).is_dir())
            if tree is None:
                continue
            checked += 1
            # the installed name is the template's, or bloodbank-<template> (render-install.py)
            watch = {**rl.WATCH, path.name: rl.WATCH.get(path.name, rl.WATCH.get("bloodbank-" + path.name, ()))}
            for dep, via in rl.unwatched(str(repo), tree, path.name, watch):
                self.fail(f"{path.relative_to(repo)}: its code ({via}) imports {dep}, outside {tree}, and "
                          f"redeploy-landed.py WATCH has no row for it: add one for {path.name}")
        self.assertGreaterEqual(checked, 6)


class UnitDrift(unittest.TestCase):
    """DW-52: the installed unit is a copy; its text is compared with the repo template, advisory only."""

    HOME = "/h"
    TEMPLATE = (
        "# header comment\n[Unit]\nDescription=Sidecar\nDocumentation=file://%h/code/33GOD/bloodbank/docs/a.md\n\n"
        "[Service]\nWorkingDirectory=%h/code/33GOD/bloodbank/services/sc\n"
        "ExecStart=/usr/bin/python3 %h/code/33GOD/bloodbank/services/sc/main.py\nRestart=always\n"
        "[Install]\nWantedBy=default.target\n"
    )
    # what render-install.py writes: absolute checkout root, the mise interpreter, no comments of its own
    INSTALLED = (
        "[Unit]\nDescription=Sidecar\nDocumentation=file:///h/code/33GOD/bloodbank/docs/a.md\n"
        "[Service]\nWorkingDirectory=/h/code/33GOD/bloodbank/services/sc\n"
        "ExecStart=/h/.local/share/mise/installs/python/3.14.4/bin/python3.14 /h/code/33GOD/bloodbank/services/sc/main.py\n"
        "Restart=always\n[Install]\nWantedBy=default.target\n"
    )

    def drift(self, installed, template=None, roots=()):
        return rl.unit_drift(installed, self.TEMPLATE if template is None else template, self.HOME, roots)

    def test_a_rendered_install_differs_only_in_comments_when_the_header_is_stale(self):
        d, c = self.drift(self.INSTALLED)
        self.assertEqual(d, 0)  # %h, the checkout root and the interpreter are per-machine rendering, not drift
        self.assertGreater(c, 0)

    def test_an_installed_unit_with_the_same_comments_is_in_sync(self):
        self.assertEqual(self.drift("# header comment\n" + self.INSTALLED), (0, 0))

    def test_a_changed_directive_is_drift_not_a_comment_difference(self):
        d, _ = self.drift(self.INSTALLED.replace("Restart=always", "Restart=on-failure"))
        self.assertEqual(d, 2)  # the old line and the new one
        d, _ = self.drift(self.INSTALLED + "TimeoutStopSec=30\n")
        self.assertEqual(d, 1)

    def test_a_different_checkout_root_is_still_normalized(self):
        other = self.INSTALLED.replace("/h/code/33GOD/bloodbank", "/srv/bb")
        self.assertGreater(self.drift(other)[0], 0)  # unknown root: reported
        self.assertEqual(self.drift(other, roots=("/srv/bb",))[0], 0)  # the checkout the redeploy runs from

    def test_a_reordered_directive_block_is_drift(self):
        a = "[Service]\nA=1\nB=2\n"
        self.assertEqual(rl.unit_drift(a, "[Service]\nB=2\nA=1\n", self.HOME)[0], 1)

    def test_templates_map_under_both_installed_names_and_skip_venvs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ops" / "x").mkdir(parents=True)
            (root / "ops" / "x" / "sidecar.service").write_text(self.TEMPLATE)
            (root / "svc" / ".venv").mkdir(parents=True)
            (root / "svc" / ".venv" / "junk.service").write_text("x")
            names = rl.unit_templates(str(root))
            self.assertEqual(names["sidecar.service"], names["bloodbank-sidecar.service"])
            self.assertNotIn("junk.service", names)

    def test_drift_warnings_are_advisory_lines_and_skip_links_and_units_without_a_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, home = Path(tmp) / "repo", Path(tmp) / "home"
            (root / "ops").mkdir(parents=True)
            home.mkdir()
            template = root / "ops" / "sidecar.service"
            template.write_text(self.TEMPLATE)
            stale = home / "bloodbank-sidecar.service"
            stale.write_text(self.INSTALLED.replace("Restart=always", "Restart=no"))
            comments = home / "comments.service"
            comments.write_text(self.INSTALLED)
            link = home / "linked.service"
            link.symlink_to(template)
            units = [{"name": "bloodbank-sidecar.service", "fragment": str(stale)},
                     {"name": "no-template.service", "fragment": str(stale)},
                     {"name": "sidecar.service", "fragment": str(link)},
                     {"name": "no-fragment.service"}]
            lines = rl.drift_warnings(units, str(root), "/h")
            self.assertEqual(len(lines), 1, lines)
            self.assertIn("drift: bloodbank-sidecar.service installed unit differs from ops/sidecar.service", lines[0])
            self.assertIn("render-install.py --install --force", lines[0])
            units[0]["fragment"] = str(comments)
            (line,) = rl.drift_warnings(units, str(root), "/h")
            self.assertIn("stale comments", line)
            self.assertIn("no behaviour differs", line)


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
