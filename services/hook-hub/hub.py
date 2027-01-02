#!/usr/bin/env python3
"""hook-hub — one dispatcher for every agent CLI's hooks.

Every supported agent CLI already re-triggers into one shared lifecycle-role
vocabulary (services/agent-hooks/hooks.master.json). What never followed was the
BEHAVIOR: each concern stayed hand-wired into every CLI's native config, so
adding one meant editing six files in five dialects. This daemon is where that
behavior moves. One registry (handlers.toml) binds handlers to lifecycle roles,
and every CLI reaches it through the same `bb-hook` re-trigger.

The canonical publisher is one asynchronous execution alongside the behavioral
handlers. Broker availability never sits on the synchronous CLI response path.
Every selection and outcome is recorded in the payload-free receipt journal.

Two invariants:

  * A handler can never wedge an agent. Sync handlers share one deadline set by
    the caller's budget; async handlers are launched and forgotten behind a
    bounded pool. Every subprocess gets a timeout and is killed at it.
  * A malformed request, a missing handler binary, a broken registry -- none of
    these may take the daemon down. Failures are logged and scoped to the one
    connection or the one handler that caused them.

Stdlib-only (tomllib is stdlib on 3.11+), matching the rest of agent-hooks.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import importlib.util
import json
import os
import re
import signal
import socket
import sys
import time
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from receipts import (SCHEMA_VERSION, ReceiptStore, invocation_identity,
                      native_session_id, now_iso)
from child_evidence import child_evidence
from facts import configuration_fingerprint
from dependencies import missing_dependencies
from observations import OutboxWorker
from request_failures import RequestFailures, sniff
from publish_spool import PublishSpool, publish_event_id, spool_entry

SERVICE_DIR = Path(__file__).resolve().parent
AGENT_HOOKS_DIR = SERVICE_DIR.parent / "agent-hooks"
MASTER = AGENT_HOOKS_DIR / "hooks.master.json"
REGISTRY = Path(os.environ.get("HOOK_HUB_REGISTRY", SERVICE_DIR / "handlers.toml"))
# Host overlay: a small TOML file OUTSIDE the repo that, when present, is merged
# over the committed handlers.toml (see _overlay_registry). One overlay per host
# path, matched by Path.home(); document its format in services/hook-hub/README.md.
OVERLAY_DIR = Path(
    os.environ.get("HOOK_HUB_OVERLAY_DIR", Path.home() / ".config" / "33god")
)

# One hook request carries the whole native payload, tool_input included. 4 MiB
# matches agent-hooks/clients/base.py MAX_TURN_PAYLOAD_BYTES: a request the
# adapters would accept must not be refused by the hub. The client trims heavy
# tool_response bodies (bb-hook), so this is headroom, not the normal size.
MAX_REQUEST_BYTES = 4 << 20
READ_CHUNK = 1 << 18
ASYNC_SLOTS = int(os.environ.get("HOOK_HUB_ASYNC_SLOTS", "8"))
PUBLISH_SLOTS = max(1, int(os.environ.get("HOOK_HUB_PUBLISH_SLOTS", "2")))
# Admission includes running resolution and journal retries: no unbounded queue of
# native payloads or work submitted to the executor under registry contention.
ATTRIBUTION_SLOTS = 4
# Duplicate accounting is best-effort, payload-free and bounded across IDs.
DUPLICATE_AGGREGATE_LIMIT = 512
SHUTDOWN_GRACE = min(2.0, max(0.0, float(os.environ.get("HOOK_HUB_SHUTDOWN_GRACE", "2.0"))))
SYNC_BUDGET = float(os.environ.get("HOOK_HUB_SYNC_BUDGET", "2.5"))
MAX_SYNC_BUDGET = float(os.environ.get("HOOK_HUB_MAX_SYNC_BUDGET", "14.0"))
LOG_MAX_BYTES = 1 << 20

STATE_DIR = Path(
    os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")
) / "33god/hook-hub"
LOG_PATH = Path(os.environ.get("HOOK_HUB_LOG", STATE_DIR / "hub.log"))
RECEIPT_PATH = Path(os.environ.get("HOOK_HUB_RECEIPTS", STATE_DIR / "receipts.sqlite3"))
# Publisher work a stopping hub could not finish waits here for the next hub (publish_spool.py).
PUBLISH_SPOOL = os.environ.get("HOOK_HUB_PUBLISH_SPOOL", "")
FAILURE_PATH = Path(os.environ.get("HOOK_HUB_REQUEST_FAILURES", LOG_PATH.with_name("request-failures.jsonl")))
HTTP_HOST = os.environ.get("HOOK_HUB_HTTP_HOST", "127.0.0.1")
HTTP_PORT = int(os.environ.get("HOOK_HUB_HTTP_PORT", "8685"))
PUBLISH_ENABLED = os.environ.get("HOOK_HUB_PUBLISH", "true") == "true"
OBSERVATIONS_ENABLED = (os.environ.get("HOOK_HUB_OBSERVATIONS_PUBLISH", str(PUBLISH_ENABLED).lower()) == "true"
                        and os.environ.get("BLOODBANK_ENABLED", "true") == "true")
OBSERVATION_INTERVAL = max(1.0, float(os.environ.get("HOOK_HUB_OBSERVATION_INTERVAL", "30")))
# One native hook mutates its receipt ~13 times in a second or two (claim, then
# every handler's select/start/finish). Consumers keep only the newest revision
# per invocation, so an unsettled invocation publishes after this much quiet,
# and never later than MAX_DELAY after its first unpublished change. A settled
# invocation publishes at once.
OBSERVATION_DEBOUNCE = max(0.0, float(os.environ.get("HOOK_HUB_OBSERVATION_DEBOUNCE", "2.0")))
OBSERVATION_MAX_DELAY = max(OBSERVATION_DEBOUNCE, float(os.environ.get("HOOK_HUB_OBSERVATION_MAX_DELAY", "10.0")))
MAX_HANDLER_OUTPUT = 1 << 20
# Every selected handler ends recorded (DW-55). The reconciler rewrites an
# outcome the journal refused and records as failed (`hub_orphaned`) any
# selection that no live task owns once it is ORPHAN_GRACE seconds old.
RECONCILE_INTERVAL = max(1.0, float(os.environ.get("HOOK_HUB_RECONCILE_INTERVAL", "30")))
ORPHAN_GRACE = max(0.0, float(os.environ.get("HOOK_HUB_ORPHAN_GRACE", "120")))
MAX_UNRECORDED_ATTEMPTS = 20
PUBLISHER_ID = "bloodbank-publisher"

SD_LISTEN_FDS_START = 3


# --------------------------------------------------------------------------
# Logging — best effort, size-rotated, never raises
# --------------------------------------------------------------------------

def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} [{os.getpid()}] {msg}\n"
    if os.environ.get("HOOK_HUB_STDERR"):
        sys.stderr.write(line)
        sys.stderr.flush()
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX_BYTES:
            LOG_PATH.replace(LOG_PATH.with_suffix(LOG_PATH.suffix + ".1"))
        with LOG_PATH.open("a") as fh:
            fh.write(line)
    except OSError:
        pass


def warn(msg: str) -> None:
    """An accountability line: the hub log AND the unit's journal.

    A handler that could not be recorded must be findable with journalctl, not
    only in a 1 MiB rotating file (DW-55's drop had no journal entry at all).
    """
    log(msg)
    if not os.environ.get("HOOK_HUB_STDERR"):
        try:
            sys.stderr.write(f"hook-hub: {msg}\n")
            sys.stderr.flush()
        except (OSError, ValueError):
            pass


def error_name(exc: BaseException) -> str:
    """Class plus SQLite's code name, e.g. OperationalError/SQLITE_BUSY; never a message."""
    code = getattr(exc, "sqlite_errorname", None)
    return f"{type(exc).__name__}/{code}" if code else type(exc).__name__


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

class Handler:
    """One registry row."""

    __slots__ = ("id", "mode", "on", "on_native", "command", "timeout_ms",
                 "match_tool", "match_transition", "require_env", "order",
                 "enabled", "clis", "after")

    def __init__(self, raw: dict[str, Any]) -> None:
        self.id: str = str(raw["id"])
        self.mode: str = str(raw.get("mode", "async"))
        self.on: set[str] = set(raw.get("on", []) or [])
        self.on_native: set[str] = set(raw.get("on_native", []) or [])
        self.clis: set[str] = set(raw.get("clis", []) or [])
        self.after: set[str] = set(raw.get("after", []) or [])
        self.command: list[str] = [
            os.path.expanduser(str(part)) for part in raw["command"]
        ]
        self.timeout_ms: int = int(raw.get("timeout_ms", 5000))
        pattern = raw.get("match_tool")
        self.match_tool = re.compile(str(pattern)) if pattern else None
        # Regex over the literal "<from>-><to>" of an agent-state transition.
        # ANCHOR IT. An unanchored "." matches every edge on the box -- roughly
        # 11 subprocess spawns a minute at current hook volume, forever.
        transition = raw.get("match_transition")
        self.match_transition = (
            re.compile(str(transition)) if transition else None
        )
        self.require_env: list[str] = [str(k) for k in raw.get("require_env", [])]
        self.order: int = int(raw.get("order", 100))
        self.enabled: bool = bool(raw.get("enabled", True))
        if self.mode not in ("sync", "async"):
            raise ValueError(f"handler {self.id}: mode must be sync|async")
        if not self.command or self.timeout_ms <= 0:
            raise ValueError(f"handler {self.id}: command and positive timeout required")
        if not self.on and not self.on_native:
            raise ValueError(f"handler {self.id}: needs `on` or `on_native`")


class Config:
    """hooks.master.json + handlers.toml, reloaded when either changes on disk."""

    def __init__(self) -> None:
        self.handlers: list[Handler] = []
        self.missing: dict[str, list[str]] = {}
        self.bindings: dict[tuple[str, str], dict[str, Any]] = {}
        self.error: str | None = None
        self.registry_paths: list[Path] = []
        self._stamps: tuple = ()

    @staticmethod
    def _stamp(path: Path) -> float:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return -1.0

    def maybe_reload(self) -> None:
        registry_paths = _overlay_registry()
        stamps = (self._stamp(MASTER),
                  *(self._stamp(p) for p in registry_paths))
        if stamps == self._stamps:
            return
        try:
            self._load()
            self._stamps = stamps
            self.error = None
            self.preflight()
        except Exception as exc:
            # Keep serving the last good config: dispatching against a
            # half-parsed registry is worse than dispatching against a stale one.
            self.error = type(exc).__name__
            log(f"config reload FAILED, keeping previous: {self.error}")
            self._stamps = stamps

    def _load(self) -> None:
        bindings: dict[tuple[str, str], dict[str, Any]] = {}
        master = json.loads(MASTER.read_text())
        for cli, agent in (master.get("agents") or {}).items():
            for binding in agent.get("bindings") or []:
                native = binding.get("native")
                if native:
                    binding = dict(binding)
                    binding["support_status"] = agent.get("support_status", "supported")
                    binding["event_type"] = (master.get("lifecycle", {}).get(binding.get("lifecycle"), {}).get("type"))
                    if binding.get("alert") == "attention":
                        binding["event_type"] = "bloodbank.agent.attention.raised"
                    bindings[(cli, str(native))] = binding

        handlers: list[Handler] = []
        raw = tomllib.loads(REGISTRY.read_text())
        registry_paths = _overlay_registry()
        if len(registry_paths) > 1:
            overlay_rows = tomllib.loads(registry_paths[1].read_text()).get("handler") or []
            by_id = {row.get("id"): row for row in raw.get("handler", []) or [] if isinstance(row, dict)}
            for row in overlay_rows:
                if not isinstance(row, dict):
                    continue
                overlay_id = row.get("id")
                if overlay_id in by_id:
                    # Same id: the overlay row replaces the base row field-by-
                    # field (missing fields inherit the base row's values).
                    merged = {**by_id[overlay_id], **row}
                    raw["handler"][raw["handler"].index(by_id[overlay_id])] = merged
                    by_id[overlay_id] = merged
                else:
                    raw.setdefault("handler", []).append(row)
        self.registry_paths = registry_paths
        for row in raw.get("handler", []) or []:
            try:
                handler = Handler(row)
            except Exception as exc:
                log(f"skipping invalid handler row {row.get('id')!r}: {exc}")
                continue
            if any(h.id == handler.id for h in handlers):
                log(f"skipping duplicate handler id {handler.id!r} (overlay may shadow the base row)")
                continue
            handlers.append(handler)
        handlers.sort(key=lambda h: (h.order, h.id))

        self.bindings, self.handlers = bindings, handlers
        log(f"config loaded: {len(handlers)} handlers, {len(bindings)} bindings")

    def preflight(self) -> None:
        """Refresh warnings on startup/reload and status; never run a handler."""
        missing = {h.id: commands for h in self.handlers
                   if (commands := missing_dependencies(h, handler_path()))}
        for handler_id, commands in missing.items():
            if self.missing.get(handler_id) != commands:
                for command in commands:
                    log(f"handler {handler_id}: dependency missing: {command}")
        self.missing = missing

    def selections(self, role: str | None, native: str, payload: Any,
                   env: dict[str, str], transition: str = "", cli: str = "") -> list[tuple[Handler, str | None]]:
        tool = ""
        if isinstance(payload, dict):
            tool = str(payload.get("tool_name") or payload.get("toolName") or "")
        out = []
        for h in self.handlers:
            if h.clis and cli not in h.clis:
                continue
            if not ((role and role in h.on) or native in h.on_native):
                continue
            reason = None
            if not h.enabled:
                reason = "disabled"
            elif h.match_tool is not None and not h.match_tool.search(tool):
                reason = "tool_not_matched"
            elif (h.match_transition is not None
                    and not h.match_transition.search(transition)):
                reason = "transition_not_matched"
            # A handler that needs pane context is not broken outside zellij --
            # it simply has nothing to act on. Skip quietly.
            elif any(not env.get(k) for k in h.require_env):
                reason = "missing_environment"
            out.append((h, reason))
        return out

    def select(self, role: str | None, native: str, payload: Any,
               env: dict[str, str], transition: str = "", cli: str = "") -> list[Handler]:
        return [h for h, reason in self.selections(role, native, payload, env, transition, cli) if reason is None]


# --------------------------------------------------------------------------
# Registry: committed base + optional host overlay
# --------------------------------------------------------------------------


def _overlay_registry() -> list[Path]:
    """The registry chain for this host: committed base + host overlay if any.

    Precedence (left to right, later wins): the committed handlers.toml, then
    ~/.config/33god/hook-hub-overlay.toml (HOOK_HUB_OVERLAY_DIR env may point
    elsewhere). An overlay row with the same `id` as a base row REPLACES the
    base row field-by-field — so setting `enabled = false` retires a handler
    and setting a new `command` retargets it, without forking the committed
    registry. Rows with an id not in the base are appended. The overlay file
    is read-only to the hub; create/edit it on the host itself (see README).
    """
    candidates = [
        OVERLAY_DIR / "hook-hub-overlay.toml",
        OVERLAY_DIR / f"hook-hub-overlay-{Path.home().name}.toml",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return [REGISTRY, candidate]
    return [REGISTRY]


# --------------------------------------------------------------------------
# Handler execution
# --------------------------------------------------------------------------

def handler_path(environment: dict[str, str] | None = None) -> str:
    """Use the same ordered search path for handler lookup and its children."""
    source = environment if environment is not None else os.environ
    home = Path.home()
    directories = [str(home / ".local/bin"), str(home / ".local/share/mise/shims"),
                   "/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"]
    # Preserve explicitly configured directories (for example a host-local tool
    # installation) without allowing the activating CLI to replace hub policy.
    directories.extend(part for part in source.get("PATH", "").split(os.pathsep) if part)
    return os.pathsep.join(dict.fromkeys(directories))


def _child_env(req: dict[str, Any], role: str | None, handler_id: str = "") -> dict[str, str]:
    env = dict(os.environ)
    # Invocation context belongs to the caller, never to the long-lived hub.
    env.pop("CANDYBAR_INVOCATION_ID", None)
    for key in ("CLAUDE_PID", "CODEX_PID", "HERMES_HOME"):
        env.pop(key, None)
    for key, value in (req.get("env") or {}).items():
        if isinstance(key, str) and isinstance(value, str) and key != "PATH":
            env[key] = value
    env.pop("BB_HOOK_OBSERVED_AT", None)
    env.pop("BB_HOOK_EVENT_ID", None)
    if handler_id == PUBLISHER_ID and req.get("invocation_id"):
        # One envelope id per invocation, the same for a publisher the stop interrupted and its replay:
        # Candystore stores an event id once, so a publication the broker already took is not doubled.
        env["BB_HOOK_EVENT_ID"] = publish_event_id(str(req["invocation_id"]))
    if handler_id == PUBLISHER_ID and req.get("observed_at"):
        # The envelope `time` is when the hook happened, not when its turn in
        # the per-session lock and publish slots came up (10 s+ under load).
        # Only the publisher gets it: a handler's later, unrelated publishes
        # must not inherit this hook's time.
        env["BB_HOOK_OBSERVED_AT"] = str(req["observed_at"])
    env["PATH"] = handler_path()
    env["BB_HOOK_CLI"] = str(req.get("cli", ""))
    env["BB_HOOK_NATIVE"] = str(req.get("native", ""))
    env["BB_HOOK_ROLE"] = role or ""
    env["BB_HOOK_INVOCATION_ID"] = str(req.get("invocation_id", ""))
    env["BB_HOOK_SESSION_ID"] = native_session_id(req)
    env["BB_HOOK_PARENT_PID"] = str(req.get("parent_pid", ""))
    # The agent process itself (bb-hook walks past the launcher shell): crank v2 binds by it.
    env["BB_HOOK_AGENT_PID"] = str(req.get("agent_pid", "") or "")
    env["BB_HOOK_AGENT_START"] = str(req.get("agent_start", "") or "")
    # Its name, because a handler may run after it is gone and then cannot tell an agent from a terminal.
    env["BB_HOOK_AGENT_COMM"] = str(req.get("agent_comm", "") or "")
    if "orca_direct_owner" in req:
        env["BB_HOOK_ORCA_DIRECT_OWNER"] = "1" if req["orca_direct_owner"] else "0"
    # Handlers that re-enter an agent CLI must not re-enter the hub.
    env["BB_HOOK_HUB"] = "off"
    return env


def _child_cwd(req: dict[str, Any]) -> str | None:
    cwd = req.get("cwd")
    if isinstance(cwd, str) and cwd and os.path.isdir(cwd):
        return cwd
    return None


@dataclass
class HandlerResult:
    status: str
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    reason: str | None = None
    duration_ms: float = 0.0
    event_id: str | None = None
    event_type: str | None = None
    publish_status: str | None = None
    stream: str | None = None
    seq: int | None = None
    child_exit_code: int | None = None
    child_state: str | None = None
    failure_category: str | None = None
    # When the handler itself ran, not when the journal took the row (BB-38).
    # Both None: it never spawned, or the hub did not measure it.
    started_at: str | None = None
    finished_at: str | None = None
    never_ran: bool = False

    def receipt(self) -> dict[str, Any]:
        """Everything a journal write of this outcome carries, first try or late."""
        return {name: getattr(self, name) for name in (
            "reason", "duration_ms", "exit_code", "event_id", "event_type", "publish_status", "stream", "seq",
            "child_exit_code", "child_state", "failure_category", "started_at", "finished_at", "never_ran")}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def decode_result(out: bytes, err: bytes, code: int, *, publisher: bool = False) -> HandlerResult:
    """Metadata is consumed here; only the native result reaches the CLI."""
    text = out.decode("utf-8", "replace")
    result = HandlerResult("succeeded" if code == 0 else "failed", text,
                           err.decode("utf-8", "replace") if code == 2 else "", code,
                           None if code == 0 else "nonzero_exit")
    try:
        value = json.loads(text)
    except (ValueError, UnicodeDecodeError):
        value = None
    if publisher:
        if not isinstance(value, dict) or value.get("status") not in {"succeeded", "failed", "skipped"}:
            return HandlerResult("failed", exit_code=code, reason="invalid_publisher_receipt", publish_status="unknown")
        publish_status = _field(value.get("publish_status"))
        stream, seq = value.get("stream"), value.get("seq")
        if publish_status == "stored" and (stream != "BLOODBANK_EVENTS" or type(seq) is not int or seq <= 0):
            return HandlerResult("failed", exit_code=code, reason="invalid_publisher_receipt", publish_status="unknown")
        if publish_status != "stored":
            stream, seq = None, None
        return HandlerResult(value["status"], exit_code=code,
                             reason=_reason(value.get("reason")),
                             event_id=_field(value.get("event_id")),
                             event_type=_field(value.get("event_type")),
                             publish_status=publish_status, stream=stream, seq=seq)
    if isinstance(value, dict) and isinstance(value.get("_hook_hub"), dict):
        meta = value["_hook_hub"]
        status = meta.get("status")
        if status in {"succeeded", "failed", "skipped"}:
            result.status = status
            result.reason = _reason(meta.get("reason"))
        result.stdout = value.get("stdout", "") if isinstance(value.get("stdout", ""), str) else ""
        # Only deliberate native blocking (2) is propagated. Other subprocess
        # failures remain fail-open, regardless of the wrapper's metadata.
        evidence = child_evidence(meta)
        result.child_exit_code = evidence["child_exit_code"]
        result.child_state = evidence["child_state"]
        result.failure_category = evidence["failure_category"]
        if meta.get("exit_code") == 2:
            result.exit_code = 2
    return result


def _field(value: Any) -> str | None:
    return value[:256] if isinstance(value, str) else None


def _reason(value: Any) -> str | None:
    # Diagnostic codes, never a handler's arbitrary error/payload text.
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", value) else None


async def _communicate(proc: Any, data: bytes) -> tuple[bytes, bytes]:
    async def read(stream: Any) -> bytes:
        result = bytearray()
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return bytes(result)
            result.extend(chunk)
            if len(result) > MAX_HANDLER_OUTPUT:
                raise ValueError("output_limit_exceeded")

    async def write() -> None:
        try:
            proc.stdin.write(data)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.stdin.close()

    _, out, err, _ = await asyncio.gather(write(), read(proc.stdout), read(proc.stderr), proc.wait())
    return out, err


async def run_handler(h: Handler, req: dict[str, Any], role: str | None,
                      stdin_bytes: bytes, budget_s: float) -> HandlerResult:
    """Run once and stamp the run's own boundaries on the result."""
    wall, started = time.time(), time.monotonic()
    result = await _run_handler(h, req, role, stdin_bytes, budget_s)
    if not result.never_ran:
        # One clock for the length: finished_at cannot disagree with duration_ms.
        elapsed = time.monotonic() - started
        result.duration_ms = round(elapsed * 1000, 2)
        result.started_at, result.finished_at = _iso(wall), _iso(wall + elapsed)
    return result


async def _run_handler(h: Handler, req: dict[str, Any], role: str | None,
                       stdin_bytes: bytes, budget_s: float) -> HandlerResult:
    """Run once with a bounded process group and a truthful execution result."""
    timeout = min(h.timeout_ms / 1000.0, budget_s) if budget_s > 0 else 0
    if timeout <= 0:
        log(f"handler {h.id}: no budget left, skipped")
        return HandlerResult("skipped", reason="sync_budget_exhausted", never_ran=True)
    try:
        proc = await asyncio.create_subprocess_exec(
            *h.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_env(req, role, h.id),
            cwd=_child_cwd(req),
            # New session => the handler is a process-group leader, so the
            # timeout path can reap its whole tree with killpg. It does NOT
            # make children die with the parent -- that is the opposite, and
            # assuming it is how 8 `play` processes ended up stuck on this box
            # for 1d11h, adopted by systemd --user after claude-notify exited.
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        log(f"handler {h.id}: spawn failed: {type(exc).__name__}")
        return HandlerResult("failed", reason="spawn_failed", never_ran=True)

    try:
        out, err = await asyncio.wait_for(
            _communicate(proc, stdin_bytes), timeout=timeout
        )
    except asyncio.TimeoutError:
        log(f"handler {h.id}: TIMEOUT after {timeout:.2f}s, killed")
        _kill(proc)
        await proc.wait()
        return HandlerResult("timed_out", reason="timeout")
    except Exception as exc:
        log(f"handler {h.id}: failed: {type(exc).__name__}")
        _kill(proc)
        await proc.wait()
        return HandlerResult("failed", reason="output_limit_exceeded" if isinstance(exc, ValueError) else "execution_error")
    except asyncio.CancelledError:
        _kill(proc)
        await proc.wait()
        raise

    # The handler is done, but anything it backgrounded without its own setsid
    # is still in its process group. Reap it now: on the success path nothing
    # else ever would (this is how SoX `play` leaked for days).
    await _reap_group(proc, h.id)

    if proc.returncode not in (0, None):
        log(f"handler {h.id}: exit={proc.returncode}")
    result = decode_result(out or b"", err or b"", proc.returncode or 0,
                           publisher=h.id == PUBLISHER_ID)
    if result.status in {"failed", "skipped"} and result.exit_code != 2:
        result.stdout = ""
    return result


async def _reap_group(proc: Any, handler_id: str, settle_s: float = 0.15,
                      grace_s: float = 0.2) -> int:
    """Kill detached leftovers of a handler that already exited. Returns 1 if any.

    run_handler starts every handler as a session/process-group leader, so
    pgid == proc.pid. The pgid cannot be recycled while a member is alive, and
    the leader was reaped only microseconds ago, so signalling it is safe. The
    common case (no leftovers) costs one failed killpg(pgid, 0).

    Deliberately-detached workers (setsid in hindsight-session-end,
    merge-forward) are in a different session and are untouched. A handler that
    runs `setsid worker &` and exits at once leaves that worker in OUR group for
    the few ms before setsid(2) runs, so when something is still in the group we
    wait `settle_s` and look again before signalling; only what is still here
    after that is a true leftover.
    """
    pgid = proc.pid

    def occupied() -> bool:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError, OSError):
            return False
        return True

    if not occupied():
        return 0
    await asyncio.sleep(settle_s)
    if not occupied():
        return 0
    log(f"handler {handler_id}: reaping leftover processes in group {pgid}")
    try:
        os.killpg(pgid, signal.SIGTERM)
        await asyncio.sleep(grace_s)
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    return 1


def _kill(proc: Any) -> None:
    """Reap the handler AND everything it spawned.

    `proc.kill()` alone signals only the direct child, so a handler that forks a
    player, a curl, or an ssh and then exits leaves that grandchild running
    forever -- exactly the leak observed on this host, where claude-notify's
    `play` children pile up blocked in futex_do_wait and get adopted by
    systemd --user.

    Because handlers start in a new session (see run_handler), the child is its
    own process-group leader and killpg reaps the whole tree. SIGTERM first so a
    handler can clean up, SIGKILL right after for anything ignoring it.

    Handlers that deliberately `setsid` their own worker (hindsight-session-end,
    merge-forward) put it in a FURTHER new session, so it correctly escapes this
    -- their detached work is meant to outlive the hook.
    """
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, OSError):
        pgid = None

    for sig in (signal.SIGTERM, signal.SIGKILL):
        if pgid is not None:
            try:
                os.killpg(pgid, sig)
                continue
            except (ProcessLookupError, PermissionError, OSError):
                pgid = None          # fall through to the single-process path
        try:
            proc.send_signal(sig) if sig is signal.SIGTERM else proc.kill()
        except (ProcessLookupError, OSError):
            return


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------

def compose_stdout(chunks: list[str]) -> str:
    """Keep multiple native JSON hook responses valid and preserve denials."""
    if not chunks:
        return ""
    objects: list[dict] = []
    plain: list[str] = []
    for chunk in chunks:
        try:
            value = json.loads(chunk)
        except ValueError:
            value = None
        if isinstance(value, dict):
            objects.append(value)
        elif chunk.strip():
            plain.append(chunk.rstrip("\n"))
    if not objects:
        return "\n\n".join(plain)

    def merge(dst: dict, src: dict) -> None:
        for key, value in src.items():
            if key not in dst:
                dst[key] = value
            elif isinstance(dst[key], dict) and isinstance(value, dict):
                merge(dst[key], value)
            elif key == "injectSteps" and isinstance(dst[key], list) and isinstance(value, list):
                dst[key].extend(value)
            elif key in {"additionalContext", "systemMessage", "reason", "permissionDecisionReason", "context"}:
                dst[key] = "\n\n".join(str(v) for v in (dst[key], value) if v)
            elif key == "permissionDecision":
                rank = {"allow": 0, "ask": 1, "deny": 2}
                if rank.get(str(value), -1) > rank.get(str(dst[key]), -1):
                    dst[key] = value
            elif key == "decision" and value == "block":
                dst[key] = value
            elif key == "continue" and value is False:
                dst[key] = False
    combined: dict[str, Any] = {}
    for obj in objects:
        merge(combined, obj)
    if plain:
        extra = combined.setdefault("hookSpecificOutput", {})
        if isinstance(extra, dict):
            merge(extra, {"additionalContext": "\n\n".join(plain)})
    return json.dumps(combined, separators=(",", ":"))


def handler_row(h: Handler) -> dict[str, Any]:
    """A registry row as the spool keeps it: enough to rebuild the handler if the registry lost it."""
    return {"id": h.id, "mode": h.mode, "on": sorted(h.on), "on_native": sorted(h.on_native),
            "clis": sorted(h.clis), "after": sorted(h.after), "command": list(h.command),
            "timeout_ms": h.timeout_ms}


class Server:
    def __init__(self) -> None:
        self.cfg = Config()
        self.slots = asyncio.Semaphore(ASYNC_SLOTS)
        self.publish_slots = asyncio.Semaphore(PUBLISH_SLOTS)
        self.attribution_pool = ThreadPoolExecutor(max_workers=ATTRIBUTION_SLOTS, thread_name_prefix="hook-attribution")
        self.attribution_tasks: set[asyncio.Task] = set()
        self.attribution_active: set[str] = set()
        self.attribution_admissions: dict[str, int] = {}
        self.attribution_reserved = 0
        self.fallback_task: asyncio.Task | None = None
        self.fallback_wake = asyncio.Event()
        self.background: set[asyncio.Task] = set()
        self.connections: set[asyncio.Task] = set()
        self.draining = False
        self.pending: dict[str, asyncio.Future] = {}
        self.duplicate_counts: dict[str, int] = {}
        self.duplicate_done: dict[str, asyncio.Future] = {}
        self.duplicate_flusher: asyncio.Task | None = None
        self.duplicate_retry_after = 0.0
        self.replies: OrderedDict[str, dict] = OrderedDict()
        self.unjournaled_replies: set[str] = set()
        self.session_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.session_tasks: dict[tuple[str, str], dict[asyncio.Task, str]] = {}
        self.store = ReceiptStore(RECEIPT_PATH, debounce=OBSERVATION_DEBOUNCE,
                                  max_delay=OBSERVATION_MAX_DELAY)
        # Publisher work the previous hub spooled stays pending through recover(); replay_spooled() re-enqueues it.
        self.spool = PublishSpool(Path(PUBLISH_SPOOL).expanduser() if PUBLISH_SPOOL
                                  else RECEIPT_PATH.with_name("publish-spool"))
        self.spooled, self.spool_files, bad_spools = self.spool.load()
        for name in bad_spools:
            warn(f"publish spool file {name} is unreadable; quarantined as {name}.corrupt")
        self.store.recover(keep=[(e["invocation_id"], str(e["handler"].get("id", PUBLISHER_ID)))
                                 for e in self.spooled])
        # Publisher work this process owns, in arrival order: what a stop writes to the spool.
        self.publish_work: dict[tuple[str, str], dict[str, Any]] = {}
        self.spooled_keys: set[tuple[str, str]] = set()
        self.replay_files: list[Path] = []
        self.replay_open: set[tuple[str, str]] = set()
        self.publish_spool_stats = {"spooled_at_stop": 0, "replayed_at_start": 0}
        self.observations = OutboxWorker(self.store, log=log)
        self.started_at = now_iso()
        self.journal_error: str | None = None
        self.inventory: dict | None = None
        self.inventory_at = 0.0
        self.inventory_lock = asyncio.Lock()
        self.socket_path: Path | None = None
        self.socket_activated = False
        self.failures = RequestFailures(FAILURE_PATH)
        # (invocation_id, handler_id) of every selected handler this process
        # still owns: None while queued or running, (mode, result, attempts)
        # once it ended and the journal refused the outcome.
        self.inflight: dict[tuple[str, str], tuple[str, HandlerResult, int] | None] = {}
        self.unrecorded_selections: dict[str, tuple[list[tuple[str, str, str | None]], int]] = {}
        self.accountability = {"journal_failures": 0, "unjournaled_invocations": 0,
                               "outcomes_rewritten": 0, "outcomes_abandoned": 0, "orphaned": 0,
                               "duplicate_accounting_dropped": 0}

    async def journal(self, method: str, *args, _native: bool = False, **kwargs):
        try:
            if _native:
                result = await asyncio.to_thread(self.store.native_call, method, *args, **kwargs)
            else:
                result = await asyncio.to_thread(getattr(self.store, method), *args, **kwargs)
            self.journal_error = None
            if method in {"claim", "record_duplicate", "select", "select_all", "update", "finish", "interrupt", "interrupt_pending",
                          "observe_snapshot", "orphan", "spool"}:
                self.observations.wake.set()
            return result
        except Exception as exc:
            self.journal_error = type(exc).__name__
            log(f"receipt journal {method} failed: {error_name(exc)}")
            raise

    async def record(self, method: str, iid: str, *args, what: str = "", **kwargs) -> bool:
        """A journal write that can fail without costing a handler its run.

        The journal is bookkeeping; the handler is the work. A refused write
        is counted and leaves an explicit line naming the invocation, so a
        handler is never silently lost between two receipts (DW-55).
        """
        try:
            await self.journal(method, iid, *args, _native=True, **kwargs)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.accountability["journal_failures"] += 1
            warn(f"receipt {method} lost: invocation={iid} {what} error={error_name(exc)}".rstrip())
            return False

    def task(self, coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return task

    async def execute(self, h: Handler, req: dict, role: str | None,
                      stdin_bytes: bytes, budget_s: float) -> HandlerResult:
        """Run one selected handler; its outcome is recorded or explicitly logged.

        Never raises except to propagate cancellation: a journal error used to
        escape from here, so an async handler was dropped before it started
        and a sync one took the whole dispatch down.
        """
        iid = req["invocation_id"]
        journaled = req.get("journaled", True)
        key = (iid, h.id)
        self.inflight.setdefault(key, None)
        if journaled:
            await self.record("update", iid, h.id, "started", mode=h.mode,
                              what=f"handler={h.id} status=started (running anyway)")
        try:
            result = await run_handler(h, req, role, stdin_bytes, budget_s)
        except asyncio.CancelledError:
            # Spooled publisher work is owed to the next hub, not interrupted.
            if journaled and key not in self.spooled_keys:
                await self.record("interrupt", iid, h.id, what=f"handler={h.id} status=interrupted")
            self.inflight.pop(key, None)
            raise
        except Exception as exc:
            log(f"handler {h.id}: hub error: {error_name(exc)}")
            result = HandlerResult("failed", reason="hub_error")
        if not journaled:
            # No receipt row to attach it to: the log line is the record.
            warn(f"handler {h.id} invocation={iid} unjournaled outcome={result.status}"
                 f" reason={result.reason or ''} event_id={result.event_id or ''}")
            self.inflight.pop(key, None)
            return result
        if await self.record_outcome(iid, h.id, h.mode, result):
            self.inflight.pop(key, None)
        else:
            self.inflight[key] = (h.mode, result, 1)
        return result

    async def record_outcome(self, iid: str, handler_id: str, mode: str, result: HandlerResult) -> bool:
        return await self.record("update", iid, handler_id, result.status, **result.receipt(), mode=mode,
                                 what=f"handler={handler_id} status={result.status} (reconciler retries)")

    def spawn_async(self, h: Handler, req: dict, role: str | None,
                    stdin_bytes: bytes, replays: int = 0) -> asyncio.Task:
        key = (str(req.get("cli")), native_session_id(req) or str(req.get("cwd", "")))
        related = self.session_tasks.setdefault(key, {})
        dependencies = [task for task, handler_id in related.items() if handler_id in h.after or (h.id == "orca-status" and handler_id == "orca-status")]
        iid = req["invocation_id"]
        self.inflight.setdefault((iid, h.id), None)
        work_key = (iid, h.id)
        owned = None
        if h.id == PUBLISHER_ID:
            owned = self.publish_work[work_key] = {"req": req, "role": role, "handler": h,
                                                   "state": "queued", "replays": replays, "task": None}

        async def work() -> None:
            slots = self.publish_slots if h.id == PUBLISHER_ID else self.slots
            async with slots:
                if owned is not None:
                    owned["state"] = "started"
                await self.execute(h, req, role, stdin_bytes, h.timeout_ms / 1000.0)

        async def guarded() -> None:
            try:
                if dependencies:
                    await asyncio.gather(*dependencies, return_exceptions=True)
                if h.id == PUBLISHER_ID:
                    # Causation chains and counters belong to one native
                    # session. Preserve event arrival order within it while
                    # independent sessions publish concurrently.
                    lock = self.session_locks.setdefault(key, asyncio.Lock())
                    async with lock:
                        await work()
                    # All waiters share this lock; remove only after the last.
                    if not lock.locked() and not getattr(lock, "_waiters", None):
                        self.session_locks.pop(key, None)
                else:
                    await work()
            except asyncio.CancelledError:
                if req.get("journaled", True) and (iid, h.id) not in self.spooled_keys:
                    await self.record("interrupt", iid, h.id, what=f"handler={h.id} status=interrupted")
                self.inflight.pop((iid, h.id), None)
                raise
            except Exception as exc:
                # execute() contains its own failures; reaching here is a hub
                # bug between selection and execution. Record it, never drop it.
                warn(f"async handler {h.id} invocation={iid} failed before running: {error_name(exc)}")
                if (iid, h.id) in self.inflight and self.inflight[(iid, h.id)] is None:
                    failure = HandlerResult("failed", reason="hub_error",
                                            publish_status="unknown" if h.id == PUBLISHER_ID else None)
                    if not req.get("journaled", True) or await self.record_outcome(iid, h.id, h.mode, failure):
                        self.inflight.pop((iid, h.id), None)
                    else:
                        self.inflight[(iid, h.id)] = (h.mode, failure, 1)
        task = self.task(guarded())
        related[task] = h.id
        if owned is not None:
            owned["task"] = task

        def release(done: asyncio.Task) -> None:
            related.pop(done, None)
            if not related:
                self.session_tasks.pop(key, None)
            if owned is not None and self.publish_work.get(work_key) is owned:
                self.publish_work.pop(work_key, None)
            if work_key in self.replay_open and not done.cancelled():
                self.replay_open.discard(work_key)
                if not self.replay_open:
                    # The last replayed publisher ended: the spool files it came from are spent.
                    # (A cancelled one keeps them: only a newer spool or a finished run supersedes them.)
                    self.spool.discard(self.replay_files)
                    self.replay_files = []
        task.add_done_callback(release)
        return task

    async def drain(self) -> None:
        """Finish accepted work before a bounded, explicitly recorded stop."""
        self.draining = True
        log(f"draining {len(self.connections)} connections and {len(self.background)} handlers for at most {SHUTDOWN_GRACE:.1f}s")
        deadline = time.monotonic() + SHUTDOWN_GRACE
        # Closing the listener prevents new accepts; run already queued
        # connection callbacks before taking the first task snapshot.
        await asyncio.sleep(0)
        while time.monotonic() < deadline:
            active = {task for task in self.connections | self.background if not task.done()}
            if not active:
                break
            await asyncio.wait(active, timeout=max(0.0, deadline - time.monotonic()),
                               return_when=asyncio.FIRST_COMPLETED)
        # A duplicate flusher may have failed while the journal was busy.
        # Give its coalesced counts one final bounded-drain attempt.
        self.start_duplicate_flusher(force=True)
        remaining = {task for task in self.connections | self.background if not task.done()}
        if self.duplicate_flusher in remaining and time.monotonic() < deadline:
            await asyncio.wait({self.duplicate_flusher}, timeout=max(0.0, deadline - time.monotonic()))
            remaining = {task for task in self.connections | self.background if not task.done()}
        if self.duplicate_counts:
            warn(f"shutdown leaving {sum(self.duplicate_counts.values())} duplicate counts unrecorded")
        # Publisher work still queued or running is written down before anything is cancelled, so the
        # next hub publishes it instead of the stop losing it (DW-55).
        spooled_tasks = {w["task"] for key, w in self.publish_work.items()
                         if w["task"] is not None and not w["task"].done()}
        spooled = self.spool_publishers()
        if not spooled:
            spooled_tasks = set()
        for task in remaining:
            task.cancel()
        if remaining:
            await asyncio.gather(*remaining, return_exceptions=True)
        if spooled:
            try:
                await self.journal("spool", sorted(spooled))
            except Exception as exc:
                # The spool file is the authority: the next start keeps these rows pending anyway.
                warn(f"receipt spool lost: {len(spooled)} publishers stay as they are ({error_name(exc)})")
        await self.journal("interrupt_pending", keep=sorted(spooled))
        self.attribution_pool.shutdown(wait=False, cancel_futures=True)
        log(f"shutdown drain finished; spooled {len(spooled)} publishers for replay; "
            f"interrupted {len(remaining - spooled_tasks)} remaining tasks")

    def spool_publishers(self) -> set[tuple[str, str]]:
        """Write every unfinished publisher to the publish spool; return their keys (empty on failure).

        Synchronous on purpose: no task can finish or start between the snapshot and the cancel that follows.
        """
        work = [(key, w) for key, w in self.publish_work.items()
                if w["task"] is not None and not w["task"].done()]
        if not work:
            return set()
        entries = [spool_entry(w["req"], w["role"], handler_row(w["handler"]),
                               state=w["state"], replays=w["replays"]) for _, w in work]
        try:
            path = self.spool.write(entries)
        except Exception as exc:
            warn(f"publish spool write failed ({error_name(exc)}): {len(entries)} publishers are interrupted, not replayed")
            return set()
        keys = {key for key, _ in work}
        self.spooled_keys |= keys
        self.publish_spool_stats["spooled_at_stop"] += len(keys)
        running = sum(1 for e in entries if e["state"] == "started")
        log(f"spooled {len(entries)} unfinished publishers ({running} running, {len(entries) - running} queued) "
            f"to {path.name} for the next hub")
        # Spooled before: this hub's own replayed files are superseded by the new one.
        self.spool.discard(self.replay_files)
        self.replay_files = []
        self.replay_open.clear()
        return keys

    def replay_spooled(self) -> int:
        """Re-enqueue, once and in order, the publisher work the previous hub spooled; return the count."""
        entries, files = self.spooled, self.spool_files
        self.spooled, self.spool_files = [], []
        if not entries:
            self.spool.discard(files)
            return 0
        self.cfg.maybe_reload()
        started = 0
        for entry in entries:
            req = entry["request"]
            iid = entry["invocation_id"]
            req = {**req, "invocation_id": iid}
            cli, native = str(req.get("cli", "")), str(req.get("native", ""))
            try:
                handler = self.publisher(cli, native, self.cfg.bindings.get((cli, native))) or Handler(entry["handler"])
                payload = req.get("payload")
                stdin_bytes = json.dumps(payload if payload is not None else {}).encode()
            except Exception as exc:
                warn(f"spooled publisher invocation={iid} cannot be rebuilt ({error_name(exc)}); recorded failed spool_lost")
                self.store.orphan(iid, str(entry["handler"].get("id", PUBLISHER_ID)), "spool_lost")
                continue
            self.replay_open.add((iid, handler.id))
            self.spawn_async(handler, req, entry.get("role"), stdin_bytes,
                             replays=int(entry.get("replays", 0)) + 1)
            started += 1
        self.publish_spool_stats["replayed_at_start"] += started
        log(f"replaying {started} spooled publishers from {len(files)} spool file{'s' if len(files) != 1 else ''}")
        if self.replay_open:
            self.replay_files = list(files)
        else:
            self.spool.discard(files)
        return started

    async def reconcile_receipts(self) -> None:
        """Close the books on every selected handler (DW-55 backstop).

        1. An outcome the journal refused is written now, from memory.
        2. A selection older than ORPHAN_GRACE that no live task owns is
           recorded `failed`/`hub_orphaned`, and an invocation stuck `received`
           with nothing left running is settled. Whatever loses a handler in
           future (a dropped task, a dispatch bug), it cannot vanish silently.
        """
        # Retry coalesced duplicate counts after transient journal failures.
        self.start_duplicate_flusher()
        # Revisit durable pending pins only after their owning worker has ended.
        # Context is intentionally not retained; unresolved rows become unknown.
        try:
            pending_pins = await self.journal("pending_attribution")
            for iid, state in pending_pins:
                if state == 1 and iid not in self.attribution_active and iid not in self.attribution_admissions:
                    try:
                        await self.journal("pin_attribution", iid, "hook-hub", "service", None)
                        self.observations.wake.set()
                    except Exception as exc:
                        warn(f"attribution pin retry deferred: {error_name(exc)}")
            if any(state == 2 for _, state in pending_pins):
                self.fallback_wake.set()
                if self.fallback_task is None or self.fallback_task.done():
                    self.fallback_task = self.task(self.drain_fallback_attribution())
        except Exception as exc:
            warn(f"attribution reconciliation deferred: {error_name(exc)}")

        for iid, (rows, attempts) in list(self.unrecorded_selections.items()):
            try:
                await self.journal("select_all", iid, rows)
            except asyncio.CancelledError:
                raise
            except Exception:
                if attempts >= MAX_UNRECORDED_ATTEMPTS and iid not in self.pending and not any(key[0] == iid for key in self.inflight):
                    self.unrecorded_selections.pop(iid, None)
                    warn(f"selection invocation={iid} abandoned after {attempts} attempts; orphan recovery will fail it")
                else:
                    self.unrecorded_selections[iid] = (rows, min(attempts + 1, MAX_UNRECORDED_ATTEMPTS))
            else:
                self.unrecorded_selections.pop(iid, None)

        for key, entry in list(self.inflight.items()):
            if entry is None:
                continue
            mode, result, attempts = entry
            iid, handler_id = key
            try:
                await self.journal("update", iid, handler_id, result.status, **result.receipt(), mode=mode)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempts >= MAX_UNRECORDED_ATTEMPTS:
                    self.inflight.pop(key, None)
                    self.accountability["outcomes_abandoned"] += 1
                    warn(f"handler {handler_id} invocation={iid} outcome={result.status} never recorded "
                         f"after {attempts} attempts: {error_name(exc)}")
                else:
                    self.inflight[key] = (mode, result, attempts + 1)
                continue
            self.inflight.pop(key, None)
            self.accountability["outcomes_rewritten"] += 1
            log(f"handler {handler_id} invocation={iid}: outcome {result.status} recorded late")

        before = datetime.fromtimestamp(time.time() - ORPHAN_GRACE, timezone.utc).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")
        try:
            stale = await self.journal("stale_work", before)
        except Exception:
            return
        owned = {iid for iid, _ in self.inflight}
        for iid, handler_id in stale["executions"]:
            if (iid, handler_id) in self.inflight:
                continue
            try:
                if await self.journal("orphan", iid, handler_id):
                    self.accountability["orphaned"] += 1
                    warn(f"handler {handler_id} invocation={iid}: selected and never finished, "
                         f"no live task owns it; recorded failed hub_orphaned")
            except Exception:
                continue
        for (iid,) in stale["received"]:
            if iid in self.pending or iid in owned or iid in self.unrecorded_selections:
                continue
            try:
                if await self.journal("orphan", iid, None):
                    log(f"invocation {iid}: dispatch never finished; receipt settled")
            except Exception:
                continue

    def publisher(self, cli: str, native: str, binding: dict | None) -> Handler | None:
        if not PUBLISH_ENABLED or native == "transition" or binding is None:
            return None
        if binding.get("support_status", "supported") != "supported":
            return None
        if not binding.get("event_type"):
            return None
        return Handler({
            "id": "bloodbank-publisher", "mode": "async", "on_native": [native],
            "command": [sys.executable, str(AGENT_HOOKS_DIR / "publish.py"),
                        "--report", "--client", cli, "--hook", native],
            "timeout_ms": 10000,
        })

    def _resolve_attribution(self, req: dict[str, Any]) -> tuple[str, str, str | None]:
        """Run every filesystem, subprocess and registry operation in the isolated pool."""
        try:
            from core.attribution import native_context, resolve_attribution
            payload = req.get("payload")
            cwd, agent = native_context(payload, cli=None)
            # req.cwd may be the client process's fallback infrastructure cwd;
            # only native payload workspace fields are identity evidence.
            env = req.get("env") if isinstance(req.get("env"), dict) else {}
            if not agent and req.get("cli") == "hermes":
                home = env.get("HERMES_HOME", "")
                if isinstance(home, str) and Path(home).parent.name == "profiles":
                    agent = Path(home).name
            value, kind = resolve_attribution(cwd=cwd, agent=agent, service="hook-hub")
        except Exception as exc:
            warn(f"receipt attribution unavailable: {error_name(exc)}")
            value, kind = "hook-hub", "service"
        referenced = None
        try:
            from core.attribution import fresh_registry, verified_workspace_project
            binding = self.cfg.bindings.get((req.get("cli"), req.get("native")))
            if binding and binding.get("support_status", "supported") == "supported":
                registry = fresh_registry()
                if registry is not None:
                    referenced = verified_workspace_project(req.get("payload"), cli=req.get("cli"), registry=registry)
        except Exception as exc:
            warn(f"referenced workspace unavailable: {error_name(exc)}")
        return value, kind, referenced

    async def resolve_receipt_attribution(self, iid: str, req: dict[str, Any]) -> None:
        """Resolve once in a dedicated executor, then pin before materialization."""
        value, kind, referenced = await asyncio.get_running_loop().run_in_executor(
            self.attribution_pool, self._resolve_attribution, req)
        # A temporary journal lock must not strand all revisions until restart.
        # Retry only in this background task, retaining the resolved pair and
        # never adding latency to the native hook response.
        for attempt in range(4):
            try:
                await self.journal("pin_attribution", iid, value, kind, referenced)
                self.observations.wake.set()
                return
            except Exception as exc:
                if attempt == 3:
                    warn(f"receipt attribution journal failed after 4 attempts: invocation={iid} "
                         f"error={error_name(exc)}; startup recovery will pin service fallback")
                    return
                await asyncio.sleep(0.1 * (2 ** attempt))

    async def drain_fallback_attribution(self) -> None:
        """Drain durable overload markers; no per-request payload queue."""
        while True:
            self.fallback_wake.clear()
            for attempt in range(4):
                try:
                    count = await self.journal("fallback_attribution_batch")
                    if count:
                        self.observations.wake.set()
                    break
                except Exception as exc:
                    if attempt == 3:
                        warn(f"fallback attribution failed after 4 attempts: {error_name(exc)}; startup recovery will retry")
                        return
                    await asyncio.sleep(0.1 * (2 ** attempt))
            if count or self.fallback_wake.is_set():
                continue
            return

    def start_duplicate_flusher(self, *, force: bool = False) -> None:
        if ((force or time.monotonic() >= self.duplicate_retry_after)
                and any(iid not in self.pending and iid not in self.attribution_admissions
                for iid in self.duplicate_counts)
                and (self.duplicate_flusher is None or self.duplicate_flusher.done())):
            self.duplicate_flusher = self.task(self.flush_duplicate_counts())

    async def flush_duplicate_counts(self) -> None:
        """One worker batches counts per admission; never retain native payloads."""
        while True:
            ready = next((iid for iid in self.duplicate_counts
                          if iid not in self.pending and iid not in self.attribution_admissions), None)
            if ready is None:
                return
            iid = ready
            count = self.duplicate_counts[iid]
            try:
                await self.journal("record_duplicate", iid, count, _native=True)
            except Exception as exc:
                self.duplicate_retry_after = time.monotonic() + RECONCILE_INTERVAL
                warn(f"duplicate accounting deferred: invocation={iid} error={error_name(exc)}")
                return
            remaining = self.duplicate_counts[iid] - count
            if remaining:
                self.duplicate_counts[iid] = remaining
            else:
                del self.duplicate_counts[iid]
                done = self.duplicate_done.pop(iid)
                if not done.done():
                    done.set_result(None)

    async def dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        if req.get("op") == "status" or not req.get("cli") or not req.get("native"):
            return await self._dispatch(req)
        iid, identity_kind = invocation_identity(req)
        base = {"v": 1, "invocation_id": iid, "stdout": "", "exit_code": 0, "handled": []}
        future = self.pending.get(iid)
        if future is not None:
            requested = req.get("budget_s", SYNC_BUDGET)
            budget = min(MAX_SYNC_BUDGET, max(float(requested), 0.1)) if isinstance(requested, (int, float)) else SYNC_BUDGET
            deadline = time.monotonic() + budget

            accounting = None
            if iid in self.duplicate_counts or len(self.duplicate_counts) < DUPLICATE_AGGREGATE_LIMIT:
                if iid not in self.duplicate_counts:
                    self.duplicate_counts[iid] = 0
                    self.duplicate_done[iid] = asyncio.get_running_loop().create_future()
                self.duplicate_counts[iid] += 1
                accounting = self.duplicate_done[iid]
            else:
                dropped = self.accountability["duplicate_accounting_dropped"] = self.accountability["duplicate_accounting_dropped"] + 1
                if dropped & (dropped - 1) == 0:
                    warn(f"duplicate accounting capacity exceeded: dropped={dropped}")
            try:
                reply = await asyncio.wait_for(asyncio.shield(future), budget)
                remaining = deadline - time.monotonic()
                if remaining > 0 and accounting is not None:
                    try:
                        await asyncio.wait_for(asyncio.shield(accounting), remaining)
                    except asyncio.TimeoutError:
                        pass
            except asyncio.TimeoutError:
                reply = base
            return {**reply, "deduplicated": True}
        # Publish admission synchronously before the first journal await, so
        # duplicates have a bounded wait even while the claim is in progress.
        future = asyncio.get_running_loop().create_future()
        self.pending[iid] = future
        req = {**req, "_dispatch_identity": (iid, identity_kind)}
        try:
            reply = await self._dispatch(req)
            if not future.done():
                future.set_result(reply)
            return reply
        finally:
            if self.pending.get(iid) is future:
                self.pending.pop(iid, None)
            if not future.done():
                future.set_result(base)
            self.start_duplicate_flusher()

    async def _dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        if req.get("op") == "status":
            return await self.status()
        self.cfg.maybe_reload()
        cli = str(req.get("cli", ""))[:64]
        native = str(req.get("native", ""))[:128]
        if not cli or not native:
            return {"v": 1, "stdout": "", "exit_code": 0, "handled": []}
        payload = req.get("payload")
        raw_env = req.get("env")
        env = {k: v for k, v in (raw_env if isinstance(raw_env, dict) else {}).items()
               if isinstance(k, str) and isinstance(v, str)}
        binding = self.cfg.bindings.get((cli, native))
        role = binding.get("role") if binding else None
        iid, identity_kind = req.get("_dispatch_identity") or invocation_identity(req)
        base = {"v": 1, "invocation_id": iid, "stdout": "", "exit_code": 0, "handled": []}
        if iid in self.unjournaled_replies:
            return {**self.replies.get(iid, base), "deduplicated": True}
        received_at = now_iso()
        journaled = True
        fresh = False
        resolve_workspace = self.attribution_reserved + len(self.attribution_tasks) < ATTRIBUTION_SLOTS
        def release_admission():
            remaining = self.attribution_admissions[iid] - 1
            if remaining:
                self.attribution_admissions[iid] = remaining
            else:
                del self.attribution_admissions[iid]
        if resolve_workspace:
            self.attribution_reserved += 1
            self.attribution_admissions[iid] = self.attribution_admissions.get(iid, 0) + 1
        claim_task = None
        admission_deferred = False
        try:
            claim_task = asyncio.create_task(self.journal("claim", {
                "invocation_id": iid, "cli": cli, "native": native, "role": role,
                "event_type": binding.get("event_type") if binding else None,
                "session_id": native_session_id(req) or None,
                "identity_kind": identity_kind, "received_at": received_at,
                "project": None, "project_kind": None, "attribution_pending": 1 if resolve_workspace else 2,
            }, selection_open=True, _native=True))
            fresh = await asyncio.shield(claim_task)
        except asyncio.CancelledError:
            # A thread-backed claim may commit after its waiter is cancelled.
            # Fence it until completion; the reconciler then owns recovery.
            if resolve_workspace and claim_task is not None:
                admission_deferred = True
                def release_cancelled_claim(task):
                    release_admission()
                    if not task.cancelled():
                        task.exception()
                    self.start_duplicate_flusher()
                claim_task.add_done_callback(release_cancelled_claim)
            raise
        except Exception as exc:
            # The claim only suppresses redelivery (0 of 67,201 invocations on
            # 2026-12-05 were redelivered). Losing every handler of the hook,
            # sync guards and the publisher included, to a journal error costs
            # far more than a rare duplicate: run unjournaled, deduplicating
            # against this process's own memory, and say so.
            self.accountability["journal_failures"] += 1
            self.accountability["unjournaled_invocations"] += 1
            warn(f"receipt claim lost: invocation={iid} cli={cli} native={native} "
                 f"error={error_name(exc)}; dispatching unjournaled")
            try:
                existing = await asyncio.to_thread(self.store.detail, iid)
            except Exception:
                existing = None
            fresh = existing is None and iid not in self.replies
            journaled = False
        finally:
            if resolve_workspace:
                self.attribution_reserved -= 1
                if fresh and journaled:
                    self.attribution_active.add(iid)
                if not admission_deferred:
                    release_admission()
        if not fresh:
            # No local owner exists: durable redelivery cannot reconstruct output.
            return {**self.replies.get(iid, base), "deduplicated": True}

        if journaled:
            # The claim durably marks overload before handlers; one background
            # drainer handles all fallback pins without retaining request bodies.
            if resolve_workspace:
                try:
                    task = self.task(self.resolve_receipt_attribution(iid, req))
                except BaseException:
                    self.attribution_active.discard(iid)
                    raise
                self.attribution_tasks.add(task)
                task.add_done_callback(self.attribution_tasks.discard)
                task.add_done_callback(lambda _: self.attribution_active.discard(iid))
            else:
                self.fallback_wake.set()
                if self.fallback_task is None or self.fallback_task.done():
                    self.fallback_task = self.task(self.drain_fallback_attribution())
        req = {**req, "cli": cli, "native": native, "env": env, "invocation_id": iid,
               "observed_at": received_at, "journaled": journaled}
        selected: list[Handler] = []
        launched: set[str] = set()
        try:
            transition = ""
            if native == "transition" and isinstance(payload, dict) and payload.get("to"):
                transition = f"{payload.get('from', '')}->{payload['to']}"
            selections = self.cfg.selections(role, native, payload, env, transition, cli)
            # Resolve ownership before acknowledging the native invocation. A
            # queued async adapter must not reread config after a cutover.
            if any(h.id == "orca-status" and reason is None for h, reason in selections):
                from orca_retirement import direct_owner_present
                req["orca_direct_owner"] = await asyncio.to_thread(direct_owner_present, Path.home(), cli, native)
            publisher = self.publisher(cli, native, binding)
            if publisher is not None:
                selections.insert(0, (publisher, None))
            selected = [h for h, reason in selections if reason is None]
            # Owned before it is journaled: the reconciler never mistakes a
            # handler that is about to run for a lost one.
            for h in selected:
                self.inflight.setdefault((iid, h.id), None)
            if journaled:
                rows = [(h.id, h.mode, reason) for h, reason in selections]
                if not await self.record("select_all", iid, rows,
                                         what=f"selections={len(rows)} (handlers run anyway)"):
                    self.unrecorded_selections[iid] = (rows, 1)
            stdin_bytes = json.dumps(payload if payload is not None else {}).encode()
            for h in selected:
                if h.mode == "async":
                    launched.add(h.id)
                    self.spawn_async(h, req, role, stdin_bytes)
            chunks: list[str] = []
            stderr: list[str] = []
            exit_code = 0
            requested_budget = req.get("budget_s", SYNC_BUDGET)
            budget = min(float(requested_budget), MAX_SYNC_BUDGET) if isinstance(requested_budget, (int, float)) else SYNC_BUDGET
            deadline = time.monotonic() + max(budget, 0)
            for h in selected:
                if h.mode != "sync":
                    continue
                launched.add(h.id)
                result = await self.execute(h, req, role, stdin_bytes, deadline - time.monotonic())
                if result.stdout.strip():
                    chunks.append(result.stdout)
                if result.exit_code == 2:
                    exit_code = 2
                    if result.stderr:
                        stderr.append(result.stderr)
            if journaled:
                await self.record("finish", iid, what="status=finish")
            reply = {**base, "stdout": compose_stdout(chunks), "exit_code": exit_code,
                     "handled": [h.id for h in selected], "deduplicated": False}
            if stderr:
                reply["stderr"] = "\n".join(stderr)
            self.replies[iid] = reply
            if not journaled:
                self.unjournaled_replies.add(iid)
            if len(self.replies) > 512:
                removed, _ = self.replies.popitem(last=False)
                self.unjournaled_replies.discard(removed)
            return reply
        finally:
            # A dispatch that died before launching a handler gives up its
            # claim on it, so the reconciler records the loss instead of the
            # handler sitting `selected` behind a stale owner.
            for h in selected:
                if h.id not in launched and self.inflight.get((iid, h.id), 0) is None:
                    self.inflight.pop((iid, h.id), None)

    async def status(self) -> dict[str, Any]:
        self.cfg.maybe_reload()
        if hasattr(self.cfg, "preflight"):
            self.cfg.preflight()
        summary = await self.journal("summary")
        observation_delivery = {**await self.journal("observation_status"), "enabled": OBSERVATIONS_ENABLED}
        inventory = await self.installed_inventory()
        socket_present = self.socket_path.is_socket() if self.socket_path else None
        transport_error = "socket_path_missing" if socket_present is False else None
        deployed = {(cli["cli"], native["native"]): native
                    for cli in inventory.get("clis", [])
                    for native in cli.get("natives", [])}
        activity = {(row["cli"], row["native"]): row for row in summary["native_activity"]}
        bindings = []
        for (cli, native), binding in sorted(self.cfg.bindings.items()):
            observed = activity.get((cli, native))
            # Native installation health is a separate deployment check. A
            # configured route with no observations is unobserved, never broken.
            state = "unobserved"
            if observed:
                age = time.time() - datetime.fromisoformat(observed["last_received_at"].replace("Z", "+00:00")).timestamp()
                state = "idle" if age > 3600 else "active"
            installation = deployed.get((cli, native))
            observed_state = state
            supported = binding.get("support_status", "supported") == "supported"
            if installation and installation.get("status") == "missing":
                state = "missing"
            elif installation and installation.get("status") in {"duplicate", "drift"}:
                state = "failed"
            handler_ids = [h.id for h in self.cfg.handlers
                           if h.enabled and (not h.clis or cli in h.clis)
                           and (binding.get("role") in h.on or native in h.on_native)]
            if self.publisher(cli, native, binding):
                handler_ids.insert(0, "bloodbank-publisher")
            if not supported:
                state = "unsupported"
                handler_ids = []
            bindings.append({"cli": cli, "native": native, "role": binding.get("role"),
                             "support_status": binding.get("support_status", "supported"),
                             "event_type": binding.get("event_type"), "state": state,
                             "observed_state": observed_state,
                             "configured": supported, "activity": observed,
                             "installation": installation,
                             "handler_ids": handler_ids})
        handlers = [{"id": h.id, "mode": h.mode, "on": sorted(h.on),
                     "on_native": sorted(h.on_native), "clis": sorted(h.clis),
                     "enabled": h.enabled, "timeout_ms": h.timeout_ms, "order": h.order,
                     "after": sorted(h.after),
                     "require_env": h.require_env,
                     "match_tool": h.match_tool.pattern if h.match_tool else None,
                     "state": "dependency_missing" if h.id in getattr(self.cfg, "missing", {}) else "configured" if h.enabled else "disabled",
                     "missing_commands": getattr(self.cfg, "missing", {}).get(h.id, [])}
                    for h in self.cfg.handlers]
        if PUBLISH_ENABLED:
            handlers.insert(0, {"id": "bloodbank-publisher", "mode": "async",
                               "on": sorted({b.get("role") for b in self.cfg.bindings.values() if b.get("role") and b.get("event_type")}),
                               "on_native": [], "clis": [], "enabled": True,
                               "timeout_ms": 10000, "order": 0, "require_env": [],
                               "match_tool": None, "state": "configured"})
        return {"schema_version": SCHEMA_VERSION, "generated_at": now_iso(),
                "dependency_warnings": [{"handler_id": hid, "command": cmd}
                                        for hid, commands in getattr(self.cfg, "missing", {}).items() for cmd in commands],
                "hub": {"state": "failed" if self.cfg.error or self.journal_error or transport_error else "draining" if getattr(self, "draining", False) else "running",
                        "started_at": self.started_at, "pid": os.getpid(),
                        "registry_error": self.cfg.error, "journal_error": self.journal_error,
                        "transport_error": transport_error,
                        "registry": [str(p) for p in getattr(self.cfg, "registry_paths", [])],
                        "socket": {"path": str(self.socket_path) if self.socket_path else None,
                                   "present": socket_present, "activated": self.socket_activated},
                        "publish_enabled": PUBLISH_ENABLED, "async_running": len(self.background),
                        "accountability": {**getattr(self, "accountability", {}),
                                           "journal": (self.store.write_stats() if getattr(self, "store", None) else {}),
                                           "unrecorded_outcomes": sum(1 for v in getattr(self, "inflight", {}).values() if v is not None),
                                           "handlers_owned": len(getattr(self, "inflight", {}))},
                        "publish_spool": {**getattr(self, "publish_spool_stats", {}),
                                          "queued_now": sum(1 for w in getattr(self, "publish_work", {}).values()
                                                            if w["state"] == "queued"),
                                          "files": self.spool.pending_files() if getattr(self, "spool", None) else 0},
                        "observation_delivery": observation_delivery,
                        "request_failures": self.failures.summary()},
                "bindings": bindings, "handlers": handlers, "installed_inventory": inventory, **summary}

    async def observe(self) -> None:
        """Publish inventory changes and compact health, never native payloads.

        Send a full inventory before backfill starts. Hourly snapshots ensure a
        new collector can bootstrap even after broker retention expires the
        initial startup/configuration event.
        """
        fingerprint = None
        last_full = 0.0
        worker = None
        try:
            while True:
                try:
                    snapshot = await self.status()
                    current = configuration_fingerprint(snapshot)
                    full = current != fingerprint or time.monotonic() - last_full >= 3600
                    await self.journal("observe_snapshot", snapshot, heartbeat=not full)
                    fingerprint = current
                    if full:
                        last_full = time.monotonic()
                except Exception as exc:
                    log(f"hook snapshot observation retry: {type(exc).__name__}")
                if worker is None:
                    worker = asyncio.create_task(self.observations.run())
                await asyncio.sleep(OBSERVATION_INTERVAL)
        finally:
            if worker is not None:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def installed_inventory(self) -> dict:
        async with self.inventory_lock:
            if self.inventory is not None and time.monotonic() - self.inventory_at < 30:
                return self.inventory

            def collect() -> dict:
                path = AGENT_HOOKS_DIR / "health" / "installed_inventory.py"
                if not path.is_file():
                    return {"generated_at": now_iso(), "status": "unavailable", "reason": "inventory_not_installed", "clis": []}
                name = "hook_hub_installed_inventory"
                spec = importlib.util.spec_from_file_location(name, path)
                if spec is None or spec.loader is None:
                    raise ImportError("inventory_loader_unavailable")
                module = importlib.util.module_from_spec(spec)
                sys.modules[name] = module
                sync_module = sys.modules.get("sync")
                if sync_module is not None and Path(getattr(sync_module, "__file__", "")).resolve() == (AGENT_HOOKS_DIR / "sync.py").resolve():
                    importlib.reload(sync_module)
                spec.loader.exec_module(module)
                return module.collect_installed_inventory()

            try:
                self.inventory = await asyncio.to_thread(collect)
            except Exception as exc:
                self.inventory = {"generated_at": now_iso(), "status": "unavailable", "reason": type(exc).__name__, "clis": []}
            self.inventory_at = time.monotonic()
            return self.inventory

    async def http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await self.connection(self.http_request, reader, writer)

    async def connection(self, callback, reader: asyncio.StreamReader,
                         writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self.connections.add(task)
        try:
            await callback(reader, writer)
        finally:
            try:
                if task.cancelling():
                    writer.transport.abort()
                else:
                    writer.close()
                    await writer.wait_closed()
            except (OSError, ConnectionError):
                pass
            finally:
                self.connections.discard(task)

    async def http_request(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        code, body = 200, {}
        try:
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2)
            if len(headers) > 16384:
                raise ValueError("headers too large")
            method, target, _ = headers.split(b"\r\n", 1)[0].decode("ascii").split(" ", 2)
            path = urlsplit(target)
            if method != "GET":
                code, body = 405, {"error": "method_not_allowed"}
            elif path.path in {"/health", "/v1/hooks/status"}:
                body = await self.status()
            elif path.path == "/v1/hooks/invocations":
                query = parse_qs(path.query)
                args = {name: query[name][0] for name in ("cli", "native", "handler", "status", "limit", "offset") if name in query}
                body = await self.journal("history", **args)
            elif path.path.startswith("/v1/hooks/invocations/"):
                detail = await self.journal("detail", unquote(path.path.rsplit("/", 1)[1]))
                if detail is None:
                    code, body = 404, {"error": "invocation_not_found"}
                else:
                    body = {"invocation": detail}
            else:
                code, body = 404, {"error": "not_found"}
        except (ValueError, UnicodeDecodeError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            code, body = 400, {"error": "invalid_request"}
        except asyncio.TimeoutError:
            code, body = 408, {"error": "request_timeout"}
        except Exception as exc:
            code, body = 503, {"error": "journal_unavailable", "reason": type(exc).__name__}
        body = {"schema_version": SCHEMA_VERSION, "generated_at": now_iso(), **body}
        raw = json.dumps(body, separators=(",", ":")).encode()
        try:
            writer.write(f"HTTP/1.1 {code} Response\r\nContent-Type: application/json\r\nCache-Control: no-store\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n\r\n".encode() + raw)
            await writer.drain()
        except (OSError, ConnectionError):
            pass

    async def handle(self, reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter) -> None:
        await self.connection(self.handle_request, reader, writer)

    async def read_request(self, reader: asyncio.StreamReader) -> tuple[dict, int]:
        """Read one whole request frame and parse it.

        StreamReader.read(n) returns whatever is buffered, not n bytes: a request
        bigger than one socket chunk (~200 KB over a unix socket) used to arrive
        truncated, fail json.loads and be dropped. Read until the client's EOF
        (it SHUT_WRs after sending) or until a newline-terminated frame parses,
        bounded by MAX_REQUEST_BYTES and one deadline for the whole frame.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SYNC_BUDGET + 1
        buf = bytearray()
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise RequestError("read_timeout", len(buf), buf)
            try:
                chunk = await asyncio.wait_for(reader.read(READ_CHUNK), timeout=remaining)
            except asyncio.TimeoutError:
                raise RequestError("read_timeout", len(buf), buf) from None
            if not chunk:
                break
            buf += chunk
            if len(buf) > MAX_REQUEST_BYTES:
                raise RequestError("too_large", len(buf), buf)
            if chunk.endswith(b"\n"):
                try:
                    req = json.loads(buf)
                except ValueError:
                    continue            # a newline inside pretty-printed JSON; keep reading
                if not isinstance(req, dict):
                    raise RequestError("not_object", len(buf), buf)
                return req, len(buf)
        try:
            req = json.loads(buf)
        except ValueError:
            raise RequestError("invalid_json", len(buf), buf) from None
        if not isinstance(req, dict):
            raise RequestError("not_object", len(buf), buf)
        return req, len(buf)

    def record_failure(self, reason: str, size: int, *, cli: str = "", native: str = "") -> None:
        binding = self.cfg.bindings.get((cli, native)) if cli and native else None
        row = self.failures.record(reason=reason, size=size, cli=cli, native=native,
                                   role=binding.get("role") if binding else None)
        log(f"request failed: {reason} cli={row['cli']} native={row['native']} role={row['role']} bytes={size}")

    async def handle_request(self, reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter) -> None:
        cli = native = ""
        size = 0
        try:
            try:
                req, size = await self.read_request(reader)
            except RequestError as exc:
                cli, native = sniff(bytes(exc.head))
                self.record_failure(exc.reason, exc.size, cli=cli, native=native)
                req = None
            if req is not None:
                cli, native = str(req.get("cli", ""))[:64], str(req.get("native", ""))[:128]
                reply = await self.dispatch(req)
            else:
                reply = {"v": 1, "stdout": "", "exit_code": 0, "handled": []}
        except Exception as exc:
            self.record_failure(f"dispatch:{type(exc).__name__}", size, cli=cli, native=native)
            reply = {"v": 1, "stdout": "", "exit_code": 0, "handled": []}
        try:
            writer.write(json.dumps(reply, separators=(",", ":")).encode() + b"\n")
            await writer.drain()
        except (OSError, ConnectionError):
            pass


class RequestError(Exception):
    def __init__(self, reason: str, size: int, buf: bytearray) -> None:
        super().__init__(reason)
        self.reason = reason
        self.size = size
        self.head = bytes(buf[:512])


def listener() -> socket.socket | None:
    """Return the systemd-activated listening socket, if we were socket-activated."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    count = int(os.environ.get("LISTEN_FDS", "0") or 0)
    if count < 1:
        return None
    sock = socket.socket(fileno=SD_LISTEN_FDS_START)
    sock.setblocking(False)
    return sock


def default_socket_path() -> str:
    explicit = os.environ.get("BB_HOOK_SOCKET")
    if explicit:
        return explicit
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        candidate = f"/run/user/{os.getuid()}"
        runtime = (
            candidate
            if os.path.isdir(candidate)
            else os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))
        )
    return str(Path(runtime) / "33god/hook-hub.sock")


async def main() -> int:
    server_obj = Server()
    server_obj.cfg.maybe_reload()

    loop = asyncio.get_running_loop()
    stop = loop.create_future()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(
            sig, lambda: stop.done() or stop.set_result(None)
        )
    # SIGHUP forces a reload even if mtime granularity hid the change.
    loop.add_signal_handler(signal.SIGHUP, lambda: setattr(
        server_obj.cfg, "_stamps", ()
    ))

    sock = listener()
    if sock is not None:
        # The socket unit owns the pathname across daemon restarts. Python 3.13
        # otherwise unlinks it when this inherited server closes, leaving the
        # next service with a listening fd that no native CLI can reach.
        kwargs = {"cleanup_socket": False} if sys.version_info >= (3, 13) else {}
        server_obj.socket_path = Path(os.fsdecode(sock.getsockname()))
        server_obj.socket_activated = True
        server = await asyncio.start_unix_server(server_obj.handle, sock=sock, limit=MAX_REQUEST_BYTES, **kwargs)
        log("listening on systemd-activated socket")
    else:
        path = default_socket_path()
        Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if Path(path).exists():
            Path(path).unlink()        # stale socket from an unclean exit
        server = await asyncio.start_unix_server(server_obj.handle, path=path, limit=MAX_REQUEST_BYTES)
        server_obj.socket_path = Path(path)
        os.chmod(path, 0o600)
        log(f"listening on {path}")

    http_server = None
    if HTTP_PORT:
        try:
            http_server = await asyncio.start_server(server_obj.http, HTTP_HOST, HTTP_PORT, limit=16384)
            log(f"receipt API listening on {HTTP_HOST}:{HTTP_PORT}")
        except OSError as exc:
            log(f"receipt API unavailable: {type(exc).__name__}")

    async def maintenance() -> None:
        while True:
            try:
                await server_obj.journal("prune")
            except Exception:
                pass            # journal() logged it; one failed prune must not end pruning
            await asyncio.sleep(300)

    async def reconciler() -> None:
        while True:
            await asyncio.sleep(RECONCILE_INTERVAL)
            try:
                await server_obj.reconcile_receipts()
            except Exception as exc:
                log(f"receipt reconciler retry: {error_name(exc)}")

    # Listening first: replayed publishers run alongside new hooks, never ahead of their acceptance.
    server_obj.replay_spooled()
    maintenance_task = asyncio.create_task(maintenance())
    reconcile_task = asyncio.create_task(reconciler())
    observation_task = asyncio.create_task(server_obj.observe()) if OBSERVATIONS_ENABLED else None
    await stop
    server.close()
    if http_server is not None:
        http_server.close()
    maintenance_task.cancel()
    reconcile_task.cancel()
    await server_obj.drain()
    if observation_task is not None:
        # Accepted handler completions are already in the durable outbox.
        # Shutdown does not wait for an unavailable broker; restart retries.
        observation_task.cancel()
        await asyncio.gather(observation_task, return_exceptions=True)
    await server.wait_closed()
    if http_server is not None:
        await http_server.wait_closed()
    await asyncio.gather(maintenance_task, reconcile_task, return_exceptions=True)
    log("shutting down")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(0)
