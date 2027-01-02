"""Agent State Machine -- the hook-side proposer.

Every agent CLI already re-triggers into one shared lifecycle vocabulary and
publishes a normalized CloudEvent per role. What nothing did was FOLD that
stream into "what is each agent doing right now". This module does, from
inside the hook process, and `core/asm.lua` arbitrates.

WHY IN THE HOOK AND NOT A BUS CONSUMER. Three reasons, in order of weight:

  1. Two of the most valuable signals never reach the bus at all.
     `_fanout_alert` (publisher.py) returns early and publishes Notification /
     PermissionRequest / TeammateIdle to `deckard.evt.attention`, a core-NATS
     subject captured by NO JetStream stream. A durable consumer is
     structurally blind to `awaiting_human`.
  2. Only a host-local process can key on the agent PROCESS, and only a
     process key is a liveness oracle -- `/proc/<pid>` existing IS the agent
     being alive, which turns `gone` from a TTL guess into an observation.
  3. It is free. Measured on this box: redis connect+EVAL+close is p50
     0.023 ms against a 3000 ms hook ceiling, and against the 0.171 ms NATS
     publish already sitting on this same code path.

FAIL-OPEN IS ABSOLUTE. This runs on every hook of every CLI. Nothing here may
raise, block, or slow an agent: one 250 ms socket deadline, every entry point
wrapped, and a total no-op when Redis is absent.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
from pathlib import Path

from .resp import Connection
from .statekit import Script

# --- tunables --------------------------------------------------------------

TTL_SECONDS   = int(os.environ.get("BLOODBANK_ASM_TTL", "172800"))
LANE_GRACE_MS = 300_000      # a subagent lane older than this is presumed done
ERR_GRACE_MS  = 30_000       # how long a failure keeps the row red
ATTENTION_MS  = 1_800_000    # a BELL: capped at 30 min
# A GATE gets no such cap. An agent can sit on a permission prompt for hours, and
# expiring the block would report `working` for an agent that is still stuck --
# the exact false negative the bell/gate split exists to remove. The real bound
# is /proc liveness, which the sweeper owns.
GATE_MS       = int(os.environ.get("BLOODBANK_ASM_GATE_MS", 12 * 3600 * 1000))
STREAM_MAXLEN = 500
TIMEOUT       = float(os.environ.get("BLOODBANK_ASM_TIMEOUT", "0.25"))

_LUA = Path(__file__).with_name("asm.lua")
# The arbiter, shipped by statekit (consumer 1 of the kit): the prelude is
# prepended and the sha is derived from prelude+body on every call.
_SCRIPT = Script(_LUA)

# Which (cli, event type) pairs have actually fired. A KEY rather than a literal
# inside the Lua so tests can redirect it; see core/asm.lua.
SEEN_KEY = "asm:seen"

# ce_type -> signal. Derived from the SSOT-generated event map rather than a
# hardcoded role list, because hooks.master.json declares TEN roles, not the
# eight its own header comment lists (`turn_complete` and `tool_invoked` are
# both omitted there).
SIGNAL_FOR_TYPE = {
    "bloodbank.agent.session.started":       "start",
    "bloodbank.conversation.turn.started":   "prompt",
    "bloodbank.agent.tool.requested":        "tool_req",
    "bloodbank.agent.tool.completed":        "tool_done",
    "bloodbank.agent.invocation.started":    "sub_start",
    "bloodbank.agent.invocation.completed":  "sub_done",
    "bloodbank.agent.invocation.failed":     "fail",
    # `Stop` is TURN QUIESCENCE, not process exit -- claude, codex and
    # antigravity all bind native Stop to role session_end. Mapping this to a
    # terminal state would delete every live agent's row after every turn.
    # Real exit is observed by the sweeper via /proc, never from an event.
    "bloodbank.agent.session.ended":         "quiesce",
    "bloodbank.conversation.turn.completed": "quiesce",
}

# Rung 1 of the identity ladder: a CLI that publishes its own pid into the hook
# environment. Verified live for claude -- CLAUDE_PID=1698500 matched the
# ancestry walk exactly (starttime 133952459).
PID_ENV_FOR_CLI = {
    "claude": ("CLAUDE_PID",),
    "codex":  ("CODEX_PID",),
}

# Rung 2: the /proc comm to look for when walking up the ancestry chain.
COMM_FOR_CLI = {
    "claude":      ("claude",),
    "codex":       ("codex",),
    "copilot":     ("copilot", "gh"),
    "hermes":      ("hermes",),
    "antigravity": ("antigravity",),
}

# Native session id inside the raw payload, per CLI. Rung 4.
SID_KEYS = ("session_id", "sessionId", "conversationId")

# Rung 2 -- an env var that names the AGENT rather than the process.
#
# Hermes needs this and the other CLIs do not, because a Hermes agent is not a
# process: one profile runs as a long-lived per-profile gateway service AND as N
# transient `hermes-worker-proc_*.scope` units (systemd-run) for cron and tool
# invocations. Keying on the process would file one PM as many agents -- there
# are 9 concurrent james-brennan-pm workers on this box right now, which is one
# agent doing nine things, not nine agents.
#
# HERMES_HOME is present in every one of those processes and names the profile
# exactly, so it is a better identity than any pid. Liveness for these scopes is
# resolved separately, from the per-profile gateway unit -- see core/sweep.py.
IDENTITY_ENV_FOR_CLI = {
    "hermes": "HERMES_HOME",
}

# HERMES_HOME shapes that are infrastructure, not an agent. The single
# fleet-shared command router presents exactly like a profile but represents all
# 25 PMs at once; keying anything on it would collapse the fleet into one row.
# The fleet router presents under TWO different names depending on the source,
# and excluding only one of them excludes neither in practice:
#   HERMES_HOME basename      -> "fleet-bloodbank-gateway"
#   systemd unit, prefix/suffix stripped
#     (hermes-fleet-bloodbank-gateway.service) -> "fleet-bloodbank"
# The first draft listed only the former, and its test asserted the former was
# absent from a map keyed by the latter -- a check that could never fail and
# never verified anything, while the router sat in the gateway map the whole
# time.
NOT_AN_AGENT_PROFILE = frozenset({"fleet-bloodbank-gateway", "fleet-bloodbank"})


def _redis_url() -> str:
    return (
        os.environ.get("ASM_REDIS_URL")
        or os.environ.get("TOOLING_REDIS_URL")
        or os.environ.get("REDIS_URL")
        or "redis://127.0.0.1:6379"
    )


# --- identity --------------------------------------------------------------

def proc_stat(pid: int) -> tuple[str, int, int] | None:
    """Return (comm, ppid, starttime) for *pid*, or None if it is gone.

    comm can itself contain spaces and parentheses, so the split is anchored on
    the LAST ')' rather than on whitespace.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except (OSError, ValueError):
        return None
    close = raw.rfind(")")
    if close < 0:
        return None
    open_paren = raw.find("(")
    comm = raw[open_paren + 1 : close]
    rest = raw[close + 2 :].split()
    if len(rest) < 20:
        return None
    try:
        # rest[0] is field 3 (state), so field N lives at index N-3.
        return comm, int(rest[1]), int(rest[19])
    except (ValueError, IndexError):
        return None


def _matches(comm: str, cli: str) -> bool:
    """By its whole name: claude-desktop and codex-update-manager are no agents."""
    return comm in COMM_FOR_CLI.get(cli, (cli,))


def session_scope(cli: str, native_id: str) -> str:
    # Escape the reserved digest namespace for *all* literal IDs in that
    # namespace. Existing ordinary short IDs keep their historical keys.
    if len(native_id.encode("utf-8")) <= 96 and not native_id.startswith(("sha256:", "raw:")):
        return f"{cli}:s:{native_id}"
    if len(native_id.encode("utf-8")) <= 96:
        return f"{cli}:s:raw:{native_id}"
    return f"{cli}:s:sha256:{hashlib.sha256(native_id.encode('utf-8')).hexdigest()}"


def resolve_scope(cli: str, payload: object) -> tuple[str, str, int, int]:
    """Resolve (scope, basis, pid, starttime) via the four-rung ladder.

    NOT the zellij pane, and this is settled by measurement rather than taste:
    pane presence is not a per-process invariant. Over 12h of live events, 33
    of 90 codex correlation-sessions contained BOTH paned and unpaned events,
    and codex `session.started` was 0/9 paned against 635/734 paned tool
    events. A pane-keyed row files one agent's tool events and its session
    events in two different places. Headless hermes is 0/1292 paned -- the
    whole PM fleet would simply vanish.

    NOT correlationid either: every CLI keeps ONE session file per machine
    (~/.claude/bloodbank-session.json), written with no locking and reminted on
    every session.ended, so concurrent panes share and rotate it. 58% of claude
    correlationids span more than one working directory.

    `starttime` is what makes pid reuse unconfusable, so no epoch counter is
    needed.
    """
    # A caller-provided PID is only a hint. Under the hub it must agree with
    # the synchronously captured incarnation, otherwise it may be inherited from
    # another live process of the same CLI.
    captured_pid = os.environ.get("BB_HOOK_AGENT_PID", "")
    captured_start = os.environ.get("BB_HOOK_AGENT_START", "")
    if captured_pid.isdigit() and captured_start.isdigit() and int(captured_pid) > 0 and int(captured_start) > 0 and cli != "hermes":
        st = proc_stat(int(captured_pid))
        # bb-hook's name for it: a versioned binary ("2.1.358") does not carry its own.
        named = os.environ.get("BB_HOOK_AGENT_COMM", "")
        if st and st[2] == int(captured_start) and (_matches(st[0], cli) or _matches(named, cli)):
            return f"{cli}:p:{captured_pid}.{captured_start}", "proc-captured", int(captured_pid), int(captured_start)

    # Rung 2 -- an env var that names the agent. Ahead of the ancestry walk on
    # purpose: for a Hermes worker scope the walk WOULD find a `hermes` process,
    # but a transient per-invocation one, producing a fresh row every cron tick.
    env_var = IDENTITY_ENV_FOR_CLI.get(cli)
    if env_var:
        raw = os.environ.get(env_var, "").rstrip("/")
        profile = os.path.basename(raw) if raw else ""
        if profile and profile not in NOT_AN_AGENT_PROFILE:
            return f"{cli}:a:{profile[:96]}", "agent-env", 0, 0

    # Rung 3 -- walk up the ancestry to the first process that IS the CLI.
    # A hub child must walk the hook caller, not the hub's ancestry.
    # A rejected captured incarnation cannot be repaired by walking an old
    # caller PID: that PID may now identify an unrelated recycled process.
    caller = os.environ.get("BB_HOOK_PARENT_PID")
    pid = (0 if captured_pid and captured_start else
           int(caller) if caller and caller.isdigit() else (0 if caller is not None else os.getpid()))
    for _ in range(12):
        st = proc_stat(pid)
        if st is None:
            break
        comm, ppid, starttime = st
        if _matches(comm, cli):
            hint = os.environ.get(PID_ENV_FOR_CLI.get(cli, ("",))[0], "")
            basis = "proc-env" if hint.isdigit() and int(hint) == pid else "proc-walk"
            return f"{cli}:p:{pid}.{starttime}", basis, pid, starttime
        if ppid <= 1:
            break
        pid = ppid

    # Rung 4 -- a native session id, for a daemon whose comm never matches.
    if isinstance(payload, dict):
        for key in SID_KEYS:
            val = payload.get(key)
            if isinstance(val, str) and val:
                return session_scope(cli, val), "sid", 0, 0

    # Rung 5 -- the floor. Always available.
    if caller is not None:
        # Hub ancestry is never evidence of the originating agent.
        return "", "unobservable", 0, 0
    ppid = os.getppid()
    st = proc_stat(ppid)
    starttime = st[2] if st else 0
    return f"{cli}:x:{ppid}.{starttime}", "ppid", ppid, starttime


def _field(payload: object, *keys: str) -> str:
    """Read a bounded native identity, never synthesize one from content."""
    if not isinstance(payload, dict):
        return ""
    rows = [payload]
    for key in ("payload", "extra", "data"):
        if isinstance(payload.get(key), dict):
            rows.append(payload[key])
    for row in rows:
        for key in keys:
            value = row.get(key)
            if isinstance(value, str) and value and len(value.encode("utf-8")) <= 512:
                return value
    return ""


def _lane(signal: str, payload: object) -> str:
    """Which lane this event belongs to.

    Reports an IDENTITY, never a judgement -- deciding whether this lane is a
    subagent is asm.lua's job, because only it can compare against the first
    lane the scope ever reported. That split matters: CLAUDE_CODE_SESSION_ID is
    set in every child process Claude Code spawns, hook runners included, so a
    judgement made here would mark every claude agent as delegating forever.
    """
    child = _field(payload, "child_session_id", "subagent_id", "agent_id", "agentId")
    if not child:
        candidate = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        if len(candidate.encode("utf-8")) <= 512:
            child = candidate
    if child:
        if len(child.encode("utf-8")) <= 64 and not child.startswith(("sha256:", "raw:")):
            return child
        if len(child.encode("utf-8")) <= 64:
            return "raw:" + child
        return "sha256:" + hashlib.sha256(child.encode("utf-8")).hexdigest()
    if signal in ("sub_start", "sub_done"):
        # We know a subagent exists but cannot name it. One shared lane means N
        # concurrent subagents count as one -- imprecise, never an underflow.
        return "anon"
    return "main"


def _failed(payload: object) -> bool:
    """Does this post_tool payload actually signal an error?

    Honest coverage is poor and that is not this module's fault: claude
    published 39,460 tool completions in 7 days with ZERO errors, because
    PostToolUseFailure and StopFailure exist in the live settings.json but are
    absent from hooks.master.json. Binding those is a separate, high-value fix.
    """
    if not isinstance(payload, dict):
        return False
    inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
    if not isinstance(inner, dict):
        return False
    if inner.get("error"):
        return True
    extra = inner.get("extra")
    if isinstance(extra, dict):
        if extra.get("error_type") or extra.get("error_message"):
            return True
        if str(extra.get("status", "")).lower() in ("error", "failed", "failure"):
            return True
    return False


# --- dispatch --------------------------------------------------------------

def _hub_socket() -> str:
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


def dispatch(transition: dict, cli: str, cwd: str) -> None:
    """Fire-and-forget one transition into the live hook-hub socket.

    Deliberately never reads the reply: hub.py tolerates that explicitly
    ("client gave up; its own deadline covers it") and spawns async handlers
    BEFORE composing the reply. Measured p50 0.004 ms / max 0.035 ms over 60
    frames against the running daemon -- versus ~4 ms to spawn a `bb-hook`
    subprocess.

    This needs no hub patch to reach a handler: dispatch() falls back to
    native-name-only selection, and select() already matches
    `native in handler.on_native`, so a row with on_native = ["transition"]
    fires today.
    """
    env = {
        "BB_ASM_FROM":    str(transition.get("from", "")),
        "BB_ASM_TO":      str(transition.get("to", "")),
        "BB_ASM_SCOPE":   str(transition.get("scope", "")),
        "BB_ASM_HELD_MS": str(transition.get("held_ms", "")),
    }
    for var in ("ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
        if os.environ.get(var):
            env[var] = os.environ[var]

    req = json.dumps(
        {"v": 1, "cli": cli, "native": "transition",
         "payload": transition, "env": env, "cwd": cwd},
        separators=(",", ":"),
    ).encode("utf-8")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(TIMEOUT)
        sock.connect(_hub_socket())
        sock.sendall(req + b"\n")
        sock.shutdown(socket.SHUT_WR)
    finally:
        try:
            sock.close()
        except OSError:
            pass


DEFAULT_DERIVED = {
    "version": 1,
    "derived": {
        "busy": {"primary": "working"},
        "idle": {"primary": "session"},
        "burnout": {"primary": "working", "min_work_ms": 7200000, "min_projects": 3},
    },
}


def validate_projection_config(config: object) -> dict:
    """Validate the deliberately small schema without adding a runtime dependency."""
    import re
    import math
    def normalize(value):
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            return int(value)
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        if isinstance(value, list):
            return [normalize(item) for item in value]
        return value
    config = normalize(config)
    if not isinstance(config, dict) or not {"version", "derived"} <= set(config) or not set(config) <= {"version", "derived", "subscriptions", "inactivity_ms"} or type(config["version"]) is not int or config["version"] != 1:
        raise ValueError("invalid ASM config")
    inactivity = config.get("inactivity_ms", 86400000)
    if type(inactivity) is not int or not 1000 <= inactivity <= 2592000000:
        raise ValueError("invalid inactivity threshold")
    subscriptions = config.get("subscriptions", {})
    if not isinstance(subscriptions, dict) or len(subscriptions) > 64:
        raise ValueError("invalid subscriptions")
    for name, rule in subscriptions.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name):
            raise ValueError("invalid subscription name")
        if not isinstance(rule, dict) or set(rule) != {"projects", "threshold"}:
            raise ValueError("invalid subscription rule")
        projects = rule["projects"]
        if not isinstance(projects, list) or not 1 <= len(projects) <= 64 or any(not isinstance(x, str) or len(x) > 128 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", x) for x in projects) or len(set(projects)) != len(projects):
            raise ValueError("invalid subscription projects")
        if type(rule["threshold"]) is not int or not 1 <= rule["threshold"] <= 1000000:
            raise ValueError("invalid subscription threshold")
    derived = config["derived"]
    if not isinstance(derived, dict) or len(derived) > 64:
        raise ValueError("invalid derived definitions")
    for name, rule in derived.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name):
            raise ValueError("invalid derived name")
        if not isinstance(rule, dict) or not set(rule) <= {"primary", "min_work_ms", "min_projects"} or rule.get("primary") not in ("working", "session"):
            raise ValueError("invalid derived rule")
        for key, maximum in (("min_work_ms", 9007199254740991), ("min_projects", 1000)):
            if key in rule and (type(rule[key]) is not int or not 0 <= rule[key] <= maximum):
                raise ValueError("invalid derived threshold")
    return config


def configure_projection(conn: Connection, scope: str, config: dict, *, prefix: str = "") -> None:
    """Install declarations on an existing scope; changes start a new counter generation."""
    config = validate_projection_config(config)
    key = f"{prefix}asm:a:{scope}"
    body = json.dumps(config, sort_keys=True, separators=(",", ":"))
    script = """if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
    if redis.call('GET', KEYS[2]) ~= ARGV[1] then
      redis.call('SET', KEYS[2], ARGV[1])
      local generation = redis.call('INCR', KEYS[2] .. ':generation')
      redis.call('HSET', KEYS[1], 'projection_config', ARGV[1], 'projection_config_generation', generation)
      redis.call('HDEL', KEYS[1], 'subscription_v1')
      local sid = redis.call('HGET', KEYS[1], 'session_id')
      if sid and sid ~= '' then
        local fence = ARGV[3] .. redis.sha1hex(ARGV[4] .. '\\0' .. sid)
        redis.call('HDEL', fence, 'subscription_v1')
      end
      redis.call('EXPIRE', KEYS[1], ARGV[2])
      redis.call('PERSIST', KEYS[3])
    end
    return 1"""
    lifetime = max(TTL_SECONDS, ((config.get("inactivity_ms", 86400000) + 999) // 1000) * 2)
    if conn.command("EVAL", script, 3, key, f"{prefix}asm:config:{scope}", f"{prefix}asm:live", body, lifetime,
                    f"{prefix}asm:session:", scope) != 1:
        raise ValueError("scope absent")


def read_projection(conn: Connection, scope: str, *, prefix: str = "",
                    config: dict | None = None, now_ms: int | None = None) -> dict | None:
    """Read the arbiter's primary lanes and independently declared derived states."""
    raw = conn.command("HGETALL", f"{prefix}asm:a:{scope}")
    if not raw:
        if conn.command("EXISTS", f"{prefix}asm:expired:{scope}"):
            return {"scope": scope, "status": "expired"}
        return None
    h = dict(zip(raw[::2], raw[1::2]))
    effective = config if config is not None else json.loads(h.get("projection_config") or "null") or DEFAULT_DERIVED
    rules = validate_projection_config(effective)["derived"]
    if not h.get("projection_v1"):
        return {"scope": scope, "status": "unresolved", "legacy_state": h.get("state")}
    p = json.loads(h["projection_v1"])
    if now_ms is None:
        clock = conn.command("TIME")
        now_ms = int(clock[0]) * 1000 + int(clock[1]) // 1000
    work = int(p.get("work_ms", 0))
    if p.get("work_since", 0):
        work += max(0, now_ms - int(p["work_since"]))
    projects = sorted(p.get("projects", {}).keys())
    lanes = {}
    for lane, item in p.get("lanes", {}).items():
        frames = item.get("frames") or []
        if isinstance(frames, dict):
            frames = []
        primary = ["session"] + ["working"] * len(frames)
        active = "working" if frames or item.get("turn") is True else "session"
        derived = {name: active == rule["primary"] and work >= rule.get("min_work_ms", 0)
                   and len(projects) >= rule.get("min_projects", 0) for name, rule in rules.items()}
        lanes[lane] = {"primary": primary, "derived": derived}
    main = h.get("projection_main", "")
    session = h.get("session_id") or None
    accounting = None
    if session:
        digest = hashlib.sha1((scope + "\0" + session).encode("utf-8")).hexdigest()
        accounting = conn.command("HGET", f"{prefix}asm:session:{digest}", "accounting")
    return {"scope": scope, "status": "resolved", "legacy_state": h.get("state"),
            "accounting": accounting or "ok",
            "session": h.get("session_id") or None,
            "employee": h.get("projection_employee") or None,
            "parent_scope": h.get("projection_parent_scope") or None,
            "main_lane": main or None, "lanes": lanes,
            "work_ms": work, "projects": projects,
            "subscriptions": {name: {"count": item.get("count", 0), "fired": item.get("fired", False)}
                              for name, item in json.loads(h.get("subscription_v1") or "{}").items()}}


# --- entry point -----------------------------------------------------------

def _eval(conn: Connection, keys: list[str], args: list[object]) -> object:
    """Run asm.lua (statekit.Script: EVALSHA, SCRIPT LOAD on NOSCRIPT).

    The sha is DERIVED from the script body on every call rather than cached,
    and that is not a micro-optimization -- it is the only version of this
    that is correct. Redis keys its script cache by the SHA1 of the body, so an
    edited asm.lua is a different sha by construction. A sha cached in a file
    silently kept running the PREVIOUS script after every edit: EVALSHA
    succeeded against Redis's still-warm cache, so there was no error to
    notice, and new signals were simply ignored. Caught only because a
    freshly-added `gone` signal did nothing at all.

    Costs one ~12KB read and a sha1 per hook -- tens of microseconds against a
    250ms deadline.
    """
    return _SCRIPT(conn, keys, args)


def fire(conn: Connection, scope: str, signal: str, h: dict,
         live_key: str | None = None, seen_key: str | None = None, *,
         prefix: str = "", expected_activity: int | None = None,
         expire_before: int | None = None) -> dict | None:
    """Push one signal for an EXISTING scope through asm.lua. The transition, or None.

    The proposer entry point for everything that is not a hook: the sweeper's
    `stale`/`gone`/`discover` verdicts and a surface's `ack`. Those observers
    know a scope and a fact about it, not a CloudEvent, so `record()`'s identity
    ladder has nothing to resolve -- but the arbitration must still be the same
    arbitration, or there are two state machines again.

    `h` is the scope's current hash; its fields are carried straight back so an
    out-of-band signal cannot blank the identity that hooks established.
    `prefix` namespaces every key and the transition channel. Explicit
    live_key/seen_key overrides are complete names, retained for older callers.
    """
    zsess, zpane = h.get("zellij_session", ""), h.get("zellij_pane", "")
    pane_idx = f"{prefix}asm:idx:pane:{zsess}:{zpane}" if (zsess and zpane) else ""
    meta = {
        "cli": h.get("cli", ""), "pid": h.get("pid", ""),
        "starttime": h.get("starttime", ""), "cwd": h.get("cwd", ""),
        "basis": h.get("basis", ""), "zellij_session": zsess,
        "zellij_pane": zpane, "correlationid": h.get("correlationid", ""),
        # NOT a role, and deliberately NOT written into the telemetry hash:
        # `stale`, `gone`, `discover` and `ack` are VERDICTS about an agent, not
        # event types it emitted. Stamping them as roles put `claude|sweep:ack`
        # and `hermes|sweep:gone` into asm:seen beside real CloudEvents types,
        # and attributed a surface's ack to the sweeper. The verdict is already
        # carried by `reason` on the transition.
        "session_id": "", "last_role": "",
        "profile": h.get("profile", ""),
        "projection_v1": bool(h.get("projection_v1")),
        "expected_activity": expected_activity, "expire_before": expire_before,
        "expected_revision": h.get("activity_seq", "0"),
        "expected_liveness": h.get("liveness_seq", "0"),
        "observer": True,
        "snapshot": ({key: str(h.get(key) or "") for key in
                      ("state", "session_id", "activity_seq", "liveness_seq", "projection_config", "projection_config_generation",
                       "last_ms", "seq", "pid", "starttime", "basis")}
                     if signal in ("stale", "gone", "ack", "expire", "observe_alive") and "state" in h
                     else None),
    }
    keys = [f"{prefix}asm:a:{scope}", f"{prefix}asm:t:{scope}",
            f"{prefix}asm:lane:{scope}",
            live_key if live_key is not None else f"{prefix}asm:live", pane_idx,
            seen_key if seen_key is not None else f"{prefix}{SEEN_KEY}",
            f"{prefix}asm:transitions"]
    args = [signal, TTL_SECONDS, "main", json.dumps(meta, separators=(",", ":")),
            LANE_GRACE_MS, ERR_GRACE_MS, ATTENTION_MS, STREAM_MAXLEN, scope]
    result = _eval(conn, keys, args)
    if not result:
        return None
    if result == "expired":
        return {"expired": True}
    try:
        return json.loads(result)
    except (TypeError, ValueError):
        return None


def record(cli: str, ce_type: str | None, alert_kind: str | None,
           payload: object, log=None, attention_kind: str | None = None, *,
           prefix: str = "", native_session_id: str = "", correlationid: str = "",
           hook_name: str = "", event_id: str | None = None,
           project: str | None = None, employee: str | None = None,
           parent_scope: str | None = None) -> None:
    """Fold one hook into the state machine. Never raises. Never blocks."""
    if os.environ.get("BLOODBANK_ASM", "true") != "true":
        return
    try:
        if alert_kind == "attention":
            signal = "attention"
        elif ce_type:
            signal = SIGNAL_FOR_TYPE.get(ce_type)
            if signal == "tool_done" and _failed(payload):
                signal = "fail"
        else:
            return
        if not signal:
            return

        scope, basis, pid, starttime = resolve_scope(cli, payload)
        if not scope and native_session_id:
            scope, basis = session_scope(cli, native_session_id), "sid"
        if not scope:
            return
        # Only explicitly terminal native hooks delete session-keyed rows.
        # Stop is a turn boundary on interactive harnesses, never proof of exit.
        terminal_hooks = {"SessionEnd", "sessionEnd", "on_session_finalize", "session.deleted", "session.end"}
        if hook_name in terminal_hooks:
            signal = "gone" if basis == "sid" else "session_end"
        cwd = os.getcwd()
        zsess = os.environ.get("ZELLIJ_SESSION_NAME", "")
        zpane = os.environ.get("ZELLIJ_PANE_ID", "")

        tool_id = _field(payload, "tool_call_id", "tool_use_id", "toolCallId", "toolUseId")
        lane = _lane(signal, payload)
        if not event_id and native_session_id and tool_id and signal in ("tool_req", "tool_done", "fail"):
            phase = "request" if signal == "tool_req" else "completion"
            identity = json.dumps([cli, native_session_id, lane, tool_id, phase], separators=(",", ":"))
            event_id = "native-tool:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
        meta = {
            "cli": cli, "pid": pid, "starttime": starttime, "cwd": cwd,
            "basis": basis, "zellij_session": zsess, "zellij_pane": zpane,
            "correlationid": correlationid, "session_id": native_session_id,
            "last_role": ce_type or alert_kind or "",
            # Which kind of attention, straight from the SSOT. A bell is answered
            # by being seen; a gate is answered only by a keypress, so a surface
            # must never clear one. Absent => bell, deliberately: wrongly
            # acknowledging a bell costs a repaint, wrongly holding a gate open
            # would freeze an agent in awaiting_human until its process dies.
            "attention_kind": attention_kind or "bell",
            "gate_ms": GATE_MS,
            # Only set for an agent-env scope; the sweeper resolves liveness
            # from this profile's gateway unit rather than from a pid.
            "profile": scope.split(":a:", 1)[1] if ":a:" in scope else "",
            "event_id": event_id or "", "projection_v1": True, "hook_activity": True,
            "tool_id": _field(payload, "tool_call_id", "tool_use_id", "toolCallId", "toolUseId"),
            "project": project or "", "employee": employee or "",
            "parent_scope": parent_scope or "",
        }
        # The pane is carried as a FIELD and a secondary index, never as
        # identity -- see resolve_scope().
        pane_idx = f"{prefix}asm:idx:pane:{zsess}:{zpane}" if (zsess and zpane) else ""

        keys = [f"{prefix}asm:a:{scope}", f"{prefix}asm:t:{scope}",
                f"{prefix}asm:lane:{scope}", f"{prefix}asm:live", pane_idx,
                f"{prefix}{SEEN_KEY}", f"{prefix}asm:transitions"]
        args = [signal, TTL_SECONDS, _lane(signal, payload),
                json.dumps(meta, separators=(",", ":")),
                LANE_GRACE_MS, ERR_GRACE_MS, ATTENTION_MS, STREAM_MAXLEN, scope]

        with Connection(_redis_url(), timeout=TIMEOUT) as conn:
            result = _eval(conn, keys, args)

        if not result:
            return                      # no-op edge; nothing changed
        try:
            transition = json.loads(result)
        except (TypeError, ValueError):
            return
        if transition.get("asm_refused"):
            if log is not None:
                log(f"asm accounting refused: {transition['asm_refused']}")
            return
        dispatch(transition, cli, cwd)
    except Exception as exc:            # noqa: BLE001 -- fail-open is the point
        if log is not None:
            try:
                log(f"asm skipped: {exc!r}")
            except Exception:
                pass
