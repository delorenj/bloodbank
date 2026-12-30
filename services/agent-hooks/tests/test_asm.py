"""Agent State Machine — the properties that must not regress.

These run the REAL asm.lua against an owned, loopback-only Redis child and a
unique key/channel namespace. redis-server is required: setup fails rather than
skipping the Redis assertions or falling back to an external endpoint.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))

from core import agents, asm, board, sweep  # noqa: E402
from core.resp import Connection           # noqa: E402
from isolated_redis import DisposableRedis  # noqa: E402

# Import/discovery performs no I/O. These are assigned only after owned startup.
URL: str | None = None
PREFIX: str | None = None
# Exactly what reaches Redis: the statekit prelude + asm.lua (asm._SCRIPT composes it).
LUA = asm._SCRIPT.body().decode("utf-8")
FORBIDDEN_CONNECTIONS: list[tuple] = []
FORBIDDEN_DISPATCHES: list[dict] = []


def setUpModule():
    global URL, PREFIX
    connect = socket.create_connection

    def owned_connection(address, *args, **kwargs):
        host, port = address
        process = DisposableRedis.active.get(port)
        if host != "127.0.0.1" or process is None or process.poll() is not None:
            FORBIDDEN_CONNECTIONS.append(address)
            raise AssertionError(f"ASM tests refuse non-owned Redis endpoint: {address}")
        return connect(address, *args, **kwargs)

    guard = mock.patch("socket.create_connection", side_effect=owned_connection)
    guard.start()
    unittest.addModuleCleanup(guard.stop)

    def no_external_attempts():
        if FORBIDDEN_CONNECTIONS or FORBIDDEN_DISPATCHES:
            raise AssertionError(
                f"non-owned connection attempts: {FORBIDDEN_CONNECTIONS}; "
                f"live dispatch attempts: {FORBIDDEN_DISPATCHES}")
    unittest.addModuleCleanup(no_external_attempts)

    def no_live_dispatch(transition, *_):
        FORBIDDEN_DISPATCHES.append(transition)
        raise AssertionError("ASM tests refuse live hook-hub dispatch")

    dispatch_guard = mock.patch.object(asm, "dispatch", side_effect=no_live_dispatch)
    dispatch_guard.start()
    unittest.addModuleCleanup(dispatch_guard.stop)
    redis = DisposableRedis()

    def close_owned():
        redis.close()  # Also runs when module setup fails.
        if redis.process is not None:
            assert redis.process.poll() is not None, "owned Redis child survived teardown"
        if redis.directory is not None:
            assert not Path(redis.directory.name).exists(), "Redis temporary data survived teardown"
        print("ASM teardown: owned child reaped; temporary data removed", file=sys.stderr)

    unittest.addModuleCleanup(close_owned)
    redis.start()
    URL, PREFIX = redis.url, redis.prefix
    print(f"ASM disposable Redis pid={redis.process.pid} port={redis.port} namespace={PREFIX}",
          file=sys.stderr)

    def audit_namespace():
        no_external_attempts()
        with Connection(URL) as conn:
            cursor = "0"
            while True:
                cursor, keys = conn.command("SCAN", cursor, "COUNT", "1000")
                if any(not key.startswith(PREFIX) for key in keys):
                    raise AssertionError(f"Redis keys escaped the test namespace: {keys}")
                if cursor == "0":
                    break
        print("ASM namespace audit: no unprefixed keys; no external connections or dispatch",
              file=sys.stderr)

    unittest.addModuleCleanup(audit_namespace)
    env = mock.patch.dict(os.environ, {
        "BLOODBANK_ASM": "false", "ASM_REDIS_URL": URL,
        "TOOLING_REDIS_URL": URL, "REDIS_URL": URL,
    })
    env.start()
    unittest.addModuleCleanup(env.stop)


class RedisTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.prefix = f"{PREFIX}{self.id()}:"
        self.scope = "test-scope"
        self.live = f"{self.prefix}asm:live"
        self.seen = f"{self.prefix}asm:seen"
        self.channel = f"{self.prefix}asm:transitions"
        self.keys = [f"{self.prefix}asm:a:{self.scope}",
                     f"{self.prefix}asm:t:{self.scope}",
                     f"{self.prefix}asm:lane:{self.scope}", self.live, "",
                     self.seen, self.channel]
        self.addCleanup(self._clean)
        self._clean()

    def _clean(self) -> None:
        with Connection(URL) as conn:
            cursor = "0"
            keys = []
            while True:
                cursor, batch = conn.command("SCAN", cursor, "MATCH", f"{self.prefix}*")
                keys.extend(batch)
                if cursor == "0":
                    break
            if keys:
                conn.command("DEL", *keys)


class LuaArbiterTest(RedisTestCase):
    """The Lua is the serialization point; these are its invariants."""

    def fire(self, signal: str, *, lane: str = "main", meta: dict | None = None,
             conn: Connection | None = None) -> object:
        meta = {"cli": "test", "pid": 1, "cwd": "/tmp"} if meta is None else meta
        args = [signal, 900, lane, json.dumps(meta),
                asm.LANE_GRACE_MS, asm.ERR_GRACE_MS, asm.ATTENTION_MS, 500,
                self.scope]
        owns = conn is None
        conn = conn or Connection(URL)
        try:
            return conn.command("EVAL", LUA, len(self.keys), *self.keys, *args)
        finally:
            if owns:
                conn.close()

    def state(self) -> dict[str, str]:
        with Connection(URL) as conn:
            raw = conn.command("HGETALL", self.keys[0])
        return {raw[i]: raw[i + 1] for i in range(0, len(raw), 2)} if raw else {}

    def edges(self) -> list[dict]:
        with Connection(URL) as conn:
            entries = conn.command("XRANGE", self.keys[1], "-", "+")
        out = []
        for entry in entries or []:
            fields = entry[1]
            out.append(json.loads(dict(zip(fields[::2], fields[1::2]))["j"]))
        return out

    # -- the load-bearing property -----------------------------------------

    def test_concurrent_signals_collapse_to_one_edge(self):
        """N racing hooks must produce ONE edge, not N.

        This is the entire reason the reducer can live in the hook process with
        no owning daemon: EVAL is the serialization point, and the counter
        deltas are commutative so arrival order cannot matter.
        """
        self.fire("prompt")
        errors: list[BaseException] = []

        def worker(signal: str) -> None:
            try:
                self.fire(signal)
            except BaseException as exc:      # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=("tool_req",))
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(int(self.state()["tools"]), 8)

        threads = [threading.Thread(target=worker, args=("tool_done",))
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(int(self.state()["tools"]), 0)

        seq = [(e["from"], e["to"]) for e in self.edges()]
        self.assertEqual(
            seq,
            [("none", "working"), ("working", "tool_running"),
             ("tool_running", "working")],
            f"17 signals should yield 3 edges, got {len(seq)}: {seq}",
        )

    def test_noop_edge_never_escapes(self):
        """A self-transition must return nil, or handlers fire on nothing."""
        self.assertTrue(self.fire("prompt"))
        self.assertIsNone(self.fire("prompt"))
        self.assertEqual(len(self.edges()), 1)

    # -- the traps that were found the hard way -----------------------------

    def test_json_null_in_meta_does_not_abort_the_script(self):
        """cjson decodes null to a TRUTHY lightuserdata, so `x or ''` misses it.

        Before core/asm.lua coerced through s(), one null anywhere in meta
        aborted the whole script with "arguments must be strings or integers"
        and the state write vanished silently behind the fail-open wrapper.
        """
        meta = {k: None for k in
                ("cli", "pid", "starttime", "cwd", "basis", "zellij_session",
                 "zellij_pane", "correlationid", "session_id", "last_role")}
        result = self.fire("prompt", meta=meta)
        self.assertTrue(result)
        self.assertEqual(json.loads(result)["to"], "working")

    def test_orphan_subagent_stop_cannot_underflow(self):
        """claude has NO invocation_start binding, so SubagentStop is orphaned.

        615 invocation.completed against 0 invocation.started in 3 days. A
        naive counter would go negative and wedge the machine.
        """
        self.fire("prompt")
        for _ in range(5):
            self.fire("sub_done", lane="ghost")
        self.assertEqual(int(self.state()["subs"]), 0)
        self.assertEqual(self.state()["state"], "working")

    def test_quiesce_zeroes_counters_so_codex_cannot_wedge(self):
        """codex PostToolUse fires on ~2% of requests (17/734 over 6h).

        Pairing tool_req against tool_done alone strands every codex agent in
        tool_running forever; the unconditional zeroing at a turn boundary is
        the escape hatch, so a dropped signal self-repairs within one turn.
        """
        self.fire("prompt")
        for _ in range(20):
            self.fire("tool_req")             # 20 requests, ZERO completions
        self.assertEqual(self.state()["state"], "tool_running")
        self.fire("quiesce")
        self.assertEqual(self.state()["state"], "idle")
        self.assertEqual(int(self.state()["tools"]), 0)

    def test_first_lane_seen_is_main(self):
        """CLAUDE_CODE_SESSION_ID is set in EVERY child Claude Code spawns —
        hook runners included — so it cannot mean "this is a subagent".

        The machine calibrates instead: the first lane a scope reports is main,
        and only a DIFFERENT lane counts as delegation. Without this, every
        claude agent sits at `delegating` forever.
        """
        self.fire("prompt", lane="session-abc")       # main, whatever it is
        self.assertEqual(self.state()["state"], "working")
        self.assertEqual(int(self.state()["subs"]), 0)

        self.fire("sub_start", lane="session-abc")    # same lane => still main
        self.assertEqual(int(self.state()["subs"]), 0)

        self.fire("sub_start", lane="session-xyz")    # a real second lane
        self.assertEqual(int(self.state()["subs"]), 1)
        self.assertEqual(self.state()["state"], "delegating")

    def test_new_work_ends_the_attention_window(self):
        """`awaiting_human` was sticky for the full 30 min: only prompt/start/
        quiesce cleared blocked_until, so an agent that got a permission prompt,
        was approved, and carried on still read as blocked. Observed live at
        turn=1 tools=6 -- six tools in flight while reported as free."""
        self.fire("prompt")
        self.fire("attention")
        self.assertEqual(self.state()["state"], "awaiting_human")
        self.fire("tool_req")
        self.assertEqual(self.state()["state"], "tool_running",
                         "starting new work proves the human unblocked us")

    def test_completing_old_work_does_NOT_end_the_attention_window(self):
        """With parallel tools in flight, one COMPLETING says nothing about a
        permission prompt still open on another."""
        self.fire("prompt")
        self.fire("tool_req")
        self.fire("tool_req")
        self.fire("attention")
        self.assertEqual(self.state()["state"], "awaiting_human")
        self.fire("tool_done")
        self.assertEqual(self.state()["state"], "awaiting_human")

    def test_looking_at_it_ends_the_attention_window(self):
        """A bell you have already walked over to must stop ringing.

        Otherwise it rings for the full 30-minute cap after you have dealt with
        it, and a signal that keeps firing after it is resolved is one you learn
        to ignore -- which costs the bell its entire value.
        """
        self.fire("prompt")
        self.fire("attention")
        self.assertEqual(self.state()["state"], "awaiting_human")
        self.fire("ack")
        self.assertEqual(self.state()["state"], "working",
                         "acknowledged: back to whatever the counters say")

    def test_ack_does_not_clear_a_failure(self):
        """`failed` deliberately survives a glance. A failed turn is not
        resolved by being seen, and a red that vanishes the moment you look at
        it is a red nobody can ever read."""
        self.fire("prompt")
        self.fire("fail")
        self.assertEqual(self.state()["state"], "failed")
        self.fire("ack")
        self.assertEqual(self.state()["state"], "failed")

    def test_ack_never_mints_a_row(self):
        """An ack is a statement ABOUT an agent, not a claim that one exists.

        Every other signal comes from the agent's own process; this one comes
        from a SURFACE, which can be looking at a pane whose row already
        expired. Minting one here would resurrect a dead agent as `idle` every
        time the human walked past its tab.
        """
        self.assertIsNone(self.fire("ack"))
        self.assertEqual(self.state(), {})

    def test_ack_on_a_working_agent_is_a_no_op_edge(self):
        """Nothing is waiting, so nothing changes and no handler should fire."""
        self.fire("prompt")
        self.assertEqual(self.state()["state"], "working")
        self.assertIsNone(self.fire("ack"))
        self.assertEqual(self.state()["state"], "working")

    def test_discovery_seeds_an_unobserved_agent_as_unknown_never_idle(self):
        """It would be easy to call a quiet agent idle -- an active one fires
        hooks constantly, so silence really does suggest rest. But that is an
        INFERENCE, and some CLIs in AGENT_COMMS have no hooks wired at all, for
        which `idle` would simply be wrong."""
        self.fire("discover", meta={"cli": "codex", "pid": 1, "cwd": "/tmp",
                                    "basis": "discovered"})
        self.assertEqual(self.state()["state"], "unknown")

    def test_discovery_never_overwrites_an_observed_state(self):
        self.fire("prompt")
        self.fire("tool_req")
        self.assertEqual(self.state()["state"], "tool_running")
        self.fire("discover", meta={"cli": "claude", "pid": 1, "cwd": "/tmp",
                                    "basis": "discovered"})
        self.assertEqual(self.state()["state"], "tool_running")

    def test_discovery_never_downgrades_an_observed_basis(self):
        """The sweeper resolves identity from /proc and would otherwise stamp
        the generic `discovered` over a richer proc-env/agent-env basis on every
        15s tick."""
        self.fire("prompt", meta={"cli": "claude", "pid": 1, "cwd": "/tmp",
                                  "basis": "proc-env"})
        self.assertEqual(self.state()["basis"], "proc-env")
        self.fire("discover", meta={"cli": "claude", "pid": 1, "cwd": "/tmp",
                                    "basis": "discovered"})
        self.assertEqual(self.state()["basis"], "proc-env")

    def test_a_rediscovered_row_emits_no_edge(self):
        """A discovery edge must not reach handlers: one handler per agent on
        every cold start is 70 subprocesses here."""
        self.assertTrue(self.fire("discover", meta={"cli": "codex", "pid": 1,
                                                    "cwd": "/tmp"}))
        self.assertIsNone(self.fire("discover", meta={"cli": "codex", "pid": 1,
                                                      "cwd": "/tmp"}))

    def test_a_glance_answers_a_bell(self):
        self.fire("prompt")
        self.fire("attention", meta={"cli": "t", "pid": 1, "cwd": "/tmp",
                                     "attention_kind": "bell"})
        self.assertEqual(self.state()["state"], "awaiting_human")
        self.assertEqual(self.state()["block_kind"], "bell")
        self.assertTrue(self.fire("ack"))
        self.assertEqual(self.state()["state"], "working")

    def test_a_glance_does_NOT_answer_a_gate(self):
        """A permission prompt is answered by a KEYPRESS, not by being seen.
        Clearing it on sight reports `working` for an agent that is still
        blocked -- the exact false negative this split exists to remove."""
        self.fire("prompt")
        self.fire("tool_req")
        self.fire("attention", meta={"cli": "t", "pid": 1, "cwd": "/tmp",
                                     "attention_kind": "gate"})
        self.assertEqual(self.state()["block_kind"], "gate")
        self.assertIsNone(self.fire("ack"), "a surface must not clear a gate")
        self.assertEqual(self.state()["state"], "awaiting_human")

    def test_a_gate_ends_when_the_work_drains(self):
        """A claude gate is raised AFTER PreToolUse, so tool_req can never end
        it. The only proof an answer arrived is that the tool COMPLETED."""
        self.fire("prompt")
        self.fire("tool_req")
        self.fire("attention", meta={"cli": "t", "pid": 1, "cwd": "/tmp",
                                     "attention_kind": "gate"})
        self.fire("tool_done")
        self.assertEqual(self.state()["state"], "working")
        self.assertEqual(self.state()["block_kind"], "")

    def test_a_bell_after_a_gate_cannot_unlock_the_gate(self):
        """Why two scalars and not one field plus a kind: a single scalar would
        be overwritten by the later bell, and the glance would clear both."""
        self.fire("prompt")
        self.fire("tool_req")
        self.fire("attention", meta={"cli": "t", "pid": 1, "cwd": "/tmp",
                                     "attention_kind": "gate"})
        self.fire("attention", meta={"cli": "t", "pid": 1, "cwd": "/tmp",
                                     "attention_kind": "bell"})
        self.fire("ack")
        self.assertEqual(self.state()["state"], "awaiting_human",
                         "the gate must survive acking the bell")
        self.assertEqual(self.state()["block_kind"], "gate")

    def test_an_unknown_attention_kind_defaults_to_bell(self):
        """Absent kind => bell. Over-acknowledging costs a repaint;
        under-acknowledging freezes an agent until its process dies."""
        self.fire("prompt")
        self.fire("attention")
        self.assertEqual(self.state()["block_kind"], "bell")

    # -- the surface constraint, enforced structurally ----------------------

    def test_a_surface_signal_cannot_create_a_row(self):
        self.assertIsNone(self.fire("ack"))
        self.assertEqual(self.state(), {})

    def test_a_surface_signal_cannot_escalate_or_resolve(self):
        """THE regression test for the SURFACE class. If someone later adds a
        signal to SURFACE whose branch asserts activity or clears a failure, the
        positional restore after the fold must undo it -- and this fails if the
        restore is ever removed or moved above the fold."""
        self.fire("prompt")
        self.fire("tool_req")
        self.fire("fail")
        before = self.state()
        self.fire("ack")
        after = self.state()
        for field in ("turn", "tools", "err_ms", "gated_until"):
            self.assertEqual(after[field], before[field],
                             f"a surface signal moved {field}")

    def test_a_surface_signal_can_only_lower_the_bell_never_raise_it(self):
        self.fire("prompt")
        self.fire("attention")
        raised = int(self.state()["blocked_until"])
        self.fire("ack")
        self.assertEqual(int(self.state()["blocked_until"]), 0)
        self.assertGreater(raised, 0)

    def test_attention_outranks_everything(self):
        self.fire("prompt")
        self.fire("tool_req")
        self.assertEqual(self.state()["state"], "tool_running")
        self.fire("attention")
        self.assertEqual(self.state()["state"], "awaiting_human")

    def test_discovery_retains_session_and_correlation(self):
        meta = {"cli": "claude", "pid": 123, "starttime": 456,
                "session_id": "native", "correlationid": "correlation"}
        self.fire("attention", meta=meta)
        self.fire("discover", meta={"cli": "claude", "pid": 123, "starttime": 456})
        state = self.state()
        self.assertEqual((state["session_id"], state["correlationid"], state["state"]),
                         ("native", "correlation", "awaiting_human"))

    def test_gone_does_not_remove_foreign_pane_pointer(self):
        self.keys[4] = f"{self.prefix}pane"
        self.fire("prompt")
        with Connection(URL) as conn:
            conn.command("SET", self.keys[4], "other-scope")
        self.fire("gone")
        with Connection(URL) as conn:
            self.assertEqual(conn.command("GET", self.keys[4]), "other-scope")

    def test_every_key_is_bounded(self):
        """maxmemory-policy is noeviction on the box's ONLY Redis, shared with
        the nanoleaf wall and Holocene. An unbounded key is an OOM, not a leak.
        """
        self.fire("prompt")
        self.fire("tool_req")
        with Connection(URL) as conn:
            for key in (self.keys[0], self.keys[1], self.keys[3]):
                self.assertGreater(
                    conn.command("TTL", key), 0, f"{key} has no TTL"
                )


class IdentityLadderTest(unittest.TestCase):
    """Identity must never fall back to the pane; measured, not assumed."""

    def test_hub_uses_caller_not_hub_ancestry_and_rejects_reuse(self):
        table = {20: ("sh", 21, 2), 21: ("claude", 1, 123),
                 30: ("claude", 1, 999)}
        with mock.patch.dict(os.environ, {"BB_HOOK_PARENT_PID": "20",
                                          "BB_HOOK_AGENT_PID": "30",
                                          "BB_HOOK_AGENT_START": "100"}, clear=True), \
             mock.patch.object(asm, "proc_stat", side_effect=table.get):
            self.assertEqual(asm.resolve_scope("claude", {}),
                             ("", "unobservable", 0, 0))
        with mock.patch.dict(os.environ, {"BB_HOOK_PARENT_PID": "20"}, clear=True), \
             mock.patch.object(asm, "proc_stat", side_effect=table.get):
            self.assertEqual(asm.resolve_scope("claude", {}),
                             ("claude:p:21.123", "proc-walk", 21, 123))

    def test_hub_missing_caller_is_not_hub_fallback(self):
        with mock.patch.dict(os.environ, {"BB_HOOK_PARENT_PID": "900"}, clear=True), \
             mock.patch.object(asm, "proc_stat", return_value=None):
            self.assertEqual(asm.resolve_scope("claude", {}), ("", "unobservable", 0, 0))

    def test_captured_identity_requires_matching_starttime(self):
        with mock.patch.dict(os.environ, {"BB_HOOK_PARENT_PID": "900",
                                          "BB_HOOK_AGENT_PID": "20",
                                          "BB_HOOK_AGENT_START": "42"}, clear=True), \
             mock.patch.object(asm, "proc_stat", side_effect=lambda pid: ("claude", 1, 42) if pid == 20 else None):
            self.assertEqual(asm.resolve_scope("claude", {}),
                             ("claude:p:20.42", "proc-captured", 20, 42))

    def test_proc_stat_parses_a_comm_containing_spaces_and_parens(self):
        got = asm.proc_stat(os.getpid())
        self.assertIsNotNone(got)
        comm, ppid, starttime = got
        self.assertEqual(ppid, os.getppid())
        self.assertGreater(starttime, 0)

    def test_proc_stat_of_a_dead_pid_is_none(self):
        self.assertIsNone(asm.proc_stat(2 ** 31 - 1))

    def test_ladder_falls_to_ppid_when_nothing_else_matches(self):
        scope, basis, _, _ = asm.resolve_scope("no-such-cli", {})
        self.assertEqual(basis, "ppid")
        self.assertTrue(scope.startswith("no-such-cli:x:"))

    def test_ladder_uses_a_native_session_id_for_headless_agents(self):
        """The hermes fleet is 0/1292 paned and its comm never matches, so it
        lands on rung 3 — the rung that keeps 28 PMs from vanishing."""
        scope, basis, _, _ = asm.resolve_scope(
            "no-such-cli", {"session_id": "cron_aec0b33a1d07_x"}
        )
        self.assertEqual(basis, "sid")
        self.assertEqual(scope, "no-such-cli:s:cron_aec0b33a1d07_x")

    def test_scope_carries_starttime_so_pid_reuse_cannot_collide(self):
        scope, _, _, _ = asm.resolve_scope("no-such-cli", {})
        self.assertRegex(scope, r":x:\d+\.\d+$")

    def test_lane_reports_identity_not_judgement(self):
        """_lane must never decide 'this is a subagent' — only asm.lua can.

        The env is cleared explicitly: this suite is itself run BY an agent CLI,
        so CLAUDE_CODE_SESSION_ID is set in the test process and would leak in.
        """
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            self.assertEqual(asm._lane("prompt", {}), "main")
            self.assertEqual(asm._lane("sub_start", {}), "anon")
            self.assertEqual(
                asm._lane("prompt", {"payload": {"agent_id": "codex-sub-1"}}),
                "codex-sub-1",
            )
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "sess-1"}):
            self.assertEqual(asm._lane("prompt", {}), "sess-1")

    def test_failure_detection_reads_the_raw_payload(self):
        self.assertFalse(asm._failed({"tool_name": "Bash"}))
        self.assertTrue(asm._failed({"payload": {"extra": {"error_type": "X"}}}))
        self.assertTrue(asm._failed({"payload": {"extra": {"status": "failed"}}}))
        self.assertTrue(asm._failed({"error": "boom"}))


class SweeperTest(RedisTestCase):
    """`stale` and `gone` — the two states no event can ever produce."""

    def seed(self, *signals: str, pid: int, starttime: int) -> None:
        meta = {"cli": "sweeptest", "pid": pid, "starttime": starttime,
                "cwd": "/tmp"}
        with Connection(URL) as conn:
            for sig in signals:
                conn.command(
                    "EVAL", LUA, len(self.keys), *self.keys,
                    sig, 900, "main", json.dumps(meta), asm.LANE_GRACE_MS,
                    asm.ERR_GRACE_MS, asm.ATTENTION_MS, 500, self.scope,
                )

    def age(self, ms: int) -> None:
        """Backdate last_ms so the agent looks silent."""
        with Connection(URL) as conn:
            now = int(conn.command("TIME")[0]) * 1000
            conn.command("HSET", self.keys[0], "last_ms", str(now - ms))

    def sweep(self, discover: bool = False) -> dict:
        """discover=False by default: sweep_once seeds every REAL agent process
        on the box into whichever live_key it is given, which would pollute an
        isolated test index with 70 rows."""
        with Connection(URL) as conn:
            return sweep.sweep_once(conn, live_key=self.live, discover=discover, prefix=self.prefix)

    def state(self) -> str:
        with Connection(URL) as conn:
            return conn.command("HGET", self.keys[0], "state") or ""

    # -- gone ---------------------------------------------------------------

    def test_dead_process_is_observed_gone_and_reaped(self):
        """Exit is not an event; /proc is the only oracle."""
        dead_pid = 2 ** 31 - 1
        self.seed("prompt", "tool_req", pid=dead_pid, starttime=1)
        self.assertEqual(self.state(), "tool_running")

        summary = self.sweep()
        self.assertEqual(summary["gone"], 1)
        self.assertEqual([(e["from"], e["to"]) for e in summary["transitions"]],
                         [("tool_running", "gone")])
        with Connection(URL) as conn:
            self.assertEqual(conn.command("EXISTS", self.keys[0]), 0)
            self.assertIsNone(conn.command("ZSCORE", self.live, self.scope))

    def test_a_recycled_pid_cannot_inherit_a_dead_agents_row(self):
        """Same pid, different starttime => a different process => gone."""
        self.seed("prompt", pid=os.getpid(), starttime=999999999)
        self.assertEqual(self.sweep()["gone"], 1)

    def test_a_live_process_is_left_alone(self):
        self.seed("prompt", pid=os.getpid(),
                  starttime=asm.proc_stat(os.getpid())[2])
        summary = self.sweep()
        self.assertEqual(summary["gone"], 0)
        self.assertEqual(self.state(), "working")

    def test_a_stopped_shared_gateway_does_not_prove_profile_exit(self):
        self.seed("prompt", pid=0, starttime=0)
        with Connection(URL) as conn:
            conn.command("HSET", self.keys[0], "basis", "agent-env",
                         "profile", "stopped-pm")
            summary = sweep.sweep_once(conn, live_key=self.live, discover=False, prefix=self.prefix)
        self.assertEqual(summary["gone"], 0)
        with Connection(URL) as conn:
            self.assertEqual(conn.command("EXISTS", self.keys[0]), 1)

    def test_a_hermes_profile_with_no_gateway_unit_is_only_unobservable(self):
        """Never claim `gone` for something you merely cannot see."""
        self.seed("prompt", pid=0, starttime=0)
        with Connection(URL) as conn:
            conn.command("HSET", self.keys[0], "basis", "agent-env",
                         "profile", "never-deployed-pm")
            summary = sweep.sweep_once(conn, live_key=self.live, discover=False, prefix=self.prefix)
        self.assertEqual(summary["gone"], 0)
        with Connection(URL) as conn:
            self.assertEqual(conn.command("EXISTS", self.keys[0]), 1)

    def test_a_live_gateway_keeps_its_profile_row(self):
        me = os.getpid()
        self.seed("prompt", pid=0, starttime=0)
        with Connection(URL) as conn:
            conn.command("HSET", self.keys[0], "basis", "agent-env",
                         "profile", "live-pm")
            found = {"scope": self.scope, "cli": "hermes", "pid": me,
                     "starttime": asm.proc_stat(me)[2], "cwd": "/", "profile": "live-pm",
                     "session": "", "pane": ""}
            with mock.patch.object(sweep.agent_discovery, "discover", return_value=[found]):
                summary = sweep.sweep_once(conn, live_key=self.live, discover=True, prefix=self.prefix)
        self.assertEqual(summary["gone"], 0)
        self.assertEqual(self.state(), "working")

    def test_headless_agents_are_never_claimed_gone(self):
        """A sid-based scope (the Hermes fleet) has no pid to observe. Claiming
        `gone` for it would be a guess wearing an observation's clothes."""
        self.seed("prompt", "tool_req", pid=0, starttime=0)
        self.assertEqual(self.sweep()["gone"], 0)
        self.assertEqual(self.state(), "tool_running")

    # -- stale --------------------------------------------------------------

    def test_a_wedged_agent_goes_stale(self):
        me = os.getpid()
        self.seed("prompt", "tool_req", pid=me,
                  starttime=asm.proc_stat(me)[2])
        self.age(sweep.STALE_MS + 60_000)
        summary = self.sweep()
        self.assertEqual(summary["stale"], 1)
        self.assertEqual(self.state(), "stale")

    def test_stale_self_heals_on_a_late_signal(self):
        me = os.getpid()
        st = asm.proc_stat(me)[2]
        self.seed("prompt", "tool_req", pid=me, starttime=st)
        self.age(sweep.STALE_MS + 60_000)
        self.sweep()
        self.assertEqual(self.state(), "stale")
        self.seed("tool_done", pid=me, starttime=st)
        self.assertEqual(self.state(), "working")

    def test_idle_never_goes_stale(self):
        """Idle is a resting state, not a fault. An agent waiting on you all
        afternoon must not redden the board."""
        me = os.getpid()
        self.seed("prompt", "quiesce", pid=me, starttime=asm.proc_stat(me)[2])
        self.age(sweep.STALE_MS * 10)
        self.assertEqual(self.sweep()["stale"], 0)
        self.assertEqual(self.state(), "idle")

    def test_awaiting_human_never_goes_stale(self):
        """Blocked on a person is not wedged. Reddening it trains you to
        ignore the one signal that means something."""
        me = os.getpid()
        self.seed("prompt", "tool_req", "attention", pid=me,
                  starttime=asm.proc_stat(me)[2])
        self.age(sweep.STALE_MS * 10)
        self.assertEqual(self.sweep()["stale"], 0)
        self.assertEqual(self.state(), "awaiting_human")

    # -- hygiene ------------------------------------------------------------

    def test_an_unknown_agent_is_never_called_stale(self):
        me = os.getpid()
        self.seed("discover", pid=me, starttime=asm.proc_stat(me)[2])
        self.assertEqual(self.state(), "unknown")
        self.age(sweep.STALE_MS * 10)
        self.assertEqual(self.sweep()["stale"], 0)

    def test_holocene_stat_reports_observed_agents_and_rolls_up_the_rest(self):
        """A dashboard that shows 70 `unknown` cards shows nothing."""
        me = os.getpid()
        self.seed("prompt", pid=me, starttime=asm.proc_stat(me)[2])
        with Connection(URL) as conn:
            conn.command("ZADD", self.live, "1", self.scope)
            count = sweep.write_holocene_stat(conn, live_key=self.live, prefix=self.prefix)
            raw = conn.command("GET", f"{self.prefix}{sweep.HOLOCENE_STAT_KEY}")
            ttl = conn.command("TTL", f"{self.prefix}{sweep.HOLOCENE_STAT_KEY}")
        payload = json.loads(raw)
        self.assertEqual(payload["id"], "agent-state-machine")
        # normalizeSnapshot() in holocene/apps/api/src/tooling.ts accepts only
        # these four and silently falls back to "unknown" for anything else,
        # which is how the card first shipped reading `unknown` while fully
        # populated.
        self.assertIn(payload["status"],
                      ("healthy", "warning", "critical", "unknown"))
        self.assertEqual(payload["value"]["view"]["kind"], "collection")
        self.assertGreaterEqual(count, 1)
        item = payload["value"]["items"][0]
        for key in ("id", "label", "severity", "statusLabel", "summary", "detail"):
            self.assertIn(key, item)
        self.assertIn(item["severity"], ("ok", "warning", "critical", "unknown"))
        # Under two sweeper ticks, so a dead sweeper reads as missing rather
        # than as a frozen-but-plausible board.
        self.assertGreater(ttl, 0)
        self.assertLessEqual(ttl, sweep.HOLOCENE_STAT_TTL)
        self.assertLess(sweep.HOLOCENE_STAT_TTL, 15 * 2 + 90)

    def test_board_health_ignores_the_discovered_only_rollup(self):
        """An agent we have merely found is not evidence of anything wrong, so
        the rollup must not drag a healthy board to `unknown`."""
        me = os.getpid()
        self.seed("prompt", pid=me, starttime=asm.proc_stat(me)[2])
        with Connection(URL) as conn:
            conn.command("ZADD", self.live, "1", self.scope)
            sweep.write_holocene_stat(conn, live_key=self.live, prefix=self.prefix)
            payload = json.loads(conn.command("GET", f"{self.prefix}{sweep.HOLOCENE_STAT_KEY}"))
        self.assertEqual(payload["status"], "healthy")

    def test_severity_covers_every_state_the_machine_can_emit(self):
        emitted = {"starting", "working", "tool_running", "delegating",
                   "awaiting_human", "failed", "stale", "gone", "idle"}
        self.assertTrue(emitted <= set(sweep.SEVERITY),
                        f"unmapped states: {emitted - set(sweep.SEVERITY)}")

    def test_ghost_index_entries_are_reaped(self):
        """The hash TTL'd out but the index survived it."""
        with Connection(URL) as conn:
            conn.command("ZADD", self.live, "1", "no-such-scope")
            summary = sweep.sweep_once(conn, live_key=self.live, discover=False, prefix=self.prefix)
            self.assertEqual(summary["reaped"], 1)
            self.assertIsNone(conn.command("ZSCORE", self.live, "no-such-scope"))

    def test_the_telemetry_hash_is_never_the_production_one(self):
        """asm:seen is global no matter which live index a caller passes, so a
        suite firing through the real Lua wrote sweeptest|* fields straight into
        the telemetry Holocene reads. It is KEYS[6] now."""
        me = os.getpid()
        self.seed("prompt", pid=me, starttime=asm.proc_stat(me)[2])
        with Connection(URL) as conn:
            polluted = [k for k in (conn.command("HKEYS", "asm:seen") or [])
                        if k.startswith(("sweeptest|", "asmtest"))]
            self.assertEqual(polluted, [],
                             f"test data leaked into production telemetry: {polluted}")

    def test_sweeper_publishes_its_own_liveness(self):
        with Connection(URL) as conn:
            sweep.sweep_once(conn, live_key=self.live, discover=False, prefix=self.prefix)
            self.assertTrue(conn.command("GET", f"{self.prefix}asm:sweeper"))
            self.assertGreater(conn.command("TTL", f"{self.prefix}asm:sweeper"), 0)


class HermesIdentityTest(unittest.TestCase):
    """A Hermes agent is a PROFILE, not a process."""

    def test_hermes_home_gives_one_stable_scope_per_profile(self):
        """One profile runs as a long-lived per-profile gateway AND as N
        transient hermes-worker-proc_*.scope units. Keying on the process files
        one PM as many agents -- 9 concurrent james-brennan-pm workers were live
        on this box while this was written."""
        with mock.patch.dict(os.environ, {
            "HERMES_HOME": "/home/delorenj/.hermes/profiles/james-brennan-pm"
        }):
            scope, basis, pid, st = asm.resolve_scope("hermes", {})
        self.assertEqual(scope, "hermes:a:james-brennan-pm")
        self.assertEqual(basis, "agent-env")
        self.assertEqual((pid, st), (0, 0),
                         "identity must carry no pid; liveness is the unit's job")

    def test_a_trailing_slash_does_not_change_identity(self):
        with mock.patch.dict(os.environ, {
            "HERMES_HOME": "/home/delorenj/.hermes/profiles/infra-pm/"
        }):
            self.assertEqual(asm.resolve_scope("hermes", {})[0],
                             "hermes:a:infra-pm")

    def test_the_fleet_router_is_never_an_agent(self):
        """hermes-fleet-bloodbank-gateway.service presents exactly like a
        profile but is ONE unit representing all 25 PMs. Keying anything on it
        collapses the whole fleet into a single row and marks every PM gone on
        one restart."""
        with mock.patch.dict(os.environ, {
            "HERMES_HOME": "/home/delorenj/.hermes/profiles/fleet-bloodbank-gateway"
        }):
            scope, basis, _, _ = asm.resolve_scope("hermes", {})
        self.assertNotIn(":a:", scope)
        self.assertNotEqual(basis, "agent-env")

    def test_the_env_rung_outranks_the_ancestry_walk(self):
        """A worker scope's ancestry DOES contain a `hermes` process, but a
        transient per-invocation one. The env rung must win or every cron tick
        mints a new agent."""
        keys = list(asm.IDENTITY_ENV_FOR_CLI)
        self.assertIn("hermes", keys)
        with mock.patch.dict(os.environ, {
            "HERMES_HOME": "/home/delorenj/.hermes/profiles/deckard-pm"
        }):
            self.assertEqual(asm.resolve_scope("hermes", {})[1], "agent-env")

    def test_other_clis_are_unaffected(self):
        with mock.patch.dict(os.environ, {
            "HERMES_HOME": "/home/delorenj/.hermes/profiles/infra-pm"
        }):
            scope, basis, _, _ = asm.resolve_scope("no-such-cli", {})
        self.assertNotIn(":a:", scope)


class GhostInventoryTest(RedisTestCase):
    def test_inventory_scans_exact_scopes_without_mutation(self):
        import asm_ghost_inventory as ghosts
        target = ghosts.SCOPES[0]
        with Connection(URL) as conn:
            conn.command("HSET", f"{self.prefix}asm:a:{target}", "cli", "claude", "zellij_session", "s", "zellij_pane", "1")
            conn.command("ZADD", self.live, "123", target)
            conn.command("SET", f"{self.prefix}asm:idx:pane:s:1", "other")
            conn.command("HSET", f"{self.prefix}asm:a:claude:x:22822.110150", "cli", "other")
            before = conn.command("DBSIZE")
            report = ghosts.inventory(conn, prefix=self.prefix)
            self.assertEqual(conn.command("DBSIZE"), before)
            self.assertEqual(report["rows"][0]["hash"]["cli"], "claude")
            self.assertEqual(report["rows"][0]["pane_value"], "other")
            self.assertEqual(report["rows"][0]["live_score"], "123")
            self.assertEqual(len(report["rows"][0]["present_keys"]), 1)


class BoardWalkUpTest(unittest.TestCase):
    """cwd -> board. No inheritance, exact match, broken manifests stop the walk."""

    def test_project_id_is_case_insensitive_and_owns_the_slug_alias(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / ".project.json"
            nested = Path(directory) / "src"
            nested.mkdir()
            for spelling in ("px", "PX", "Px"):
                with self.subTest(project_id=spelling):
                    manifest.write_text(json.dumps({
                        "project_id": spelling,
                        "project_slug": "obsolete-name",
                        "ticket_provider": {"board_id": "plane-uuid", "identifier": "PX"},
                    }))
                    resolved = board.board_for(nested)
                    self.assertEqual(resolved["project_id"], "px")
                    self.assertEqual(resolved["slug"], resolved["project_id"])
                    self.assertEqual(resolved["board_id"], "plane-uuid")
                    self.assertEqual(resolved["identifier"], "PX")

    def test_legacy_manifest_identity_is_normalized_without_a_second_key(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / ".project.json").write_text(json.dumps({
                "project_slug": "LEGACY",
                "ticket_provider": {"board_id": "legacy-board"},
            }))
            resolved = board.board_for(directory)
            self.assertEqual(resolved["project_id"], "legacy")
            self.assertEqual(resolved["slug"], "legacy")

    def test_non_object_manifest_stops_the_walk(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / ".project.json").write_text("[]")
            self.assertIsNone(board.board_for(directory))

    def test_a_submodule_resolves_to_its_own_board_not_the_parents(self):
        """Four registered projects live under 33GOD, so a naive
        cwd.startswith(repo_path) hands every submodule agent to 33GOD."""
        root = board.board_for("/home/delorenj/code/33GOD")
        bb = board.board_for("/home/delorenj/code/33GOD/bloodbank/services/agent-hooks")
        if root is None or bb is None:
            self.skipTest("33GOD checkout not present")
        self.assertNotEqual(root["board_id"], bb["board_id"])
        self.assertEqual(root["identifier"], "33GOD")
        self.assertEqual(bb["identifier"], "BB")

    def test_a_subdirectory_inherits_from_its_own_repo_root(self):
        a = board.board_for("/home/delorenj/code/33GOD")
        b = board.board_for("/home/delorenj/code/33GOD/krebs")
        if a is None:
            self.skipTest("33GOD checkout not present")
        self.assertEqual(a["board_id"], b["board_id"])

    def test_a_manifest_without_a_board_stops_the_walk(self):
        """A child manifest without ticket_provider must not inherit a board."""
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = root / "unbound"
            child.mkdir()
            (root / ".project.json").write_text(json.dumps({
                "project_id": "parent", "ticket_provider": {"board_id": "parent-board"},
            }))
            (child / ".project.json").write_text(json.dumps({"project_id": "unbound"}))
            self.assertEqual(board.board_for(root)["board_id"], "parent-board")
            self.assertIsNone(board.board_for(child))

    def test_no_manifest_anywhere_is_none_not_an_error(self):
        self.assertIsNone(board.board_for("/tmp"))

    def test_a_broken_manifest_does_not_climb_past_itself(self):
        import tempfile
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            (Path(d) / ".project.json").write_text("{ this is not json")
            sub = Path(d) / "nested"
            sub.mkdir()
            self.assertIsNone(board.board_for(sub))


class AgentDiscoveryTest(unittest.TestCase):
    """/proc is the live registry -- asm:live is not."""

    def test_discovery_finds_this_very_process_tree(self):
        # CI need not have a coding agent installed. Exercise the real /proc
        # walk with this owned Python process as the recognized comm instead.
        comm = asm.proc_stat(os.getpid())[0]
        with mock.patch.object(agents, "AGENT_COMMS", (*agents.AGENT_COMMS, comm)):
            found = agents.discover()
            self.assertIn(os.getpid(), [a["pid"] for a in found])
            for a in found:
                self.assertIn(a["cli"], agents.AGENT_COMMS)
                self.assertGreater(a["pid"], 0)
                self.assertTrue(a["scope"])

    def test_scope_matches_what_the_hook_itself_would_mint(self):
        """Discovery must join to ASM rows without a second convention."""
        for a in agents.discover():
            if a["cli"] == "hermes" and a["profile"]:
                self.assertEqual(a["scope"], f"hermes:a:{a['profile']}")
            else:
                self.assertEqual(a["scope"],
                                 f"{a['cli']}:p:{a['pid']}.{a['starttime']}")

    def test_the_fleet_router_is_not_discovered_as_an_agent(self):
        self.assertFalse([a for a in agents.discover()
                          if a["profile"] in asm.NOT_AN_AGENT_PROFILE])

    def test_for_board_matches_exactly_never_by_path_prefix(self):
        all_agents = agents.discover()
        root = board.board_for("/home/delorenj/code/33GOD")
        if root is None:
            self.skipTest("33GOD checkout not present")
        for a in agents.for_board(root["board_id"], all_agents):
            self.assertEqual(a["board"]["board_id"], root["board_id"])
            self.assertNotEqual(a["board"]["identifier"], "BB",
                                "a submodule agent leaked onto the parent board")


class ScriptShaTest(unittest.TestCase):
    """The bug that made every future asm.lua edit a silent no-op."""

    def test_the_sha_is_derived_from_the_body_not_cached(self):
        """Redis keys its script cache by SHA1 of the body, so an edited script
        MUST be a different sha by construction.

        The previous implementation cached the sha in a file. After an edit,
        EVALSHA still resolved against Redis's warm cache and silently ran the
        OLD script -- no error, new signals simply ignored. Found only because a
        freshly-added `gone` signal did nothing at all.
        """
        import hashlib

        # What actually reaches Redis is the statekit prelude + asm.lua.
        body = asm._SCRIPT.body()
        self.assertTrue(body.startswith((SERVICE_DIR / "core" / "statekit_prelude.lua").read_bytes()))
        self.assertTrue(body.endswith((SERVICE_DIR / "core" / "asm.lua").read_bytes()))
        expected = hashlib.sha1(body).hexdigest()      # noqa: S324
        self.assertEqual(asm._SCRIPT.sha(), expected)

        with Connection(URL) as conn:
            loaded = conn.command("SCRIPT", "LOAD", body)
        self.assertEqual(loaded, expected,
                         "Redis disagrees with our sha derivation")

        mutated = body + b"\n-- edit\n"
        self.assertNotEqual(hashlib.sha1(mutated).hexdigest(),   # noqa: S324
                            expected,
                            "an edited script must not reuse the old sha")


class RecordFailOpenTest(RedisTestCase):
    """A hook may never be blocked or slowed by telemetry.

    conftest.py disables the ASM for the whole suite so no test deposits a
    phantom agent into the live table. These tests re-enable it deliberately —
    and inject a connection failure, without probing an unowned endpoint.
    """

    def test_record_swallows_an_unreachable_redis(self):
        with mock.patch.dict(os.environ, {
            "BLOODBANK_ASM": "true",
            "ASM_REDIS_URL": URL,
        }), mock.patch.object(asm, "Connection", side_effect=ConnectionError("offline")) as connect:
            asm.record("claude", "bloodbank.conversation.turn.started",
                       None, {"prompt": "x"}, prefix=PREFIX)
            connect.assert_called_once_with(URL, timeout=asm.TIMEOUT)

    def test_hook_and_discovery_join_one_claude_attention_row(self):
        found = {"scope": "claude:p:21.123", "cli": "claude", "pid": 21,
                 "starttime": 123, "cwd": "/", "pane": "", "session": "", "profile": ""}
        env = {"BLOODBANK_ASM": "true", "ASM_REDIS_URL": URL, "BB_HOOK_PARENT_PID": "20"}
        table = {20: ("sh", 21, 2), 21: ("claude", 1, 123)}
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(asm, "proc_stat", side_effect=table.get), \
             mock.patch.object(asm, "dispatch"), \
             mock.patch.object(agents, "discover", return_value=[found]):
            asm.record("claude", None, "attention", {"session_id": "native"},
                       prefix=self.prefix, native_session_id="native", correlationid="corr")
            with Connection(URL) as conn:
                sweep.sweep_once(conn, prefix=self.prefix)
                self.assertEqual(conn.command("ZRANGE", self.live, 0, -1), [found["scope"]])
                raw = conn.command("HGETALL", f"{self.prefix}asm:a:{found['scope']}")
                h = dict(zip(raw[::2], raw[1::2]))
                self.assertEqual((h["state"], h["session_id"], h["correlationid"]),
                                 ("awaiting_human", "native", "corr"))

    def test_native_end_reaps_only_session_scope_while_stop_quiesces(self):
        env = {"BLOODBANK_ASM": "true", "ASM_REDIS_URL": URL,
               "BB_HOOK_PARENT_PID": "99999999"}
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(asm, "dispatch"), \
             mock.patch.object(asm, "proc_stat", return_value=None):
            payload = {"session_id": "native-end"}
            scope = "claude:s:native-end"
            asm.record("claude", "bloodbank.conversation.turn.started", None, payload,
                       prefix=self.prefix, native_session_id="native-end", correlationid="corr")
            asm.record("claude", "bloodbank.conversation.turn.completed", None, payload,
                       prefix=self.prefix, native_session_id="native-end", correlationid="corr", hook_name="Stop")
            with Connection(URL) as conn:
                self.assertEqual(conn.command("HGET", f"{self.prefix}asm:a:{scope}", "state"), "idle")
            asm.record("claude", "bloodbank.agent.session.ended", None, payload,
                       prefix=self.prefix, native_session_id="native-end", correlationid="corr", hook_name="SessionEnd")
            with Connection(URL) as conn:
                self.assertEqual(conn.command("EXISTS", f"{self.prefix}asm:a:{scope}"), 0)

    def test_all_supported_terminal_hooks_reap_sid_and_keep_full_metadata(self):
        env = {"BLOODBANK_ASM": "true", "ASM_REDIS_URL": URL, "BB_HOOK_PARENT_PID": "99999999"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(asm, "dispatch"), \
                mock.patch.object(asm, "proc_stat", return_value=None):
            for cli, hook in (("claude", "SessionEnd"), ("codex", "SessionEnd"),
                              ("copilot", "sessionEnd"), ("gemini", "SessionEnd"),
                              ("hermes", "on_session_finalize"), ("opencode", "session.deleted")):
                sid = "n" * 110 + cli
                scope = asm.session_scope(cli, sid)
                payload = {"session_id": sid}
                asm.record(cli, "bloodbank.conversation.turn.started", None, payload,
                           prefix=self.prefix, native_session_id=sid, correlationid="corr")
                with Connection(URL) as conn:
                    self.assertEqual(conn.command("HGET", f"{self.prefix}asm:a:{scope}", "session_id"), sid)
                asm.record(cli, "bloodbank.agent.session.ended", None, payload, hook_name=hook,
                           prefix=self.prefix, native_session_id=sid, correlationid="corr")
                with Connection(URL) as conn:
                    self.assertEqual(conn.command("EXISTS", f"{self.prefix}asm:a:{scope}"), 0)

    def test_live_owner_session_end_retires_metadata_without_killing_owner(self):
        env = {"BLOODBANK_ASM": "true", "ASM_REDIS_URL": URL, "BB_HOOK_PARENT_PID": "42"}
        table = {42: ("claude", 1, 123)}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(asm, "proc_stat", side_effect=table.get), mock.patch.object(asm, "dispatch"):
            payload = {"session_id": "one"}
            asm.record("claude", "bloodbank.conversation.turn.started", None, payload, prefix=self.prefix, native_session_id="one", correlationid="corr")
            asm.record("claude", "bloodbank.conversation.turn.completed", None, payload, prefix=self.prefix, native_session_id="one", correlationid="corr", hook_name="Stop")
            with Connection(URL) as c:
                self.assertEqual(c.command("HGET", f"{self.prefix}asm:a:claude:p:42.123", "session_id"), "one")
            asm.record("claude", "bloodbank.agent.session.ended", None, payload, prefix=self.prefix, native_session_id="one", correlationid="corr", hook_name="SessionEnd")
            with Connection(URL) as c:
                key = f"{self.prefix}asm:a:claude:p:42.123"
                self.assertEqual(c.command("HGET", key, "session_id"), "")
                self.assertEqual(c.command("HGET", key, "correlationid"), "")
                self.assertEqual(c.command("HGET", key, "state"), "unknown")
                asm.fire(c, "claude:p:42.123", "discover", {"cli": "claude", "pid": 42, "starttime": 123, "basis": "discovered"}, prefix=self.prefix)
                self.assertEqual(c.command("HGET", key, "session_id"), "")

    def test_profile_end_and_late_old_session_preserve_new_session(self):
        env = {"BLOODBANK_ASM": "true", "ASM_REDIS_URL": URL,
               "HERMES_HOME": "/profiles/example-pm", "BB_HOOK_PARENT_PID": "42"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(asm, "dispatch"):
            scope = "hermes:a:example-pm"
            for sid in ("one", "two"):
                asm.record("hermes", "bloodbank.conversation.turn.started", None, {"session_id": sid}, prefix=self.prefix, native_session_id=sid, correlationid=sid)
            asm.record("hermes", "bloodbank.agent.session.ended", None, {"session_id": "one"}, prefix=self.prefix, native_session_id="one", correlationid="one", hook_name="on_session_finalize")
            with Connection(URL) as c:
                key = f"{self.prefix}asm:a:{scope}"
                self.assertEqual(c.command("HGET", key, "session_id"), "two")
                self.assertEqual(c.command("HGET", key, "state"), "working")
            asm.record("hermes", "bloodbank.agent.session.ended", None, {"session_id": "two"}, prefix=self.prefix, native_session_id="two", correlationid="two", hook_name="on_session_finalize")
            with Connection(URL) as c:
                self.assertEqual(c.command("HGET", key, "session_id"), "")
                self.assertEqual(c.command("HGET", key, "state"), "unknown")

    def test_distinct_long_and_digest_literal_sessions_do_not_collide(self):
        import hashlib
        long_id = "x" * 100
        literal = "sha256:" + hashlib.sha256(long_id.encode()).hexdigest()
        self.assertNotEqual(asm.session_scope("claude", long_id), asm.session_scope("claude", literal))
        env = {"BLOODBANK_ASM": "true", "ASM_REDIS_URL": URL, "BB_HOOK_PARENT_PID": "99999999"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(asm, "proc_stat", return_value=None), mock.patch.object(asm, "dispatch"):
            for sid in (long_id, literal):
                asm.record("claude", "bloodbank.conversation.turn.started", None, {"session_id": sid}, prefix=self.prefix, native_session_id=sid)
            asm.record("claude", "bloodbank.agent.session.ended", None, {"session_id": long_id}, prefix=self.prefix, native_session_id=long_id, hook_name="SessionEnd")
            with Connection(URL) as c:
                self.assertEqual(c.command("HGET", f"{self.prefix}asm:a:{asm.session_scope('claude', literal)}", "session_id"), literal)

    def test_record_ignores_an_unmapped_event_type(self):
        with mock.patch.dict(os.environ, {"BLOODBANK_ASM": "true",
                                          "ASM_REDIS_URL": URL}):
            asm.record("claude", "bloodbank.nope.nope.nope", None, {})

    def test_record_is_a_noop_when_disabled(self):
        with mock.patch.dict(os.environ, {"BLOODBANK_ASM": "false"}):
            asm.record("claude", "bloodbank.conversation.turn.started",
                       None, {"prompt": "x"})


class IsolationBoundaryTest(RedisTestCase):
    def test_record_fire_and_sweep_never_escape_the_namespace(self):
        h = {"cli": "test", "pid": 2**31 - 1, "starttime": 1,
             "cwd": "/tmp", "zellij_session": "test-session", "zellij_pane": "1"}
        with Connection(URL, timeout=0.05) as subscriber, Connection(URL) as conn:
            subscriber.command("PSUBSCRIBE", "*")
            with mock.patch.dict(os.environ, {
                "BLOODBANK_ASM": "true", "ASM_REDIS_URL": URL,
                "ZELLIJ_SESSION_NAME": "test-session", "ZELLIJ_PANE_ID": "1",
            }), mock.patch.object(asm, "resolve_scope",
                                  return_value=(self.scope, "sid", h["pid"], 1)), \
                    mock.patch.object(asm, "dispatch") as dispatch:
                asm.record("test", "bloodbank.conversation.turn.started", None,
                           {}, prefix=self.prefix)
                dispatch.assert_called_once()
            self.assertEqual(conn.command("HGET", self.seen,
                                          "test|bloodbank.conversation.turn.started"),
                             conn.command("HGET", self.keys[0], "last_ms"))
            asm.fire(conn, self.scope, "attention", h, prefix=self.prefix)
            self.assertEqual(sweep.write_holocene_stat(conn, prefix=self.prefix), 1)
            self.assertTrue(conn.command("GET", f"{self.prefix}{sweep.HOLOCENE_STAT_KEY}"))
            self.assertEqual(conn.command("GET", f"{self.prefix}asm:idx:pane:test-session:1"),
                             self.scope)
            summary = sweep.sweep_once(conn, discover=False, prefix=self.prefix)
            self.assertEqual(summary["gone"], 1)
            self.assertTrue(conn.command("GET", f"{self.prefix}asm:sweeper"))
            for _ in range(3):
                message = subscriber.read_push()
                self.assertEqual(message[:3], ["pmessage", "*", self.channel])
            with self.assertRaises(socket.timeout):
                subscriber.read_push()
            # These are names on the DISPOSABLE instance, never production reads.
            self.assertEqual(conn.command("EXISTS", "asm:live", "asm:seen",
                                          "asm:sweeper", sweep.HOLOCENE_STAT_KEY,
                                          f"asm:a:{self.scope}", f"asm:t:{self.scope}",
                                          f"asm:lane:{self.scope}",
                                          "asm:idx:pane:test-session:1"), 0)
            cursor, keys = conn.command("SCAN", "0", "COUNT", "1000")
            self.assertEqual(cursor, "0")
            self.assertTrue(keys)
            self.assertTrue(all(key.startswith(PREFIX) for key in keys), keys)

    def test_discovery_and_run_namespace_all_sweeper_outputs(self):
        found = {"scope": self.scope, "cli": "test", "pid": os.getpid(),
                 "starttime": asm.proc_stat(os.getpid())[2], "cwd": "/tmp",
                 "profile": "", "session": "test-session", "pane": "1"}
        with mock.patch.object(sweep.agent_discovery, "discover", return_value=[found]), \
                mock.patch.object(asm, "dispatch") as dispatch:
            summary = sweep.run(prefix=self.prefix)
        self.assertNotIn("error", summary)
        self.assertEqual(summary["found"], 1)
        dispatch.assert_not_called()  # Discovery is bookkeeping, not a live alert.
        with Connection(URL) as conn:
            self.assertEqual(conn.command("HGET", self.keys[0], "state"), "unknown")
            self.assertTrue(conn.command("GET", f"{self.prefix}asm:sweeper"))
            self.assertTrue(conn.command("GET", f"{self.prefix}{sweep.HOLOCENE_STAT_KEY}"))
            self.assertEqual(conn.command("EXISTS", "asm:sweeper", "asm:live",
                                          sweep.HOLOCENE_STAT_KEY, "asm:seen"), 0)

    def test_legacy_lua_key_signatures_keep_the_namespaced_channel(self):
        # Old installed callers may omit telemetry/channel keys. That must not
        # redirect a namespaced state hash onto the live transition channel.
        with Connection(URL, timeout=0.05) as subscriber, Connection(URL) as conn:
            subscriber.command("PSUBSCRIBE", "*")
            scope = "scope:asm:a:tail"
            for count, signal in ((5, "prompt"), (6, "attention")):
                keys = [f"{self.prefix}asm:a:{scope}",
                        f"{self.prefix}asm:t:{scope}",
                        f"{self.prefix}asm:lane:{scope}", *self.keys[3:count]]
                result = conn.command(
                    "EVAL", LUA, count, *keys,
                    signal, 900, "main", json.dumps({"cli": "test"}),
                    asm.LANE_GRACE_MS, asm.ERR_GRACE_MS, asm.ATTENTION_MS,
                    500, scope,
                )
                self.assertTrue(result)
                self.assertEqual(subscriber.read_push()[:3],
                                 ["pmessage", "*", self.channel])
            with self.assertRaises(socket.timeout):
                subscriber.read_push()


class IsolationFixtureTest(unittest.TestCase):
    def test_success_teardown_reaps_process_and_temporary_data(self):
        with DisposableRedis() as redis:
            process, root = redis.process, Path(redis.directory.name)
            self.assertNotEqual(redis.port, 6379)
            self.assertTrue(redis.url.startswith(f"redis://127.0.0.1:{redis.port}/"))
            self.assertIsNone(process.poll())
            self.assertTrue(root.is_dir())
        self.assertIsNotNone(process.poll())
        self.assertFalse(root.exists())
        self.assertNotIn(redis.port, DisposableRedis.active)
        redis.close()  # Cleanup is idempotent.

    def test_assertion_failure_still_tears_down(self):
        redis = DisposableRedis()
        with self.assertRaisesRegex(AssertionError, "test failure"):
            with redis:
                root = Path(redis.directory.name)
                raise AssertionError("test failure")
        self.assertIsNotNone(redis.process.poll())
        self.assertFalse(root.exists())

    def test_readiness_failure_reaps_child_without_fallback(self):
        redis = DisposableRedis()
        with mock.patch("isolated_redis.Connection") as connect:
            with self.assertRaisesRegex(RuntimeError, "readiness timed out"):
                redis.start(readiness_timeout=0)
            connect.assert_not_called()
        self.assertIsNotNone(redis.process.poll())
        self.assertFalse(Path(redis.directory.name).exists())
        self.assertNotIn(redis.port, DisposableRedis.active)

    def test_spawn_failure_removes_temporary_data_without_fallback(self):
        redis = DisposableRedis()
        with mock.patch("isolated_redis.subprocess.Popen", side_effect=OSError("spawn failed")), \
                mock.patch("isolated_redis.Connection") as connect:
            with self.assertRaisesRegex(OSError, "spawn failed"):
                redis.start()
            connect.assert_not_called()
        self.assertFalse(Path(redis.directory.name).exists())

    def test_missing_binary_is_an_error_not_a_skip_or_external_probe(self):
        code = """
import socket, unittest
from unittest import mock
with mock.patch("shutil.which", return_value=None), \\
     mock.patch("socket.create_connection", side_effect=AssertionError("external probe")) as connect:
    suite = unittest.defaultTestLoader.discover("services/agent-hooks/tests", pattern="test_asm.py")
    result = unittest.TestResult()
    suite.run(result)
    assert result.testsRun == 0, result.testsRun
    assert len(result.errors) == 1, result.errors
    assert "require redis-server" in result.errors[0][1], result.errors
    assert not result.skipped, result.skipped
    connect.assert_not_called()
"""
        self._child(code)

    def test_import_and_discovery_ignore_hostile_ambient_urls(self):
        code = """
import unittest
from unittest import mock
with mock.patch("socket.create_connection", side_effect=AssertionError("import probe")) as connect, \\
     mock.patch("subprocess.Popen", side_effect=AssertionError("import spawn")) as spawn:
    suite = unittest.defaultTestLoader.discover("services/agent-hooks/tests", pattern="test_asm.py")
    assert suite.countTestCases() > 50
    connect.assert_not_called()
    spawn.assert_not_called()
"""
        self._child(code)

    def _child(self, code):
        for url in ("redis://127.0.0.1:6379", "redis://192.0.2.1:1"):
            with self.subTest(ambient=url):
                env = {**os.environ, **dict.fromkeys(
                    ("ASM_TEST_REDIS_URL", "ASM_REDIS_URL", "TOOLING_REDIS_URL", "REDIS_URL"),
                    url)}
                result = subprocess.run([sys.executable, "-c", code], env=env,
                                        cwd=SERVICE_DIR.parent.parent,
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_production_defaults_are_unchanged_without_network(self):
        conn = mock.Mock()
        with mock.patch.object(asm, "_eval", return_value=None) as evaluate:
            asm.fire(conn, "scope", "prompt", {})
        self.assertEqual(evaluate.call_args.args[1], [
            "asm:a:scope", "asm:t:scope", "asm:lane:scope",
            "asm:live", "", "asm:seen", "asm:transitions",
        ])
        conn.command.return_value = []
        sweep.sweep_once(conn, discover=False)
        self.assertTrue(any(call.args[:2] == ("SET", "asm:sweeper")
                            for call in conn.command.call_args_list))
        sweep.write_holocene_stat(conn)
        self.assertEqual(conn.command.call_args.args[:2], ("SET", sweep.HOLOCENE_STAT_KEY))


if __name__ == "__main__":
    unittest.main()
