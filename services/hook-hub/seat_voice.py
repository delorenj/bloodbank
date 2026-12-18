"""seat-voice: a Claude turn Jarad typed is spoken aloud in his project PM's voice, at his current seat (I-17, phase 1).

Hub row `seat-voice` (async, turn_completed, claude). The handler only decides and hands off; it never waits:

  handler (this process, returns at once)         worker (detached, start_new_session; this file run as a script)
  - kill switch + project list                    - resolves project -> PM -> voice with `flume identity voice
  - text present, not a silent marker               project-pm --cwd <cwd> --json` (cached per cwd, 10 min)
  - attended interactive Claude session           - writes its token to pending/<pm>; sleeps the debounce (20 s)
  - last user prompt is the operator's own        - only the newest token for that PM speaks (latest wins)
  - not quiet hours (22:00-08:00 New York)        - flock per PM, so two speaks never overlap
  - a cached "no PM" / "project not enabled"      - `earshot say --seat auto --summarize --voice V --slug seat-<pm> -`
    answer ends it here                             with the text on stdin; logs the outcome

The hub kills a handler's process group ~0.15 s after the handler exits, hence the new session for the worker, and
its stdio goes to /dev/null so the hub's pipe reads see EOF at once.

Every gate fails closed and every skip is one line in ~/.local/state/33god/hook-hub/seat-voice/seat-voice.log (a
repeat of the same reason for the same session is not logged again). Kill switch: ~/.config/earshot/seat-voice.json
{"enabled": true, "projects": ["flume"]} ("*" = every project that has a PM). A missing file is off.

Which environment reaches a hub handler is decided by bb-hook's ENV_ALLOWLIST: ZELLIJ_PANE_ID, TMUX and the three
BMAD_LOOP_* names do; nothing else of that kind does. So the attended gate also reads the agent process's own
/proc/<pid>/environ (authoritative; the hub's child env starts from the hub's own, not the pane's) and treats the
handler env only as a fallback when that file cannot be read.

Stdlib only: the hub runs it under the system python.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

CONCERN = "seat-voice"
TZ = ZoneInfo("America/New_York")
QUIET_START_H, QUIET_END_H = 22, 8
CACHE_TTL_S = 600
DEBOUNCE_S = 20.0
SAY_TIMEOUT_S = 120
FLUME_TIMEOUT_S = 20
MAX_TEXT = 8000
TRANSCRIPT_SCAN_LIMIT = 64 << 20
LOG_MAX_BYTES = 200_000
MACHINE_PREFIXES = ("<task-notification", "<agent-message", "automatic message from", "fallback wake:",
                    "this session is being continued")  # the last one: the summary Claude writes after a compaction, not a prompt
SILENT = re.compile(r"^\s*(\[SILENT\]|NO_REPLY|HEARTBEAT_OK)\s*$", re.I)
Spawn = Callable[[list[str], Mapping[str, str]], Any]


# --------------------------------------------------------------------------------------------------------------------
# paths and tiny state helpers
# --------------------------------------------------------------------------------------------------------------------

def state_dir(env: Mapping[str, str]) -> Path:
    base = env.get("SEAT_VOICE_STATE_DIR") or str(Path.home() / ".local/state/33god/hook-hub/seat-voice")
    path = Path(base)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def config_path(env: Mapping[str, str]) -> Path:
    return Path(env.get("SEAT_VOICE_CONFIG") or Path.home() / ".config/earshot/seat-voice.json")


def sessions_dir(env: Mapping[str, str]) -> Path:
    return Path(env.get("SEAT_VOICE_SESSIONS_DIR") or Path.home() / ".claude/sessions")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, path)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(TZ)).astimezone(TZ).isoformat(timespec="seconds")


def log_line(env: Mapping[str, str], line: str) -> None:
    try:
        path = state_dir(env) / "seat-voice.log"
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            path.write_bytes(path.read_bytes()[-LOG_MAX_BYTES // 2:].split(b"\n", 1)[-1])
        with path.open("a") as fh:
            fh.write(f"{stamp()} {line}\n")
    except OSError:
        pass


def log_skip(env: Mapping[str, str], session: str, reason: str, **fields: Any) -> dict:
    """One line per skip, and not again while the same session keeps skipping for the same reason."""
    try:
        seen_path = state_dir(env) / "skips.json"
        seen = read_json(seen_path, {}) or {}
        if seen.get(session or "-") != reason:
            seen.pop(session or "-", None)
            seen[session or "-"] = reason
            for old in list(seen)[:-200]:
                seen.pop(old, None)
            write_json(seen_path, seen)
            extra = " ".join(f"{k}={v}" for k, v in fields.items() if v not in (None, ""))
            log_line(env, f"skip reason={reason} session={(session or '-')[:8]}" + (f" {extra}" if extra else ""))
    except OSError:
        pass
    return skipped(reason)


def clear_skip(env: Mapping[str, str], session: str) -> None:
    try:
        seen_path = state_dir(env) / "skips.json"
        seen = read_json(seen_path, {}) or {}
        if seen.pop(session or "-", None) is not None:
            write_json(seen_path, seen)
    except OSError:
        pass


def skipped(reason: str) -> dict:
    return {"_hook_hub": {"status": "skipped", "reason": reason, "exit_code": 0}, "stdout": ""}


def succeeded(reason: str) -> dict:
    return {"_hook_hub": {"status": "succeeded", "reason": reason, "exit_code": 0}, "stdout": ""}


# --------------------------------------------------------------------------------------------------------------------
# gates
# --------------------------------------------------------------------------------------------------------------------

def load_config(env: Mapping[str, str]) -> dict | None:
    """The kill switch file. None (off) when missing, unreadable or not enabled."""
    data = read_json(config_path(env))
    if not isinstance(data, dict) or data.get("enabled") is not True:
        return None
    projects = data.get("projects")
    return {"projects": [str(p).strip().lower() for p in projects if str(p).strip()] if isinstance(projects, list) else []}


def project_enabled(config: dict, *names: str | None) -> bool:
    wanted = set(config["projects"])
    return "*" in wanted or any(n and n.lower() in wanted for n in names)


def in_quiet_hours(now: datetime | None = None) -> bool:
    hour = (now or datetime.now(TZ)).astimezone(TZ).hour
    return hour >= QUIET_START_H or hour < QUIET_END_H


def proc_stat_start(pid: int) -> str | None:
    """Field 22 of /proc/<pid>/stat (starttime), parsed after the last ')' as pjangler's panes.ts does."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="replace")
        return stat[stat.rindex(")") + 2:].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def proc_environ(pid: int) -> dict[str, str] | None:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    out: dict[str, str] = {}
    for item in raw.split(b"\0"):
        key, sep, val = item.partition(b"=")
        if sep:
            out[key.decode("utf-8", "replace")] = val.decode("utf-8", "replace")
    return out


def attended_session(env: Mapping[str, str]) -> str | None:
    """None when the hook comes from an attended interactive Claude pane; else the reason it does not."""
    try:
        pid = int(env.get("BB_HOOK_AGENT_PID", ""))
    except ValueError:
        return "no_agent_pid"
    live = proc_stat_start(pid)
    if live is None:
        return "agent_gone"
    hook_start = env.get("BB_HOOK_AGENT_START", "")
    if hook_start and hook_start != live:
        return "stale_agent"
    info = read_json(sessions_dir(env) / f"{pid}.json")
    if not isinstance(info, dict):
        return "no_session_file"
    if str(info.get("procStart", "")) != live:
        return "stale_session_file"
    if info.get("kind") != "interactive":
        return "not_interactive"
    # The agent's own environment is the truth; the handler env is only what bb-hook let through.
    own = proc_environ(pid)
    seen = dict(env) if own is None else {**dict(env), **own}
    if any(k.startswith("BMAD_LOOP_") for k in seen):
        return "bmad_loop"
    if "TMUX" in seen:
        return "tmux"
    pane = (own if own is not None else env).get("ZELLIJ_PANE_ID", "")
    if not pane:
        return "no_zellij_pane"
    return None


def reverse_lines(path: str, block: int = 1 << 20, limit: int = TRANSCRIPT_SCAN_LIMIT):
    with open(path, "rb") as fh:
        pos = fh.seek(0, 2)
        buf, read = b"", 0
        while pos > 0 and read < limit:
            step = min(block, pos)
            pos -= step
            fh.seek(pos)
            buf = fh.read(step) + buf
            read += step
            parts = buf.split(b"\n")
            buf = parts[0]
            for line in reversed(parts[1:]):
                if line:
                    yield line
        if pos == 0 and buf:
            yield buf


def last_user_prompt(transcript_path: str) -> tuple[str, str | None] | None:
    """(text, origin kind) of the newest real user prompt in a Claude transcript; None when there is none or it cannot be read."""
    try:
        for line in reverse_lines(transcript_path):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
                continue
            content = (entry.get("message") or {}).get("content")
            if isinstance(content, list):
                if all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                    continue
                content = "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")
            if not isinstance(content, str) or not content.strip():
                continue
            origin = entry.get("origin")
            return content, (origin.get("kind") if isinstance(origin, dict) else None)
    except OSError:
        return None
    return None


def machine_origin(text: str, kind: str | None) -> str | None:
    """Why a prompt was not typed by the operator; None when it was."""
    lowered = text.lower()
    if "[crank" in lowered:
        return "crank"
    if lowered.lstrip().startswith(MACHINE_PREFIXES):
        return "automated"
    if kind not in (None, "", "human"):
        return f"origin_{kind}"
    return None


# --------------------------------------------------------------------------------------------------------------------
# project -> PM -> voice
# --------------------------------------------------------------------------------------------------------------------

def flume_command(env: Mapping[str, str]) -> str | None:
    return env.get("SEAT_VOICE_FLUME") or shutil.which("flume", path=tool_path(env))


def tool_path(env: Mapping[str, str]) -> str:
    home = Path.home()
    return os.pathsep.join(dict.fromkeys([str(home / ".local/bin"), str(home / ".local/share/mise/shims"), "/usr/local/bin", "/usr/bin", "/bin",
                                          *[p for p in env.get("PATH", "").split(os.pathsep) if p]]))


def cached_pm(env: Mapping[str, str], cwd: str, now: float) -> dict | None:
    entry = (read_json(state_dir(env) / "pm-cache.json", {}) or {}).get(cwd)
    return entry if isinstance(entry, dict) and now - float(entry.get("at", 0)) < CACHE_TTL_S else None


def resolve_pm(env: Mapping[str, str], cwd: str, now: float | None = None) -> dict:
    """{"pm", "voice", "repo"} for the PM that owns cwd, or {"pm": None}; {"error": ...} when flume could not answer (never cached)."""
    now = time.time() if now is None else now
    hit = cached_pm(env, cwd, now)
    if hit is not None:
        return hit
    binary = flume_command(env)
    if not binary:
        return {"error": "flume_missing"}
    try:
        run = subprocess.run([binary, "identity", "voice", "project-pm", "--cwd", cwd, "--json"], capture_output=True, text=True,
                             timeout=FLUME_TIMEOUT_S, env={**os.environ, **env, "PATH": tool_path(env), "NO_COLOR": "1"})
        body = json.loads(run.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"error": "flume_failed"}
    if not isinstance(body, dict):
        return {"error": "flume_failed"}
    if body.get("ok") is True:
        project = body.get("project") if isinstance(body.get("project"), dict) else {}
        speaks = body.get("speaks") if isinstance(body.get("speaks"), dict) else {}
        entry = {"at": now, "pm": body.get("employee"), "voice": speaks.get("voice"), "repo": project.get("repo")}
    elif any(isinstance(b, dict) and b.get("code") == "no-project-pm" for b in body.get("blockers") or []):
        entry = {"at": now, "pm": None}
    else:
        return {"error": "flume_refused"}
    cache_path = state_dir(env) / "pm-cache.json"
    cache = read_json(cache_path, {}) or {}
    cache = {k: v for k, v in cache.items() if isinstance(v, dict) and now - float(v.get("at", 0)) < CACHE_TTL_S}
    cache[cwd] = entry
    try:
        write_json(cache_path, cache)
    except OSError:
        pass
    return entry


def pm_gate(config: dict, entry: dict) -> str | None:
    """The reason a resolved PM entry may not speak; None when it may."""
    if entry.get("error"):
        return str(entry["error"])
    if not entry.get("pm"):
        return "no_pm"
    if not project_enabled(config, entry.get("repo"), entry.get("pm"), str(entry["pm"]).removesuffix("-pm")):
        return "project_not_enabled"
    if not entry.get("voice"):
        return "no_voice"
    return None


# --------------------------------------------------------------------------------------------------------------------
# the handler
# --------------------------------------------------------------------------------------------------------------------

def default_spawn(argv: list[str], env: Mapping[str, str]) -> Any:
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True, close_fds=True, env=dict(env))


def speakable_text(text: str) -> str:
    """Drop what is useless read aloud (fenced code, URLs, link syntax); the summarizer does the rest."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > MAX_TEXT:
        text = text[: MAX_TEXT * 5 // 8] + "\n...\n" + text[-MAX_TEXT * 3 // 8:]
    return text


def prune_jobs(directory: Path, now: float) -> None:
    try:
        for item in directory.iterdir():
            if now - item.stat().st_mtime > 3600:
                item.unlink(missing_ok=True)
    except OSError:
        pass


def handle(raw: dict, payload: dict, env: Mapping[str, str] | None = None, now: datetime | None = None,
           spawn: Spawn = default_spawn) -> dict:
    env = os.environ if env is None else env
    session = str(payload.get("session_id") or "")
    cwd = str(payload.get("cwd") or "")
    config = load_config(env)
    if config is None:
        return log_skip(env, session, "disabled")
    text = str(payload.get("last_assistant_message") or "").strip()
    if not text:
        return log_skip(env, session, "empty_text")
    if SILENT.match(text):
        return log_skip(env, session, "silent_marker")
    why = attended_session(env)
    if why:
        return log_skip(env, session, why)
    if in_quiet_hours(now):
        return log_skip(env, session, "quiet_hours")
    transcript = str(payload.get("transcript_path") or "")
    prompt = last_user_prompt(transcript) if transcript else None
    if prompt is None:
        return log_skip(env, session, "no_prompt_in_transcript")
    machine = machine_origin(*prompt)
    if machine:
        return log_skip(env, session, f"machine_prompt_{machine}")
    if not cwd:
        return log_skip(env, session, "no_cwd")
    known = cached_pm(env, cwd, time.time())
    if known is not None:
        refusal = pm_gate(config, known)
        if refusal:
            return log_skip(env, session, refusal, pm=known.get("pm"), cwd=cwd)
    directory = state_dir(env) / "jobs"
    directory.mkdir(parents=True, exist_ok=True)
    prune_jobs(directory, time.time())
    token = uuid.uuid4().hex
    job = directory / f"{token}.json"
    write_json(job, {"token": token, "cwd": cwd, "session_id": session, "text": speakable_text(text), "queued_at": time.time()})
    try:
        spawn([sys.executable, str(Path(__file__).resolve()), "--worker", str(job)], {**env, "PATH": tool_path(env)})
    except OSError:
        job.unlink(missing_ok=True)
        return log_skip(env, session, "worker_spawn_failed")
    clear_skip(env, session)
    return succeeded("worker_started")


# --------------------------------------------------------------------------------------------------------------------
# the worker
# --------------------------------------------------------------------------------------------------------------------

def earshot_command(env: Mapping[str, str]) -> str | None:
    return env.get("SEAT_VOICE_EARSHOT") or shutil.which("earshot", path=tool_path(env))


def run_worker(job_path: str, env: Mapping[str, str] | None = None, sleep: Callable[[float], None] = time.sleep,
               now: datetime | None = None) -> str:
    env = os.environ if env is None else env
    path = Path(job_path)
    job = read_json(path)
    path.unlink(missing_ok=True)
    if not isinstance(job, dict) or not job.get("text"):
        return "bad_job"
    session, token = str(job.get("session_id", "")), str(job["token"])
    config = load_config(env)
    if config is None:
        log_skip(env, session, "disabled")
        return "disabled"
    entry = resolve_pm(env, str(job["cwd"]))
    refusal = pm_gate(config, entry)
    if refusal:
        log_skip(env, session, refusal, pm=entry.get("pm"), cwd=job["cwd"])
        return refusal
    pm, voice = str(entry["pm"]), str(entry["voice"])
    root = state_dir(env)
    pending = root / "pending" / f"{pm}.json"
    write_json(pending, {"token": token, "at": time.time()})
    sleep(float(env.get("SEAT_VOICE_DEBOUNCE_S", DEBOUNCE_S)))

    def newest() -> bool:
        current = read_json(pending, {}) or {}
        return current.get("token") == token

    if not newest():
        log_line(env, f"superseded pm={pm} session={session[:8]}")
        return "superseded"
    (root / "locks").mkdir(parents=True, exist_ok=True)
    with open(root / "locks" / f"{pm}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # another speak for this PM is in flight: wait, never overlap
        if not newest():
            log_line(env, f"superseded pm={pm} session={session[:8]} (while waiting for the lock)")
            return "superseded"
        if load_config(env) is None:
            log_skip(env, session, "disabled")
            return "disabled"
        if in_quiet_hours(now):
            log_skip(env, session, "quiet_hours")
            return "quiet_hours"
        try:
            pending.unlink()
        except OSError:
            pass
        binary = earshot_command(env)
        if not binary:
            log_line(env, f"failed pm={pm} voice={voice} reason=earshot_missing")
            return "earshot_missing"
        argv = [binary, "say", "--seat", "auto", "--summarize", "--voice", voice, "--slug", f"seat-{pm}", "-"]
        started = time.monotonic()
        try:
            run = subprocess.run(argv, input=str(job["text"]), capture_output=True, text=True, timeout=SAY_TIMEOUT_S,
                                 env={**os.environ, **env, "PATH": tool_path(env)})
            outcome, rc, tail = ("spoke" if run.returncode == 0 else "failed"), run.returncode, (run.stderr or "").strip()[-160:]
        except subprocess.TimeoutExpired:
            outcome, rc, tail = "failed", "timeout", ""
        except OSError as exc:
            outcome, rc, tail = "failed", type(exc).__name__, ""
        ms = int((time.monotonic() - started) * 1000)
        log_line(env, f"{outcome} pm={pm} voice={voice} rc={rc} ms={ms} chars={len(str(job['text']))} session={session[:8]}"
                 + (f" err={tail!r}" if outcome == "failed" and tail else ""))
        return outcome


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[1] == "--worker":
        try:
            run_worker(argv[2])
        except Exception as exc:  # a detached worker has no one to tell: leave the reason in the log
            log_line(os.environ, f"failed worker_exception={type(exc).__name__}")
        return 0
    print("usage: seat_voice.py --worker <job.json>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
