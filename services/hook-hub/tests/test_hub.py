"""hook-hub behavioral tests.

These assert the properties the design actually rests on, not the plumbing:

  * a sync handler's stdout reaches the CLI (that is prompt injection)
  * an async handler runs without the CLI waiting for it
  * require_env skips cleanly instead of failing (bare terminal, no zellij)
  * match_tool filters post_tool by tool name
  * a hung handler is killed and never becomes the caller's problem
  * every malformed input still yields a clean, fail-open reply
  * the client is a no-op when the daemon is absent, and cannot be held by a
    stdin that never closes -- the single most important guarantee here

Run: python3 -m pytest services/hook-hub/tests/test_hub.py
Stdlib + pytest only; no daemon or NATS required (each test starts its own hub).
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HUB_DIR = Path(__file__).resolve().parents[1]
HUB = HUB_DIR / "hub.py"
CLIENT = HUB_DIR / "client" / "bb-hook"


def _free_socket_path(tmp: Path) -> str:
    return str(tmp / "hub.sock")


class HubHarness:
    """Start a hub with a purpose-built registry; tear it down on exit."""

    def __init__(self, tmp: Path, registry: str, env_extra: dict | None = None) -> None:
        self.tmp = tmp
        self._socket_dir = tempfile.TemporaryDirectory(prefix="bb39-s-")
        self.sock = _free_socket_path(Path(self._socket_dir.name))
        self.registry = tmp / "handlers.toml"
        self.registry.write_text(registry)
        self.log = tmp / "hub.log"
        self.proc: subprocess.Popen | None = None
        self.env_extra = env_extra or {}

    def __enter__(self) -> "HubHarness":
        Path(self.sock).unlink(missing_ok=True)
        env = dict(
            os.environ,
            BB_HOOK_SOCKET=self.sock,
            HOOK_HUB_REGISTRY=str(self.registry),
            HOOK_HUB_LOG=str(self.log),
            HOOK_HUB_RECEIPTS=str(self.tmp / "receipts.sqlite3"),
            HOOK_HUB_HTTP_PORT="0",
            HOOK_HUB_PUBLISH="false",
            HOOK_HUB_OBSERVATIONS_PUBLISH="false",
            HOOK_HUB_SYNC_BUDGET="2.0",
        )
        env.update(self.env_extra)
        self.proc = subprocess.Popen(
            [sys.executable, str(HUB)], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if os.path.exists(self.sock):
                return self
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"hub died: {self.proc.stderr.read().decode(errors='replace')}"
                )
            time.sleep(0.05)
        raise RuntimeError("hub never created its socket")

    def __exit__(self, *exc) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self._socket_dir.cleanup()

    def request(self, cli: str, native: str, payload=None,
                env: dict | None = None, timeout: float = 10) -> dict:
        """Speak the wire protocol directly, bypassing the client."""
        req = {"v": 1, "cli": cli, "native": native, "cwd": str(self.tmp),
               "env": env or {}, "payload": payload if payload is not None else {},
               "extra": []}
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(self.sock)
            s.sendall(json.dumps(req).encode() + b"\n")
            s.shutdown(socket.SHUT_WR)
            buf = bytearray()
            while b"\n" not in buf:
                block = s.recv(65536)
                if not block:
                    break
                buf.extend(block)
            return json.loads(bytes(buf).split(b"\n", 1)[0])
        finally:
            s.close()

    def send_raw(self, blob: bytes, timeout: float = 10) -> bytes:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(self.sock)
            s.sendall(blob)
            s.shutdown(socket.SHUT_WR)
            return s.recv(65536)
        finally:
            s.close()


def echo_handler(hid: str, text: str, mode="sync", on='["prompt_submit"]',
                 order=10, extra="") -> str:
    return f"""
[[handler]]
id = "{hid}"
mode = "{mode}"
on = {on}
command = ["/usr/bin/printf", "{text}"]
timeout_ms = 3000
order = {order}
{extra}
"""


class TestDispatch(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_sync_stdout_is_returned(self):
        """A sync handler's stdout is what gets injected into the prompt."""
        with HubHarness(self.tmp, echo_handler("a", "RECALLED")) as h:
            r = h.request("claude", "UserPromptSubmit")
            self.assertEqual(r["stdout"], "RECALLED")
            self.assertEqual(r["handled"], ["a"])
            self.assertEqual(r["exit_code"], 0)

    def _native_clock_registry(self, real_row: bool = False) -> str:
        """The native-clock-guard row, pointed at this checkout's script."""
        guard = HUB_DIR / "native_clock_guard.py"
        if real_row:
            import tomllib
            rows = tomllib.loads((HUB_DIR / "handlers.toml").read_text())["handler"]
            row = next(r for r in rows if r["id"] == "native-clock-guard")
            self.assertEqual(row["mode"], "sync")
            self.assertEqual(row["on"], ["pre_tool"])
            self.assertEqual(row["order"], 0)
            self.assertTrue(row["enabled"])
            self.assertEqual(row["command"][0], "/usr/bin/python3")
            self.assertTrue(row["command"][1].endswith("hooks/hub/native_clock_guard.py"))
            clis, match = row["clis"], row["match_tool"]
        else:
            clis = ["claude", "codex", "copilot", "kimi", "gemini", "hermes", "opencode"]
            match = "(?i)^(bash|terminal|write|run_shell_command|cronjob_manage)$"
        return f"""
[[handler]]
id = "native-clock-guard"
mode = "sync"
on = ["pre_tool"]
clis = {json.dumps(clis)}
match_tool = {json.dumps(match)}
command = ["/usr/bin/python3", "{guard}"]
timeout_ms = 3000
order = 0
enabled = true
"""

    def _check_native_clock_deny(self, registry: str) -> None:
        env = {"CANDYBAR_REPO": str(self.tmp / "no-candybar")}
        with HubHarness(self.tmp, registry, env_extra=env) as h:
            r = h.request("claude", "PreToolUse",
                          payload={"tool_name": "Bash", "tool_input": {"command": "crontab -e"}})
            self.assertEqual(r["exit_code"], 2)
            self.assertIn("BLOCKED by native-clock-guard", r["stderr"])
            self.assertEqual(r["handled"], ["native-clock-guard"])
            ok = h.request("claude", "PreToolUse",
                           payload={"tool_name": "Bash", "tool_input": {"command": "crontab -l"}})
            self.assertEqual(ok["exit_code"], 0)
            self.assertNotIn("stderr", ok)
            gem = h.request("gemini", "BeforeTool",
                            payload={"tool_name": "run_shell_command",
                                     "tool_input": {"command": "systemctl --user enable --now x.timer"}})
            self.assertEqual(json.loads(gem["stdout"])["decision"], "deny")
            one_shot = h.request("hermes", "pre_tool_call", payload={
                "tool_name": "cronjob_manage",
                "tool_input": {"action": "create", "schedule": "in 30m", "prompt": "x"}})
            self.assertEqual(one_shot["exit_code"], 0)
            recurring = h.request("hermes", "pre_tool_call", payload={
                "tool_name": "cronjob_manage",
                "tool_input": {"action": "create", "schedule": "every 2h", "prompt": "x"}})
            self.assertEqual(recurring["exit_code"], 2)
            # an unrelated tool never even spawns the guard
            read = h.request("claude", "PreToolUse", payload={"tool_name": "Read", "tool_input": {}})
            self.assertEqual(read["handled"], [])

    def test_native_clock_guard_denial_reaches_the_cli(self):
        """A deny must be a real exit 2 + stderr through the hub, not just stdout."""
        self._check_native_clock_deny(self._native_clock_registry())

    def test_registered_native_clock_guard_row_denies(self):
        """The row actually shipped in handlers.toml behaves the same."""
        self._check_native_clock_deny(self._native_clock_registry(real_row=True))

    def test_sync_handlers_compose_in_order(self):
        reg = (echo_handler("second", "SECOND", order=20)
               + echo_handler("first", "FIRST", order=10))
        with HubHarness(self.tmp, reg) as h:
            r = h.request("claude", "UserPromptSubmit")
            self.assertEqual(r["stdout"], "FIRST\n\nSECOND")
            self.assertEqual(r["handled"], ["first", "second"])

    def test_async_handler_runs_without_blocking_reply(self):
        marker = self.tmp / "async.marker"
        reg = f"""
[[handler]]
id = "writer"
mode = "async"
on = ["session_end"]
command = ["/usr/bin/touch", "{marker}"]
timeout_ms = 5000
"""
        with HubHarness(self.tmp, reg) as h:
            r = h.request("claude", "SessionEnd")
            self.assertEqual(r["stdout"], "")        # async output is discarded
            self.assertEqual(r["handled"], ["writer"])
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "async handler never ran")

    def test_require_env_skips_when_absent(self):
        reg = echo_handler(
            "zellij", "MARKED",
            extra='require_env = ["ZELLIJ_PANE_ID", "ZELLIJ_SESSION_NAME"]',
        )
        with HubHarness(self.tmp, reg) as h:
            bare = h.request("claude", "UserPromptSubmit")
            self.assertEqual(bare["handled"], [], "ran without pane context")
            inside = h.request("claude", "UserPromptSubmit",
                               env={"ZELLIJ_PANE_ID": "12",
                                    "ZELLIJ_SESSION_NAME": "Workspace"})
            self.assertEqual(inside["handled"], ["zellij"])
            self.assertEqual(inside["stdout"], "MARKED")

    def test_match_tool_filters_by_tool_name(self):
        reg = echo_handler("retain", "RETAINED", on='["post_tool"]',
                           extra='match_tool = "^(Write|Edit|MultiEdit)$"')
        with HubHarness(self.tmp, reg) as h:
            self.assertEqual(
                h.request("claude", "PostToolUse",
                          payload={"tool_name": "Write"})["handled"], ["retain"])
            self.assertEqual(
                h.request("claude", "PostToolUse",
                          payload={"tool_name": "Bash"})["handled"], [])

    def test_native_only_binding_dispatches(self):
        """Notification has no legal event type but must still reach handlers."""
        reg = """
[[handler]]
id = "notify"
mode = "sync"
on_native = ["Notification"]
command = ["/usr/bin/printf", "DING"]
timeout_ms = 2000
"""
        with HubHarness(self.tmp, reg) as h:
            self.assertEqual(h.request("claude", "Notification")["stdout"], "DING")

    def test_hung_sync_handler_is_killed_and_bounded(self):
        reg = """
[[handler]]
id = "hang"
mode = "sync"
on = ["prompt_submit"]
command = ["/usr/bin/sleep", "60"]
timeout_ms = 700
"""
        with HubHarness(self.tmp, reg) as h:
            t = time.monotonic()
            r = h.request("claude", "UserPromptSubmit", timeout=15)
            elapsed = time.monotonic() - t
            self.assertEqual(r["stdout"], "")
            self.assertLess(elapsed, 6, f"hub held the caller {elapsed:.1f}s")

    def _leftover_registry(self, shell: str, mode: str) -> str:
        return f"""
[[handler]]
id = "leaky"
mode = "{mode}"
on = ["prompt_submit"]
command = ["/bin/sh", "-c", {json.dumps(shell)}]
timeout_ms = 5000
"""

    @staticmethod
    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        try:  # a zombie is dead for our purposes
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False

    def _wait_dead(self, pid: int, within: float = 3.0) -> bool:
        end = time.monotonic() + within
        while time.monotonic() < end:
            if not self._alive(pid):
                return True
            time.sleep(0.05)
        return not self._alive(pid)

    def test_successful_handler_leftovers_are_reaped(self):
        """A backgrounded child of a handler that exited 0 must not escape.

        Regression: SoX `play`, spawned by claude-notify, outlived the handler
        for 30-89h (adopted by systemd --user) because only timeout/error reaped.
        """
        for mode in ("sync", "async"):
            with self.subTest(mode=mode):
                pidfile = self.tmp / f"leaked-{mode}.pid"
                shell = f"sleep 60 </dev/null >/dev/null 2>&1 & echo $! > {pidfile}"
                with HubHarness(self.tmp, self._leftover_registry(shell, mode)) as h:
                    h.request("claude", "UserPromptSubmit", timeout=15)
                    deadline = time.monotonic() + 5
                    while not pidfile.exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    pid = int(pidfile.read_text())
                    self.assertTrue(self._wait_dead(pid), "leftover survived its handler")

    def test_deliberately_detached_worker_survives(self):
        """setsid'd workers (hindsight-session-end, merge-forward) must outlive the hook."""
        pidfile = self.tmp / "detached.pid"
        shell = f"setsid sleep 60 </dev/null >/dev/null 2>&1 & echo $! > {pidfile}"
        pid = None
        try:
            with HubHarness(self.tmp, self._leftover_registry(shell, "sync")) as h:
                h.request("claude", "UserPromptSubmit", timeout=15)
                deadline = time.monotonic() + 5
                while not pidfile.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                pid = int(pidfile.read_text())
                time.sleep(0.6)  # longer than the SIGTERM->SIGKILL grace
                self.assertTrue(self._alive(pid), "hub killed a setsid'd worker")
        finally:
            if pid:
                try:
                    os.kill(pid, 9)
                except ProcessLookupError:
                    pass

    def test_missing_binary_is_survivable(self):
        reg = """
[[handler]]
id = "ghost"
mode = "sync"
on = ["prompt_submit"]
command = ["/nonexistent/handler-binary"]
timeout_ms = 1000
"""
        with HubHarness(self.tmp, reg) as h:
            r = h.request("claude", "UserPromptSubmit")
            self.assertEqual(r["stdout"], "")
            self.assertEqual(r["exit_code"], 0)
            # daemon must still be serving afterwards
            self.assertEqual(h.request("claude", "UserPromptSubmit")["exit_code"], 0)

    def test_unknown_binding_is_clean_noop(self):
        with HubHarness(self.tmp, echo_handler("a", "X")) as h:
            r = h.request("nosuchcli", "NoSuchEvent")
            self.assertEqual(r["handled"], [])
            self.assertEqual(r["exit_code"], 0)

    def test_malformed_requests_fail_open(self):
        with HubHarness(self.tmp, echo_handler("a", "X")) as h:
            for blob in (b"not json\n", b"[1,2,3]\n", b"\n", b'{"v":1}\n'):
                reply = json.loads(h.send_raw(blob).split(b"\n", 1)[0])
                self.assertEqual(reply["exit_code"], 0, f"on {blob!r}")
            self.assertEqual(
                h.request("claude", "UserPromptSubmit")["stdout"], "X",
                "daemon degraded after malformed input")

    def test_registry_reload_without_restart(self):
        with HubHarness(self.tmp, echo_handler("a", "BEFORE")) as h:
            self.assertEqual(h.request("claude", "UserPromptSubmit")["stdout"],
                             "BEFORE")
            time.sleep(0.05)
            h.registry.write_text(echo_handler("a", "AFTER"))
            self.assertEqual(h.request("claude", "UserPromptSubmit")["stdout"],
                             "AFTER")

    def test_broken_registry_keeps_last_good_config(self):
        with HubHarness(self.tmp, echo_handler("a", "GOOD")) as h:
            self.assertEqual(h.request("claude", "UserPromptSubmit")["stdout"],
                             "GOOD")
            time.sleep(0.05)
            h.registry.write_text("this is [not valid TOML")
            self.assertEqual(
                h.request("claude", "UserPromptSubmit")["stdout"], "GOOD",
                "a broken registry must not disarm working handlers")


    def test_bmad_loop_relay_dispatches_across_all_clis(self):
        """bmad-loop-relay uses unified lifecycle roles + native Stop/PreCompact without CLI restriction."""
        record = self.tmp / "events.log"
        reg = f"""
[[handler]]
id = "bmad-loop-relay"
mode = "async"
on = ["session_start", "turn_completed", "session_end"]
on_native = ["Stop", "PreCompact"]
require_env = ["BMAD_LOOP_RUN_DIR", "BMAD_LOOP_TASK_ID"]
command = [
  "/bin/sh",
  "-c",
  'case "$BB_HOOK_NATIVE" in PreCompact) ev=PreCompact;; Stop) ev=Stop;; *) case "$BB_HOOK_ROLE" in session_start) ev=SessionStart;; turn_completed) ev=Stop;; session_end) ev=SessionEnd;; *) exit 0;; esac;; esac; echo "$BB_HOOK_CLI:$ev" >> {record}'
]
timeout_ms = 5000
"""
        with HubHarness(self.tmp, reg) as h:
            loop_env = {"BMAD_LOOP_RUN_DIR": "/tmp/run", "BMAD_LOOP_TASK_ID": "task-1"}
            # Ignored when env is missing
            self.assertEqual(h.request("claude", "Stop")["handled"], [])
            self.assertEqual(h.request("codex", "Stop")["handled"], [])

            # Active for all CLIs when env is present
            test_cases = [
                ("claude", "Stop", "claude:Stop"),
                ("claude", "SessionStart", "claude:SessionStart"),
                ("claude", "PreCompact", "claude:PreCompact"),
                ("codex", "Stop", "codex:Stop"),
                ("gemini", "AfterAgent", "gemini:Stop"),
                ("copilot", "agentStop", "copilot:Stop"),
                ("antigravity", "Stop", "antigravity:Stop"),
                ("kimi", "Stop", "kimi:Stop"),
                ("opencode", "session.idle", "opencode:Stop"),
            ]
            for cli, native, _ in test_cases:
                r = h.request(cli, native, env=loop_env)
                self.assertIn("bmad-loop-relay", r["handled"])

            # Verify the mapped events written to record
            deadline = time.monotonic() + 5
            expected_lines = [tc[2] for tc in test_cases]
            while time.monotonic() < deadline:
                if record.exists() and len(record.read_text().splitlines()) >= len(expected_lines):
                    break
                time.sleep(0.05)
            self.assertTrue(record.exists(), "relay never executed")
            lines = record.read_text().splitlines()
            self.assertEqual(sorted(lines), sorted(expected_lines))


class TestClientFailOpen(unittest.TestCase):

    """The client's contract: it can never wedge or fail an agent."""

    def _run(self, args, stdin=b"{}", env_extra=None, timeout=10):
        env = dict(os.environ, BB_HOOK_SOCKET="/nonexistent/nope.sock")
        env.update(env_extra or {})
        p = subprocess.run([str(CLIENT)] + args, input=stdin,
                           capture_output=True, env=env, timeout=timeout)
        return p

    def test_no_daemon_is_silent_success(self):
        p = self._run(["claude", "PreToolUse"])
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, b"")

    def test_kill_switch(self):
        p = self._run(["claude", "PreToolUse"], env_extra={"BB_HOOK_HUB": "off"})
        self.assertEqual(p.returncode, 0)

    def test_trailer_emitted_even_with_no_daemon(self):
        """Antigravity rejects a hook that does not answer with JSON."""
        for mode, want in (("passive", b"{}"), ("stop", b'{"decision":""}')):
            p = self._run(["antigravity", "Stop", "--trailer", mode])
            self.assertEqual(p.returncode, 0)
            self.assertEqual(p.stdout.strip(), want)

    def test_bad_usage_still_exits_zero(self):
        self.assertEqual(self._run([]).returncode, 0)
        self.assertEqual(self._run(["onlyone"]).returncode, 0)

    def test_non_json_stdin_is_tolerated(self):
        p = self._run(["claude", "PreToolUse"], stdin=b"<<<not json>>>")
        self.assertEqual(p.returncode, 0)

    def test_stdin_that_never_closes_cannot_hang_the_client(self):
        """THE guarantee. A harness holding stdin open must not hold the agent."""
        env = dict(os.environ, BB_HOOK_SOCKET="/nonexistent/nope.sock")
        r, w = os.pipe()                    # write end stays open for the test
        try:
            t = time.monotonic()
            p = subprocess.Popen([str(CLIENT), "claude", "PreToolUse"],
                                 stdin=r, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=env)
            os.close(r)
            os.write(w, b'{"tool_name":')    # truncated, then silence forever
            try:
                p.wait(timeout=8)
            except subprocess.TimeoutExpired:
                p.kill()
                self.fail("client hung on a stdin that never closed")
            self.assertEqual(p.returncode, 0)
            self.assertLess(time.monotonic() - t, 5)
        finally:
            os.close(w)

    def test_client_relays_sync_context_end_to_end(self):
        """Full path: client -> socket -> sync handler -> stdout."""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with HubHarness(tmp, echo_handler("a", "INJECTED")) as h:
                env = dict(os.environ, BB_HOOK_SOCKET=h.sock)
                p = subprocess.run(
                    [str(CLIENT), "claude", "UserPromptSubmit"],
                    input=b'{"prompt":"hi"}', capture_output=True,
                    env=env, timeout=15,
                )
                self.assertEqual(p.returncode, 0)
                self.assertEqual(p.stdout.strip(), b"INJECTED")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestEnvCapture(unittest.TestCase):
    """The captured env crosses a socket into a daemon and lands in its log.

    Prefix matching (`HINDSIGHT_*`, `CLAUDE_*`) was tried during development and
    reverted because it swept in HINDSIGHT_API_KEY, HINDSIGHT_DB_PASSWORD and
    CLAUDE_CODE_MESSAGING_TOKEN. These tests exist so that cannot come back.
    """

    def _captured(self, env: dict) -> dict:
        ns = {"__name__": "notmain"}
        exec(compile(CLIENT.read_text(), str(CLIENT), "exec"), ns)
        old = dict(os.environ)
        try:
            os.environ.clear()
            os.environ.update(env)
            return ns["captured_env"]()
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_secret_shaped_names_are_never_captured(self):
        got = self._captured({
            "HINDSIGHT_API_KEY": "sk-live-xxxx",
            "HINDSIGHT_DB_PASSWORD": "hunter2",
            "CLAUDE_CODE_MESSAGING_TOKEN": "tok-xxxx",
            "OPENROUTER_API_KEY": "sk-or-xxxx",
            "AWS_SECRET_ACCESS_KEY": "xxxx",
            "GITHUB_TOKEN": "gho_xxxx",
            "ZELLIJ_PANE_ID": "13",
        })
        self.assertEqual(
            got, {"ZELLIJ_PANE_ID": "13"},
            f"credential-shaped env captured: {sorted(set(got) - {'ZELLIJ_PANE_ID'})}",
        )

    def test_candybar_invocation_is_forwarded_from_caller_not_hub(self):
        from unittest.mock import patch
        sys.path.insert(0, str(HUB_DIR))
        self.addCleanup(sys.path.remove, str(HUB_DIR))
        import hub
        invocation = "12345678-1234-1234-1234-123456789abc"
        self.assertEqual(self._captured({"CANDYBAR_INVOCATION_ID": invocation}),
                         {"CANDYBAR_INVOCATION_ID": invocation})
        with patch.dict(os.environ, {"CANDYBAR_INVOCATION_ID": "stale"}):
            self.assertNotIn("CANDYBAR_INVOCATION_ID", hub._child_env({"env": {}}, None))
            self.assertEqual(hub._child_env({"env": {"CANDYBAR_INVOCATION_ID": invocation}}, None)
                             ["CANDYBAR_INVOCATION_ID"], invocation)

    def test_attribution_and_control_vars_are_captured(self):
        """Dropping a control var silently revokes the caller's opt-out."""
        want = {
            "ZELLIJ_PANE_ID": "13",
            "ZELLIJ_SESSION_NAME": "Workspace",
            "DISABLE_HINDSIGHT_HOOKS": "1",
            "GOD_MERGE_FORWARD_REBALANCE": "1",
            "HINDSIGHT_OUTPUT_FORMAT": "text",
            "BLOODBANK_ENABLED": "false",
            "PJ_HOOK_OWNER": "project-notebook.v1",
        }
        self.assertEqual(self._captured(dict(want)), want)

    def test_recall_and_briefing_knobs_reach_the_handler(self):
        """The README documents these as shell-settable; the allowlist must agree."""
        want = {
            "HINDSIGHT_GLOBAL_BANKS": "infra",
            "HINDSIGHT_RECALL_GENERAL": "1",
            "HINDSIGHT_ANCESTRY": "1",
            "HINDSIGHT_FANOUT": "1",
            "HINDSIGHT_RECALL_TIMEOUT": "6",
            "HINDSIGHT_RECALL_MAX_BANKS": "3",
            "HINDSIGHT_RECALL_PREFER_OBSERVATIONS": "0",
            "HINDSIGHT_RECALL_QUERY_MAX_CHARS": "800",
            "HINDSIGHT_BRIEFING": "0",
            "HINDSIGHT_BRIEFING_TIMEOUT": "0.3",
            "HINDSIGHT_BRIEFING_MAX_CHARS": "3000",
        }
        # TOKEN-shaped, so the secret gate drops it by design.
        self.assertEqual(self._captured({**want, "HINDSIGHT_RECALL_QUERY_MAX_TOKENS": "300"}), want)

    def test_session_capture_switches_reach_the_handler(self):
        want = {"HINDSIGHT_CAPTURE": "0", "HINDSIGHT_CAPTURE_FLUSH_CHARS": "500",
                "HINDSIGHT_CAPTURE_MIN_OUTCOME": "40", "HINDSIGHT_SESSION_STRATEGY": "conversation"}
        # The sweeper's knobs are service-level: a caller cannot set them.
        self.assertEqual(self._captured({**want, "HINDSIGHT_CAPTURE_DIR": "/x", "HINDSIGHT_CAPTURE_IDLE_S": "1"}), want)

    def test_unlisted_vars_are_dropped(self):
        got = self._captured({"PATH": "/usr/bin", "HOME": "/home/x",
                              "RANDOM_THING": "v", "ZELLIJ_PANE_ID": "1"})
        self.assertEqual(set(got), {"ZELLIJ_PANE_ID"})

    def test_dbus_address_survives_the_denylist(self):
        """It matches /AUTH|SESSION_BUS_ADDRESS/ but claude-notify needs it."""
        got = self._captured({"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/x"})
        self.assertIn("DBUS_SESSION_BUS_ADDRESS", got)

    def test_empty_values_are_omitted(self):
        got = self._captured({"ZELLIJ_PANE_ID": "", "ZELLIJ_SESSION_NAME": "W"})
        self.assertEqual(set(got), {"ZELLIJ_SESSION_NAME"})

    def test_only_bounded_orca_launch_authority_survives(self):
        self.assertEqual(self._captured({
            "ORCA_AGENT_LAUNCH_TOKEN": "launch-authority",
            "ORCA_AGENT_HOOK_TOKEN": "http-credential",
        }), {"ORCA_AGENT_LAUNCH_TOKEN": "launch-authority"})
        self.assertEqual(self._captured({"ORCA_AGENT_LAUNCH_TOKEN": "x" * 129}), {})


class TestProcessReaping(unittest.TestCase):
    """A timed-out handler must not leave descendants running.

    This is the leak observed live on this host: claude-notify exits, its `play`
    child blocks on the audio device, and 8 of them accumulated for up to 1d11h
    adopted by systemd --user. The hub runs claude-notify, so without a group
    kill it would reproduce that leak inside the daemon.
    """

    def setUp(self):
        import tempfile
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_timed_out_handler_takes_its_children_with_it(self):
        marker = self.tmp / "grandchild.pid"
        # A handler that spawns a long-lived grandchild, then hangs itself.
        script = self.tmp / "spawner.sh"
        script.write_text(
            "#!/bin/sh\n"
            f"sleep 300 & echo $! > {marker}\n"
            "sleep 300\n"
        )
        script.chmod(0o755)
        reg = f"""
[[handler]]
id = "spawner"
mode = "sync"
on = ["prompt_submit"]
command = ["{script}"]
timeout_ms = 600
"""
        with HubHarness(self.tmp, reg) as h:
            h.request("claude", "UserPromptSubmit", timeout=20)
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "grandchild never recorded its pid")
            pid = int(marker.read_text().strip())

            # The hub killed the handler at 600ms; the grandchild must be gone too.
            for _ in range(60):
                if not Path(f"/proc/{pid}").exists():
                    break
                time.sleep(0.1)
            self.assertFalse(
                Path(f"/proc/{pid}").exists(),
                f"grandchild pid {pid} survived the handler timeout -- "
                "killpg is not reaping the process group",
            )

    def test_detached_worker_is_deliberately_spared(self):
        """setsid'd work must OUTLIVE the hook -- hindsight/merge-forward rely on it."""
        marker = self.tmp / "detached.pid"
        script = self.tmp / "detacher.sh"
        script.write_text(
            "#!/bin/sh\n"
            f"setsid sh -c 'sleep 300 & echo $! > {marker}' </dev/null >/dev/null 2>&1 &\n"
            "sleep 300\n"
        )
        script.chmod(0o755)
        reg = f"""
[[handler]]
id = "detacher"
mode = "sync"
on = ["prompt_submit"]
command = ["{script}"]
timeout_ms = 600
"""
        with HubHarness(self.tmp, reg) as h:
            h.request("claude", "UserPromptSubmit", timeout=20)
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "detached worker never started")
            pid = int(marker.read_text().strip())
            time.sleep(1.0)
            self.assertTrue(
                Path(f"/proc/{pid}").exists(),
                "a deliberately setsid'd worker was killed; session-end handlers "
                "depend on outliving the hook",
            )
            try:
                os.kill(pid, 9)      # test cleanup
            except OSError:
                pass
