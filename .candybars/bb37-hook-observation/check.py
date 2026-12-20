#!/usr/bin/env python3
"""One bounded BB-37 observation pass. Runtime evidence stays private and append-only."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid

DESK = Path(__file__).resolve().parent
ROOT = DESK.parent.parent
RUNTIME = DESK / "runtime"
DIAGNOSTIC_RUNTIME = None
DIAGNOSTIC_ACTION = None
ATTEMPT_ACTIVE = False
ERROR_RECORDED = False
BOARD = "10d06f8d-c110-4ce5-beaa-0914534b090a"
WORKSPACE = "33god"
HANDLERS = ("codegraph-prompt", "code-review-graph-status", "code-review-graph-update",
            "claude-notify", "codex-turn-notify")
GRAPH = HANDLERS[:3]
TERMINAL = {"succeeded", "skipped", "failed", "timed_out", "interrupted"}
STATUSES = TERMINAL | {"received", "selected", "started"}
REASONS = {"handler_completed", "repository_not_indexed", "handler_binary_missing",
           "nonzero_exit", "timeout", "hub_restarted", "shutdown_grace_expired",
           "dependency_missing", "handler_disabled", "cli_not_enabled"}
FIXTURE_PREFIXES = ("bb37", "bb-37", "test-", "test_", "fixture", "synthetic", "pytest", "hook-hub-test")
FIXTURE_IDS = {"a73e366a-c2d6-44a5-834c-8e3fb82e0215", "e3029dbd-5998-4e59-9c44-289b85d31de6",
               "7d6f29fd-aa9c-4b3b-8043-46c97f847927", "28b4e3f4-fe7b-41ab-9cf1-ae8a2d12fc85",
               "54f3eee6-6222-4dd5-8c91-5f2dd9d8ae1a"}
SETTLE_S = 120
MAX_ROWS = 20000
MAX_SPAN_S = 3600
MAX_FILES = 1200
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_LEDGER_BYTES = 128 * 1024 * 1024
MAX_PENDING = 12000
UTC = timezone.utc
INV_COLUMNS = "rowid,invocation_id,cli,native,role,session_id,identity_kind,received_at,status"
RANGE_SQL = (f"SELECT {INV_COLUMNS} FROM invocations INDEXED BY invocation_recent "
             "WHERE received_at >= ? AND received_at < ? ORDER BY received_at LIMIT ?")


class Refusal(Exception):
    """Fixed reason codes only; external exception strings are never trusted."""


SAFE_ERRORS = set("""assignment_changed attempt_budget attempt_config_mismatch candidate_budget combined_budget
command_failed command_output_budget concurrent_ticket_change continuity_budget coverage_discontinuity
 desk_version_changed duplicate_label_identity empty_journal evidence_hold_absent file_budget handler_config_missing
handler_not_configured hold_binding_config_changed hold_comment_absent hold_comment_identity_changed
hold_owner_or_marker_changed hub_not_ready human_hold interpreter_version_changed invalid_exit invalid_identity
invalid_interval invalid_timestamp invalid_data diagnostic_unavailable missed_pass journal_identity_absent journal_missing label_ids_unavailable labels_unavailable
ledger_budget managed_board_refused native_automation_or_sidechain native_candidate_mismatch native_claude_origin_unknown
native_codex_origin_unknown native_origin_unknown native_prompt_clock native_prompt_not_transcript
native_prompt_receipt_join_missing native_terminal_clock other_lifecycle_label overlap_budget pending_budget
private_capture_budget project_route_mismatch protected_label provenance_budget provenance_changed px_refused
range_budget range_not_indexed regular_file_required release_intent_config_changed release_readback_guard_changed
release_readback_labels_changed release_reply_mismatch runtime_owner runtime_parent_symlink runtime_symlink
sample_chain_mismatch sample_sequence_gap sample_source_mismatch settling source_pin_changed stale_hold_comment
stale_status status_budget ticket_not_observable ticket_route_mismatch ticket_state_changed unknown_invocation_status
unknown_receipt_status utc_required waybill_clock waybill_directory_must_be_private_0700 waybill_format
waybill_graph_coverage_missing waybill_graph_not_success_or_legitimate_skip waybill_hook_join_missing
waybill_hook_mismatch waybill_must_be_private_0600 waybill_not_capture waybill_not_fresh waybill_proof_changed
waybill_provenance_unverified waybill_receipt_clock waybill_receipt_join_missing waybill_receipt_mismatch
waybill_span_source waybill_version_absent waybill_window window_invalid_new_window_required window_not_24h
witness_budget waybill_hookhub_unavailable waybill_transcript_unavailable
collector_active ticket_terminal_or_archived already_released""".split())
STOP_REASONS = {"human_hold", "ticket_state_changed", "protected_label", "assignment_changed",
                "ticket_terminal_or_archived", "already_released"}


def error_code(error):
    if isinstance(error, Refusal):
        code = str(error)
        return code if code in SAFE_ERRORS else "unknown_refusal"
    if isinstance(error, subprocess.TimeoutExpired):
        return "subprocess_timeout"
    if isinstance(error, sqlite3.Error):
        return "sqlite_error"
    if isinstance(error, OSError):
        return "os_error"
    if isinstance(error, (ValueError, KeyError, TypeError)):
        return "invalid_data"
    return "unexpected_error"


def diagnostic_folder(runtime):
    return runtime.parent / ".bb37-diagnostics" / digest(str(runtime))


def diagnostic_read(runtime):
    folder = diagnostic_folder(runtime)
    for directory in (folder.parent, folder):
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and
                info.st_mode & 0o077 == 0 and not directory.is_symlink(), "invalid_data")
    require(all(not p.is_symlink() for p in folder.parents), "invalid_data")
    path = folder / "counts.json"
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
            info.st_mode & 0o077 == 0 and info.st_nlink == 1 and info.st_size <= 65536, "invalid_data")
    try:
        counts = read_json(path)
    except (ValueError, OSError):
        raise Refusal("invalid_data") from None
    allowed = SAFE_ERRORS | {"unknown_refusal", "subprocess_timeout", "sqlite_error", "os_error",
                             "unexpected_error", "run_failed"}
    require(isinstance(counts, dict) and "run_failed" in counts and
            all(k in allowed and type(v) is int and 0 <= v <= 1000000000
                for k, v in counts.items()), "invalid_data")
    return counts


def diagnostic_initialize(runtime):
    folder = diagnostic_folder(runtime)
    private_dir(folder.parent)
    private_dir(folder)
    immutable(folder / "counts.json", {"run_failed": 0})


def attempt_path(runtime):
    return runtime.parent / (".bb37-attempt-" + digest(str(runtime)))


def attempt_start(runtime):
    # A marker outside the counter directory survives lock/write failures.
    # It is created before any guard or source read and cleared only after
    # a fully completed pass or a durably recorded stopped/failed pass.
    path = attempt_path(runtime)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(b"inflight\n")
        out.flush()
        os.fsync(out.fileno())
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def attempt_finish(runtime):
    path = attempt_path(runtime)
    path.unlink()
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def diagnostic(runtime, error, *, failed_run=False, missed_pass=False):
    """Never invent a healthy store or expose arbitrary exception text."""
    code = error_code(error)
    print(json.dumps({"collector_error": code}), file=sys.stderr, flush=True)
    try:
        folder = diagnostic_folder(runtime)
        diagnostic_read(runtime)
        lock = os.open(folder / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = folder / "counts.json"
            counts = diagnostic_read(runtime)
            counts[code] = min(counts.get(code, 0) + 1, 1000000000)
            if failed_run:
                counts["run_failed"] = min(counts["run_failed"] + 1, 1000000000)
            if missed_pass:
                counts["missed_pass"] = min(counts.get("missed_pass", 0) + 1, 1000000000)
            tmp = folder / ("." + uuid.uuid4().hex)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(canonical(counts) + b"\n")
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp, path)
                dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            finally:
                if tmp.exists():
                    tmp.unlink()
        finally:
            os.close(lock)
        return code, True
    except Exception:
        print(json.dumps({"collector_error": "diagnostic_unavailable"}), file=sys.stderr, flush=True)
        return code, False


def require(condition, code):
    if not condition:
        raise Refusal(code)


def iso(value):
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def stamp(value):
    require(isinstance(value, str) and len(value) <= 40, "invalid_timestamp")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(result.utcoffset() == timedelta(0), "utc_required")
    return result


def now():
    return datetime.now(UTC)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else canonical(value)).hexdigest()


def identity(value):
    require(value is None or isinstance(value, str), "invalid_identity")
    return digest(value or "")


def read_json(path):
    require(path.is_file() and not path.is_symlink(), "regular_file_required")
    require(path.stat().st_size <= MAX_FILE_BYTES, "file_budget")
    return json.loads(path.read_bytes())


def private_dir(path):
    require(not path.is_symlink(), "runtime_symlink")
    require(all(not parent.is_symlink() for parent in path.parents), "runtime_parent_symlink")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    require(not path.is_symlink() and path.is_dir(), "runtime_symlink")
    require(path.stat().st_uid == os.getuid(), "runtime_owner")
    path.chmod(0o700)


def collection_budget(folder, *, add_files=0, add_bytes=0):
    files = list(folder.glob("*.json"))
    require(len(files) + add_files <= MAX_FILES and
            sum(p.stat().st_size for p in files) + add_bytes <= MAX_LEDGER_BYTES, "ledger_budget")


def immutable(path, value):
    data = canonical(value) + b"\n"
    require(len(data) <= MAX_FILE_BYTES, "file_budget")
    # Live callers hold desk_lock: reserve exact encoded bytes, newline included,
    # before creating a file. A refused append must leave the ledger readable.
    collection_budget(path.parent, add_files=1, add_bytes=len(data))
    private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


@contextmanager
def desk_lock(runtime):
    private_dir(runtime)
    fd = os.open(runtime / "desk.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal("collector_active") from None
        try:
            yield
        except Exception as error:
            # All diagnostics and attempt transitions share the readiness/release
            # lock. A duplicate or a failure before lock ownership writes nothing.
            global ERROR_RECORDED, ATTEMPT_ACTIVE
            _, stored = diagnostic(runtime, error, failed_run=DIAGNOSTIC_ACTION == "run")
            ERROR_RECORDED = True
            if stored and ATTEMPT_ACTIVE:
                try:
                    attempt_finish(runtime)
                    ATTEMPT_ACTIVE = False
                except OSError:
                    print(json.dumps({"collector_error": "diagnostic_unavailable"}), file=sys.stderr, flush=True)
            raise
    finally:
        os.close(fd)


def command(argv, *, cwd=ROOT, timeout=15, env=None):
    # Output can contain prompts even from Waybill list/public captures. Never echo it.
    with __import__("tempfile").TemporaryFile() as output:
        child = subprocess.Popen(argv, cwd=cwd, env=env, stdout=output, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            raise
        require(child.returncode == 0, "command_failed")
        require(output.tell() <= MAX_FILE_BYTES, "command_output_budget")
        output.seek(0)
        return output.read()


def route(root=ROOT):
    project = read_json(root / ".project.json")
    p = project.get("ticket_provider", {})
    require((p.get("type"), p.get("workspace"), p.get("identifier"), p.get("board_id")) ==
            ("plane", WORKSPACE, "BB", BOARD), "project_route_mismatch")
    require(project.get("execution", {}).get("mode", "legacy") == "legacy", "managed_board_refused")
    return digest(p)


class Px:
    def __init__(self, executable=None, root=ROOT):
        self.executable = executable or str(Path.home() / ".local/bin/px")
        self.root = root

    def call(self, *args):
        route(self.root)
        reply = json.loads(command([self.executable, "--workspace", WORKSPACE, "--board", BOARD,
                                    *args, "--json"], cwd=self.root, timeout=15))
        require(reply.get("ok") is True, "px_refused")
        return reply

    def show(self):
        value = self.call("show", "BB-37").get("ticket")
        require(isinstance(value, dict) and value.get("ref") == "BB-37" and
                value.get("project") == BOARD and value.get("sequence_id") == 37, "ticket_route_mismatch")
        return value


def human(ticket):
    names = ticket.get("label_names")
    require(isinstance(names, list) and all(isinstance(n, str) for n in names), "labels_unavailable")
    return "lifecycle:human" in names


def hold_text(config):
    return "BB37_OBSERVATION_HOLD " + digest(config)


def hold_comment(ticket, config):
    comments = ticket.get("comments")
    require(isinstance(comments, list) and comments, "hold_comment_absent")
    latest = max(comments, key=lambda c: (stamp(c["created_at"]), c.get("id", "")))
    text = latest.get("text")
    require(isinstance(text, str), "hold_owner_or_marker_changed")
    # Pilot's single leading native stamp only. No arbitrary tag/HTML stripping,
    # substring match, trailing whitespace or appended hold can authorize a write.
    body = re.sub(r"\A\[px-agent:hermes(?::[A-Za-z0-9_.-]{1,48})?\] ", "", text, count=1)
    require(body == hold_text(config) and latest.get("actor_id") == config["hold_actor"]
            and isinstance(latest.get("id"), str) and latest["id"], "hold_owner_or_marker_changed")
    require(stamp(latest["created_at"]) >= stamp(config["start"]), "stale_hold_comment")
    return {k: latest.get(k) for k in ("id", "actor_id", "text", "created_at", "comment_html")}


def eligible(ticket, config, *, blocked=True):
    require(ticket.get("ref") == "BB-37" and ticket.get("project") == BOARD
            and ticket.get("sequence_id") == 37 and ticket.get("id"), "ticket_route_mismatch")
    names = set(ticket.get("label_names", []))
    require(not human(ticket), "human_hold")
    require(ticket.get("state_name") == "In Progress" and ticket.get("state_group") == "started"
            and not ticket.get("completed_at") and not ticket.get("archived_at")
            and not ticket.get("deleted_at") and ticket.get("is_draft") is False, "ticket_state_changed")
    require("lifecycle:triaged" in names and ("lifecycle:blocked" in names) == blocked, "evidence_hold_absent")
    require(not (names & {"lifecycle:needs-input", "lifecycle:review", "agent:failed", "agentfailed",
                          "lifecycle:agentfailed", "lifecycle:agent-failed"}), "protected_label")
    # Unknown lifecycle labels may be another hold, not ours to interpret.
    require(not any(n.startswith("lifecycle:") and n not in {"lifecycle:triaged", "lifecycle:blocked"}
                    for n in names), "other_lifecycle_label")
    require(ticket.get("assignees") == [], "assignment_changed")
    return hold_comment(ticket, config)


@contextmanager
def source_db(path):
    require(path.is_file(), "journal_missing")
    db = sqlite3.connect("file:" + urllib.parse.quote(str(path.resolve())) + "?mode=ro", uri=True, timeout=2)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        deadline = time.monotonic() + 12
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def pin(db, db_path, *, status=None, root=ROOT):
    if status is None:
        with urllib.request.urlopen("http://127.0.0.1:8685/v1/hooks/status", timeout=5) as response:
            body = response.read(2 * 1024 * 1024 + 1)
        require(len(body) <= 2 * 1024 * 1024, "status_budget")
        status = json.loads(body)
    hub = status.get("hub", {})
    require(hub.get("state") == "running" and not any(hub.get(k) for k in
            ("registry_error", "journal_error", "transport_error")), "hub_not_ready")
    require(abs((now() - stamp(status["generated_at"])).total_seconds()) <= 60, "stale_status")
    handlers = [h for h in status["handlers"] if h.get("id") in HANDLERS]
    require({h["id"] for h in handlers} == set(HANDLERS) and len(handlers) == 5, "handler_config_missing")
    require(all(h.get("enabled") and h.get("state") == "configured" and
                not h.get("missing_commands") for h in handlers), "handler_not_configured")
    paths = [root / "services/hook-hub" / n for n in
             ("hub.py", "receipts.py", "concerns.py", "dependencies.py", "handlers.toml")]
    paths += [root / "services/agent-hooks/hooks.master.json"]
    paths += [Path(p) for p in hub["registry"]]
    hashes = {str(p.resolve()): digest(p.read_bytes()) for p in paths}
    stat = db_path.stat()
    hub_id = db.execute("SELECT value FROM observation_metadata WHERE key='hub_id'").fetchone()
    require(hub_id is not None, "journal_identity_absent")
    return {"journal": digest([str(db_path.resolve()), stat.st_dev, stat.st_ino, hub_id[0]]),
            "schema": db.execute("PRAGMA user_version").fetchone()[0],
            "source_files": digest(hashes), "handlers": digest(handlers),
            "service_started_at": hub["started_at"], "pid": hub["pid"],
            "route": route(root)}


def initialize(runtime, db_path, hold_actor, *, source_pin=None, start=None):
    uuid.UUID(hold_actor)
    live_source = source_pin is None
    if live_source:
        ticket = Px().show()
        require(not human(ticket) and ticket.get("state_name") == "In Progress"
                and ticket.get("state_group") == "started" and ticket.get("assignees") == []
                and not set(ticket["label_names"]) & {"lifecycle:needs-input", "lifecycle:review", "agent:failed"},
                "ticket_not_observable")
    with source_db(db_path) as db:
        high = db.execute("SELECT rowid,invocation_id FROM invocations ORDER BY rowid DESC LIMIT 1").fetchone()
        require(high is not None, "empty_journal")
        source_pin = source_pin or pin(db, db_path)
        # Start AFTER the read snapshot's anchor, never backdate a new acceptance window.
        start = start or now()
        config = {"version": 1, "start": iso(start), "end": iso(start + timedelta(hours=24)),
                  "source": source_pin, "journal_path": str(db_path.resolve()), "hold_actor": hold_actor,
                  "anchor": high[0], "anchor_id": identity(high[1]),
                  "desk_code": code_hash(), "python": sys.version.split()[0],
                  "sqlite": sqlite3.sqlite_version, "settle_s": SETTLE_S,
                  "provenance_policy": "waybill-native-turn-exact-receipt-joins-v2"}
    immutable(runtime / "config.json", config)
    diagnostic_initialize(runtime)
    return config


def code_hash():
    return digest(Path(__file__).read_bytes())


def config_at(runtime):
    config = read_json(runtime / "config.json")
    require(config.get("version") == 1 and config.get("desk_code") == code_hash(), "desk_version_changed")
    require(config.get("python") == sys.version.split()[0] and config.get("sqlite") == sqlite3.sqlite_version,
            "interpreter_version_changed")
    require(stamp(config["end"]) - stamp(config["start"]) == timedelta(hours=24), "window_not_24h")
    return config


def load_samples(runtime, config):
    folder = runtime / "samples"
    collection_budget(folder)
    files = sorted(folder.glob("*.json")) if folder.exists() else []
    result, previous = [], digest(config)
    for number, path in enumerate(files, 1):
        require(path.name == f"{number:06d}.json", "sample_sequence_gap")
        sample = read_json(path)
        require(sample.get("previous") == previous and sample.get("config") == digest(config), "sample_chain_mismatch")
        require(sample.get("source") == config["source"], "sample_source_mismatch")
        previous = digest(sample)
        result.append(sample)
    return result


def view(config, samples):
    value = {"watermark": config["start"], "anchor": config["anchor"], "anchor_id": config["anchor_id"],
             "pending": [], "rows": {}, "invalid": []}
    for sample in samples:
        require(sample["lo"] == value["watermark"], "coverage_discontinuity")
        require(sample["hi"] >= sample["lo"] and sample["hi"] <= config["end"], "invalid_interval")
        value.update({k: sample[k] for k in ("anchor", "anchor_id")})
        # Delta samples omit an unchanged pending set; old full samples still load.
        if "pending" in sample:
            value["pending"] = sample["pending"]
        if "pending_delta" in sample:
            items = {(p["rowid"], p["invocation"]): p for p in value["pending"]}
            for key in sample["pending_delta"]["removed"]:
                if isinstance(key, list):
                    items.pop(tuple(key), None)
                else:  # compatibility with the unactivated initial candidate
                    items = {k: p for k, p in items.items() if k[0] != key}
            for item in sample["pending_delta"]["upsert"]:
                items[(item["rowid"], item["invocation"])] = item
            value["pending"] = sorted(items.values(), key=lambda p: (p["rowid"], p["invocation"]))
        value["watermark"] = sample["hi"]
        value["invalid"].extend(sample["invalid"])
        for row in sample["rows"]:
            key = (row["invocation"], row["handler"])
            old = value["rows"].get(key)
            if old and old["status"] in TERMINAL and digest(row) != digest(old):
                value["invalid"].append("terminal_receipt_changed")
            value["rows"][key] = row
    return value


def fixture(inv):
    sid = (inv["session_id"] or "").lower()
    return inv["invocation_id"] in FIXTURE_IDS or sid.startswith(FIXTURE_PREFIXES)


def safe_row(inv, execution):
    reason = execution["reason"] or ""
    status = execution["status"]
    require(status in STATUSES, "unknown_receipt_status")
    result = {"rowid": inv["rowid"], "invocation": identity(inv["invocation_id"]),
              "session": identity(inv["session_id"]), "handler": execution["handler_id"],
              "cli": inv["cli"] if inv["cli"] in {"claude", "codex"} else "other",
              "native": inv["native"] if inv["native"] in
              {"UserPromptSubmit", "SessionStart", "PostToolUse", "Notification", "PermissionRequest", "Stop"} else "other",
              "identity_kind": inv["identity_kind"] if inv["identity_kind"] in
              {"generated", "provided", "native_event", "tool_call"} else "other",
              "received_at": iso(stamp(inv["received_at"])), "status": status,
              "reason": reason if reason in REASONS or not reason else "unknown",
              "reason_digest": digest(reason), "finished_at": execution["finished_at"],
              "wrapper_exit": execution["exit_code"], "fixture": fixture(inv)}
    if result["finished_at"]:
        result["finished_at"] = iso(stamp(result["finished_at"]))
    require(result["wrapper_exit"] is None or type(result["wrapper_exit"]) is int, "invalid_exit")
    return result


def sample_once(runtime, config, *, at=None, source_pin=None):
    samples = load_samples(runtime, config)
    state = view(config, samples)
    require(not state["invalid"], "window_invalid_new_window_required")
    at = at or now()
    lo = stamp(state["watermark"])
    hi = min(stamp(config["end"]), at - timedelta(seconds=SETTLE_S), lo + timedelta(seconds=MAX_SPAN_S))
    require(hi >= lo, "settling")
    path = Path(config["journal_path"])
    invalid, observed, pending = [], {}, []
    require(len(state["pending"]) <= MAX_PENDING, "pending_budget")
    with source_db(path) as db:
        current_pin = source_pin or pin(db, path)
        require(current_pin == config["source"], "source_pin_changed")
        high = db.execute("SELECT rowid,invocation_id FROM invocations ORDER BY rowid DESC LIMIT 1").fetchone()
        require(high is not None, "empty_journal")
        if high[0] < state["anchor"]:
            invalid.append("journal_rowid_regressed")
        old_anchor = db.execute("SELECT invocation_id FROM invocations WHERE rowid=?", (state["anchor"],)).fetchone()
        if old_anchor and identity(old_anchor[0]) != state["anchor_id"]:
            invalid.append("journal_rowid_reused")
        # This is the main indexed received_at range. The auxiliary integer-PK walk
        # proves no unsampled row was pruned, and catches late inserts behind lo.
        plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + RANGE_SQL, (iso(lo), iso(hi), MAX_ROWS + 1)))
        require("invocation_recent" in plan and "SEARCH" in plan, "range_not_indexed")
        rows = db.execute(RANGE_SQL, (iso(lo), iso(hi), MAX_ROWS + 1)).fetchall()
        require(len(rows) <= MAX_ROWS, "range_budget")
        fresh = db.execute(f"SELECT {INV_COLUMNS} FROM invocations WHERE rowid>? AND rowid<=? ORDER BY rowid LIMIT ?",
                           (state["anchor"], high[0], MAX_ROWS + 1)).fetchall()
        require(len(fresh) <= MAX_ROWS, "continuity_budget")
        if high[0] - state["anchor"] != len(fresh):
            invalid.append("retention_gap")
        for r in rows + fresh:
            observed[r["rowid"]] = r
        for item in state["pending"]:
            inv = db.execute(f"SELECT {INV_COLUMNS} FROM invocations WHERE rowid=?", (item["rowid"],)).fetchone()
            if inv is None or identity(inv["invocation_id"]) != item["invocation"]:
                invalid.append("pending_pruned_or_reused")
                pending.append(item)
            else:
                observed[inv["rowid"]] = inv
        # Revisit a short settled overlap as well as every unresolved invocation,
        # including unrelated handlers whose selection has not finished yet.
        overlap_lo = max(stamp(config["start"]), lo - timedelta(minutes=10))
        overlap = db.execute(RANGE_SQL, (iso(overlap_lo), iso(lo), MAX_ROWS + 1)).fetchall()
        require(len(overlap) <= MAX_ROWS, "overlap_budget")
        for inv in overlap:
            observed[inv["rowid"]] = inv
        require(len(observed) <= MAX_ROWS, "combined_budget")
        safe = []
        for inv in observed.values():
            received = stamp(inv["received_at"])
            require(inv["status"] in STATUSES, "unknown_invocation_status")
            if received < stamp(config["start"]):
                continue
            if received >= hi or inv["status"] not in TERMINAL:
                pending.append({"rowid": inv["rowid"], "invocation": identity(inv["invocation_id"]),
                                "session": identity(inv["session_id"]), "received_at": iso(received),
                                "cli": inv["cli"] if inv["cli"] in {"claude", "codex"} else "other",
                                "native": inv["native"] if inv["native"] in
                                {"UserPromptSubmit", "SessionStart", "PostToolUse", "Notification", "PermissionRequest", "Stop"} else "other",
                                "status": inv["status"], "fixture": fixture(inv)})
            executions = db.execute("SELECT handler_id,status,reason,finished_at,exit_code FROM executions "
                                    "WHERE invocation_id=?", (inv["invocation_id"],)).fetchall()
            for execution in executions:
                if execution["handler_id"] in HANDLERS and received < stamp(config["end"]):
                    row = safe_row(inv, execution)
                    old = state["rows"].get((row["invocation"], row["handler"]))
                    # Compare persistence bytes, not Python equality (0 == False).
                    # Changed terminal rows MUST survive into view's invalidation.
                    if old is None or digest(row) != digest(old):
                        safe.append(row)
                if execution["status"] not in TERMINAL and received < hi and inv["status"] in TERMINAL:
                    invalid.append("inconsistent_terminal_invocation")
        # Out-of-window future traffic need not be revisited after the whole window
        # is sampled. Pending in-window work is retained until its true terminal.
        if hi == stamp(config["end"]):
            pending = [p for p in pending if p["rowid"] not in observed or
                       identity(observed[p["rowid"]]["invocation_id"]) != p["invocation"] or
                       stamp(observed[p["rowid"]]["received_at"]) < hi]
    pending = sorted(pending, key=lambda p: (p["rowid"], p["invocation"]))
    require(len(pending) <= MAX_PENDING, "pending_budget")
    pending_changed = digest(pending) != digest(state["pending"])
    # Still performed the indexed range/overlap, continuity and pending revisits.
    # No append is needed merely to repeat the same settled observation.
    if (hi == lo and high[0] == state["anchor"] and identity(high[1]) == state["anchor_id"]
            and not safe and not invalid and not pending_changed):
        return None
    sample = {"config": digest(config), "previous": digest(samples[-1]) if samples else digest(config),
              "lo": iso(lo), "hi": iso(hi), "sampled_at": iso(at), "source": current_pin,
              "anchor": high[0], "anchor_id": identity(high[1]),
              "rows": sorted(safe, key=lambda r: (r["rowid"], r["handler"])),
              "invalid": sorted(set(invalid)), "range_index": "invocation_recent",
              "provenance": "receipt_metadata_only_not_assumed_natural"}
    if pending_changed:
        before = {(p["rowid"], p["invocation"]): p for p in state["pending"]}
        after = {(p["rowid"], p["invocation"]): p for p in pending}
        sample["pending_delta"] = {
            "removed": [list(key) for key in sorted(before.keys() - after.keys())],
            "upsert": [p for p in pending if (p["rowid"], p["invocation"]) not in before or
                       digest(p) != digest(before[(p["rowid"], p["invocation"])])],
        }
    immutable(runtime / "samples" / f"{len(samples)+1:06d}.json", sample)
    return sample


def capture_header(value, config, at):
    require(value.get("format") == "33god.waybill" and value.get("version") == 1, "waybill_format")
    recorder = value.get("recorder", {})
    require(recorder.get("name") == "waybill" and recorder.get("mode") == "capture", "waybill_not_capture")
    require(isinstance(recorder.get("version"), str) and 0 < len(recorder["version"]) <= 64,
            "waybill_version_absent")
    recorded = stamp(value["recorded_at"])
    require(timedelta(0) <= at - recorded <= timedelta(hours=1), "waybill_not_fresh")
    t0, t_end = stamp(value["clock"]["t0"]), stamp(value["clock"]["t_end"])
    require(stamp(config["start"]) <= t0 <= t_end <= recorded + timedelta(seconds=5), "waybill_clock")
    require(t0 < stamp(config["end"]) and recorded >= stamp(config["start"]), "waybill_window")
    for name in ("hookhub", "transcript"):
        sources = [s for s in value["sources"] if s.get("id") == name]
        require(len(sources) == 1 and sources[0].get("status") == "ok" and
                sources[0].get("error") is None, "waybill_" + name + "_unavailable")
    return recorded, t0, t_end


def joined_row(span, value, state):
    require(span.get("component") == "hook-hub" and "hookhub" in span.get("evidence", []), "waybill_span_source")
    attrs, refs = span["attrs"], span["refs"]
    row = state["rows"].get((identity(refs.get("invocation_id")), span["name"]))
    require(row is not None, "waybill_receipt_join_missing")
    if row is None:
        raise Refusal("waybill_receipt_join_missing")
    require(row["session"] == identity(value["origin"].get("session_id")) and
            row["cli"] == value["origin"].get("cli") and not row["fixture"], "waybill_receipt_join_missing")
    require(refs.get("handler_id") == row["handler"] and attrs.get("receipt_status") == row["status"]
            and attrs.get("finished_at") == row["finished_at"] and attrs.get("exit_code") == row["wrapper_exit"]
            and attrs.get("selected_at") is not None, "waybill_receipt_mismatch")
    hooks = [h for h in value["spans"] if h.get("kind") == "hook" and h.get("component") == "hook-hub"
             and "hookhub" in h.get("evidence", []) and h.get("refs", {}).get("invocation_id") == refs["invocation_id"]]
    require(len(hooks) == 1, "waybill_hook_join_missing")
    hook = hooks[0]["attrs"]
    require(hook.get("native") == row["native"] and hook.get("cli") == row["cli"] and
            hook.get("at") == row["received_at"] and not hook.get("synthetic"), "waybill_hook_mismatch")
    return row


def native_provenance(value, config, state, at):
    recorded, t0, t_end = capture_header(value, config, at)
    origin = value["origin"]
    session, cli = origin.get("session_id"), origin.get("cli")
    require(isinstance(session, str) and 0 < len(session) <= 256 and
            not session.lower().startswith(FIXTURE_PREFIXES) and cli in {"claude", "codex"}, "native_origin_unknown")
    prompts = [s for s in value["spans"] if s.get("kind") == "prompt"]
    require(len(prompts) == 1 and "transcript" in prompts[0].get("evidence", []), "native_prompt_not_transcript")
    prompt = prompts[0]
    attrs = prompt["attrs"]
    require(not any(attrs.get(k) for k in ("subagent", "agent_id", "isSidechain", "sidechain", "automation")),
            "native_automation_or_sidechain")
    if cli == "claude":
        require(prompt.get("component") == "ext:claude-code" and
                all(attrs.get(k) == v for k, v in {"promptSource": "typed", "turnOrigin": "human",
                    "entrypoint": "cli", "surface": "claude-code"}.items()), "native_claude_origin_unknown")
        basis = "waybill_claude_typed_human_transcript"
    else:
        require(prompt.get("component") == "ext:codex-cli" and attrs.get("surface") == "codex-cli"
                and attrs.get("turn_trigger") == "user" and type(attrs.get("user_message_t")) in (int, float),
                "native_codex_origin_unknown")
        basis = "waybill_codex_user_rollout"
    offset = prompt.get("t0")
    require(type(offset) in (int, float) and 0 <= offset <= (t_end - t0).total_seconds() * 1000,
            "native_prompt_clock")
    prompt_at = t0 + timedelta(milliseconds=offset)
    if cli == "codex":
        require(abs(attrs["user_message_t"] - prompt_at.timestamp() * 1000) <= 5000, "native_prompt_clock")
    prompt_iid = identity(prompt.get("refs", {}).get("invocation_id"))
    rows = []
    for span in value["spans"]:
        if span.get("kind") != "handler" or span.get("name") not in HANDLERS:
            continue
        # Nonterminal work can be recaptured later; never pin a mutable pending
        # row into durable natural provenance.
        if span.get("attrs", {}).get("receipt_status") not in TERMINAL:
            continue
        row = joined_row(span, value, state)
        require(row["finished_at"] and stamp(row["received_at"]) <= stamp(row["finished_at"]) <= recorded,
                "native_terminal_clock")
        received = stamp(row["received_at"])
        # SessionStart may precede this exact typed turn by Waybill's 30s pre-roll.
        if not (max(stamp(config["start"]), t0 - timedelta(seconds=30)) <= received <=
                min(t_end, stamp(config["end"]) - timedelta(milliseconds=1))):
            continue
        rows.append(row)
    prompt_rows = [r for r in rows if r["invocation"] == prompt_iid and r["handler"] == "codegraph-prompt"
                   and r["native"] == "UserPromptSubmit"]
    require(len(prompt_rows) == 1 and abs((stamp(prompt_rows[0]["received_at"]) - prompt_at).total_seconds()) <= 5,
            "native_prompt_receipt_join_missing")
    return {"config": digest(config), "session": identity(session), "cli": cli, "basis": basis,
            "start": iso(max(stamp(config["start"]), t0 - timedelta(seconds=30))),
            "end": iso(min(t_end, stamp(config["end"]))), "recorded_at": iso(recorded),
            "raw_sha256": digest(canonical(value)),
            "rows": sorted([[r["invocation"], r["handler"]] for r in rows])}


def attestations(runtime, config):
    """Derive durable exact native-turn provenance; no operator assertions."""
    paths = list((runtime / "provenance").glob("*.json"))
    require(len(paths) <= MAX_FILES, "provenance_budget")
    result = []
    state = view(config, load_samples(runtime, config))
    for path in paths:
        proof = read_json(path)
        raw = read_json(runtime / "waybills" / f"{proof['raw_sha256']}.waybill.json")
        # Natural origin remains durable; freshness is independently required for
        # the graph witness. Never extend one verified turn to the entire session.
        check = native_provenance(raw, config, state, stamp(raw["recorded_at"]))
        require(proof == check, "provenance_changed")
        result.append(proof)
    return result


NATIVE_HANDLER = {
    "codegraph-prompt": {("claude", "UserPromptSubmit"), ("codex", "UserPromptSubmit")},
    "code-review-graph-status": {("claude", "SessionStart"), ("codex", "SessionStart")},
    "code-review-graph-update": {("claude", "PostToolUse"), ("codex", "PostToolUse")},
    "claude-notify": {("claude", "Notification"), ("claude", "PermissionRequest"),
                      ("codex", "Notification"), ("codex", "PermissionRequest")},
    "codex-turn-notify": {("codex", "Stop")},
}


def natural(row, provenance):
    return (not row["fixture"] and (row["cli"], row["native"]) in NATIVE_HANDLER[row["handler"]] and
            any(p["session"] == row["session"] and p["cli"] == row["cli"] and
                [row["invocation"], row["handler"]] in p["rows"] for p in provenance))


def validate_waybill(value, config, state, provenance, at):
    recorded, t0, t_end = capture_header(value, config, at)
    spans = [s for s in value["spans"] if s.get("kind") == "handler" and s.get("name") in GRAPH]
    require({s["name"] for s in spans} == set(GRAPH), "waybill_graph_coverage_missing")
    evidence = []
    for span in spans:
        row = joined_row(span, value, state)
        require(natural(row, provenance), "waybill_provenance_unverified")
        require(row["finished_at"] and stamp(row["finished_at"]) <= recorded and
                t0 - timedelta(seconds=30) <= stamp(row["received_at"]) <= t_end, "waybill_receipt_clock")
        ok = (row["status"], row["reason"], span.get("status"), span.get("reason"))
        require(ok in {("succeeded", "handler_completed", "ok", "handler_completed"),
                       ("skipped", "repository_not_indexed", "skipped", "repository_not_indexed")},
                "waybill_graph_not_success_or_legitimate_skip")
        evidence.append({"invocation": row["invocation"], "handler": row["handler"],
                         "status": row["status"], "reason": row["reason"], "finished_at": row["finished_at"]})
    return {"config": digest(config), "recorded_at": iso(recorded), "clock": {"t0": iso(t0), "t_end": iso(t_end)},
            "raw_sha256": digest(canonical(value)), "waybill_version": value["recorder"]["version"],
            "graph": evidence, "provenance": "native_transcript_exact_receipt_joins"}


def import_waybill(runtime, config, path):
    require(path.stat().st_mode & 0o077 == 0 and path.stat().st_uid == os.getuid(), "waybill_must_be_private_0600")
    require(path.parent.stat().st_mode & 0o077 == 0, "waybill_directory_must_be_private_0700")
    value = read_json(path)
    state = view(config, load_samples(runtime, config))
    provenance = native_provenance(value, config, state, now())
    raw = runtime / "waybills" / f"{provenance['raw_sha256']}.waybill.json"
    if not raw.exists():
        immutable(raw, value)
    proof = runtime / "provenance" / f"{digest(provenance)}.json"
    if not proof.exists():
        immutable(proof, provenance)
    # A valid typed/rollout turn can prove some handlers without being a graph
    # witness (e.g. a Codex Stop). Keep that provenance even if graph is absent.
    result = validate_waybill(value, config, state, [provenance], now())
    witness = runtime / "witnesses" / f"{digest(result)}.json"
    if not witness.exists():
        immutable(witness, result)
    return result


def capture_candidate(runtime, config, px=None):
    private_dir(runtime / "waybills")
    state = view(config, load_samples(runtime, config))
    provenance = attestations(runtime, config)
    readiness = report(runtime, config)
    needed = {h for h in HANDLERS if not any(natural(r, provenance) and r["status"] in TERMINAL
                                           for r in state["rows"].values() if r["handler"] == h)}
    graph_phase = (not needed and not readiness["gates"]["fresh_joined_graph_waybill"] and
                   all(value for key, value in readiness["gates"].items()
                       if key != "fresh_joined_graph_waybill"))
    if not needed and not graph_phase:
        return {"attempted": 0, "graph_witness": False, "outcomes": []}
    env = {k: v for k, v in os.environ.items() if not k.startswith("WAYBILL_")}
    exe = str(Path.home() / ".local/bin/waybill")
    candidates = []
    for cli in ("claude", "codex"):
        found = json.loads(command([exe, "list", "--cli", cli, "--limit", "12", "--json"], env=env, timeout=8))
        require(isinstance(found, list) and len(found) <= 12, "candidate_budget")
        candidates.extend(c for c in found if c.get("turn_source") == "transcript" and c.get("cli") == cli)
    state = view(config, load_samples(runtime, config))
    # List is recent-only. Recover only already sampled prompt identities by
    # integer PK so an earlier in-window turn cannot disappear behind new load.
    with source_db(Path(config["journal_path"])) as db:
        for row in state["rows"].values():
            if row["handler"] != "codegraph-prompt" or row["fixture"]:
                continue
            inv = db.execute(f"SELECT {INV_COLUMNS} FROM invocations WHERE rowid=?", (row["rowid"],)).fetchone()
            if inv and identity(inv["invocation_id"]) == row["invocation"]:
                candidates.append(dict(inv))
    unique = {}
    for c in candidates:
        sid, cli = c.get("session_id"), c.get("cli")
        if (not isinstance(sid, str) or sid.lower().startswith(FIXTURE_PREFIXES) or cli not in {"claude", "codex"}
                or c.get("invocation_id") in FIXTURE_IDS):
            continue
        timestamp = stamp(c["received_at"])
        key = digest([cli, sid, iso(timestamp)])
        if (config["start"] <= iso(timestamp) < config["end"] and
                now() - timestamp >= timedelta(seconds=SETTLE_S)):
            unique[key] = {"session_id": sid, "cli": cli, "received_at": iso(timestamp)}
    attempts = sorted((runtime / "attempts").glob("*.json"))
    require(len(attempts) < MAX_FILES, "attempt_budget")
    history = {}
    for path in attempts:
        require(read_json(path)["config"] == digest(config), "attempt_config_mismatch")
        for item in read_json(path)["attempts"]:
            history.setdefault(item["candidate"], []).append(item)
    # Waybill derives t0 from native data, which may predate the prompt receipt;
    # its settled end may extend beyond the next prompt. Retained receipts alone
    # cannot establish either boundary, so use the whole sampled session here.
    # This is only a discovery superset, never a native-turn attestation.
    session_rows = {}
    prompts = set()
    for row in state["rows"].values():
        session_rows.setdefault((row["cli"], row["session"]), []).append(row)
        if row["handler"] == "codegraph-prompt" and row["native"] == "UserPromptSubmit":
            prompts.add((row["cli"], row["session"], row["received_at"]))

    def coverage(c):
        session, cli, start = identity(c["session_id"]), c["cli"], c["received_at"]
        if (cli, session, start) not in prompts:
            return []
        return [r for r in session_rows.get((cli, session), [])
                if not r["fixture"]
                and r["status"] in TERMINAL and r["finished_at"]
                and (r["cli"], r["native"]) in NATIVE_HANDLER[r["handler"]]]

    candidates_with_rows = {key: coverage(c) for key, c in unique.items()}
    def useful(rows, required):
        return {r["handler"] for r in rows if r["handler"] in required and not natural(r, provenance)}

    def graph_possible(rows):
        return {r["handler"] for r in rows if r["handler"] in GRAPH and
                (r["status"], r["reason"]) in {("succeeded", "handler_completed"),
                                              ("skipped", "repository_not_indexed")}} == set(GRAPH)

    signatures = {key: digest(["graph" if graph_phase else "provenance", key,
                               sorted((r["invocation"], r["handler"], r["status"], r["reason"])
                                      for r in rows if (r["handler"] in GRAPH if graph_phase
                                                        else r["handler"] in needed and not natural(r, provenance)))])
                  for key, rows in candidates_with_rows.items()}
    eligible = [key for key, rows in candidates_with_rows.items()
                if (graph_possible(rows) if graph_phase else useful(rows, needed))
                and (signatures[key] not in history or
                     (graph_phase and history[signatures[key]][-1]["result"] == "validated"))]
    ordered = sorted(eligible, key=lambda k: (bool(history.get(signatures[k])),
                                              history.get(signatures[k], [{}])[-1].get("at", ""),
                                              -len(useful(candidates_with_rows[k], needed)),
                                              unique[k]["received_at"], k))
    outcomes = []
    witness = False
    for key in ordered[:3]:
        rows = candidates_with_rows[key]
        if not graph_phase and not useful(rows, needed):
            continue
        files = list((runtime / "waybills").glob("*.json"))
        require(len(files) + 2 <= MAX_FILES and sum(p.stat().st_size for p in files) + 2 * MAX_FILE_BYTES <= MAX_LEDGER_BYTES,
                "private_capture_budget")
        c = unique[key]
        path = runtime / "waybills" / f"capture-{uuid.uuid4().hex}.waybill.json"
        outcome = "validated"
        try:
            command([exe, "capture", "--session", c["session_id"], "--at", c["received_at"],
                     "--cli", c["cli"], "--profile", "public", "--only", "hookhub,transcript", "--timeout", "5",
                     "-o", str(path)], env=env, timeout=18)
            path.chmod(0o600)
            value = read_json(path)
            require(value.get("origin", {}).get("session_id") == c["session_id"] and
                    value.get("origin", {}).get("cli") == c["cli"], "native_candidate_mismatch")
            prompts = [s for s in value.get("spans", []) if s.get("kind") == "prompt"]
            require(len(prompts) == 1, "native_candidate_mismatch")
            row = state["rows"].get((identity(prompts[0].get("refs", {}).get("invocation_id")), "codegraph-prompt"))
            require(row is not None and row["received_at"] == c["received_at"], "native_candidate_mismatch")
            import_waybill(runtime, config, path)
            witness = True
        except (Refusal, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            outcome, stored = diagnostic(runtime, error)
            require(stored, "diagnostic_unavailable")
        outcomes.append({"candidate": signatures[key], "at": iso(now()), "result": outcome})
        provenance = attestations(runtime, config)
        needed = {h for h in HANDLERS if not any(natural(r, provenance) and r["status"] in TERMINAL
                                               for r in state["rows"].values() if r["handler"] == h)}
        if graph_phase and witness:
            break
    if outcomes:
        immutable(runtime / "attempts" / f"{len(attempts)+1:06d}.json", {"attempts": outcomes, "config": digest(config)})
    return {"attempted": len(outcomes), "graph_witness": witness, "outcomes": [o["result"] for o in outcomes]}


def report(runtime, config, at=None):
    at = at or now()
    state = view(config, load_samples(runtime, config))
    provenance = attestations(runtime, config)
    counts = {h: Counter() for h in HANDLERS}
    real = Counter()
    missing = 0
    unresolved = 0
    for row in state["rows"].values():
        if not config["start"] <= row["received_at"] < config["end"]:
            continue
        counts[row["handler"]][row["status"] + "/" + row["reason"]] += 1
        missing += row["reason"] == "handler_binary_missing"
        unresolved += row["status"] not in TERMINAL
        if (natural(row, provenance) and row["status"] in TERMINAL and row["finished_at"] and
                stamp(row["finished_at"]) <= at):
            real[row["handler"]] += 1
    witness = False
    paths = list((runtime / "witnesses").glob("*.json"))
    require(len(paths) <= MAX_FILES, "witness_budget")
    for path in paths:
        proof = read_json(path)
        raw = runtime / "waybills" / f"{proof['raw_sha256']}.waybill.json"
        try:
            check = validate_waybill(read_json(raw), config, state, provenance, at)
            require(check == proof, "waybill_proof_changed")
            witness = True
        except Refusal:
            continue
    try:
        diagnostics = diagnostic_read(runtime)
        diagnostics_ok = (not os.path.lexists(attempt_path(runtime)) or ATTEMPT_ACTIVE)
    except (OSError, Refusal, ValueError, TypeError):
        diagnostics, diagnostics_ok = {}, False
    gates = {"exact_24h_elapsed": at >= stamp(config["end"]),
             "complete_interval_coverage": state["watermark"] == config["end"] and not state["invalid"]
                                           and diagnostics_ok and diagnostics.get("run_failed") == 0,
             "all_in_window_invocations_terminal": not state["pending"] and unresolved == 0,
             "zero_handler_binary_missing": missing == 0,
             "all_five_native_non_test_terminal": all(real[h] > 0 for h in HANDLERS),
             "fresh_joined_graph_waybill": witness}
    return {"window": {"start": config["start"], "end": config["end"], "watermark": state["watermark"]},
            "config_sha256": digest(config), "gates": gates, "ac6_ready": all(gates.values()),
            "counts": {h: dict(c) for h, c in counts.items()}, "attested_native_terminal": dict(real),
            "invalid": sorted(set(state["invalid"])), "diagnostics_ok": diagnostics_ok,
            "failed_runs": diagnostics.get("run_failed") if diagnostics_ok else None, "missing_binary": missing,
            "provenance": "unjoined_receipts_remain_unknown_not_natural",
            "release": "not_attempted",
            "release_capability": "supported_px_single_label_delta_not_atomic"}


def bind_hold(runtime, config, px, comment_id):
    comment = eligible(px.show(), config)
    require(comment["id"] == comment_id, "hold_comment_identity_changed")
    value = {"config": digest(config), "comment_sha256": digest(comment)}
    immutable(runtime / "hold-binding.json", value)
    return {"bound": True, "config": digest(config), "comment_sha256": digest(comment)}


def release_snapshot(ticket, config, *, blocked=True):
    comment = eligible(ticket, config, blocked=blocked)
    require(isinstance(ticket.get("labels"), list) and len(ticket["labels"]) == len(ticket["label_names"])
            and all(isinstance(v, str) for v in ticket["labels"]), "label_ids_unavailable")
    mapping = dict(zip(ticket["label_names"], ticket["labels"]))
    require(len(mapping) == len(ticket["labels"]) and len(set(ticket["labels"])) == len(ticket["labels"]),
            "duplicate_label_identity")
    return {"ticket": ticket["id"], "state": ticket.get("state"), "assignees": ticket["assignees"],
            "labels": sorted(ticket["label_names"]), "label_ids": sorted(ticket["labels"]),
            "blocked_id": mapping.get("lifecycle:blocked"), "hold_comment_sha256": digest(comment)}


def verify_release(ticket, config, before):
    after = release_snapshot(ticket, config, blocked=False)
    require(after["ticket"] == before["ticket"] and after["state"] == before["state"]
            and after["assignees"] == before["assignees"]
            and after["hold_comment_sha256"] == before["hold_comment_sha256"], "release_readback_guard_changed")
    require(after["labels"] == sorted(n for n in before["labels"] if n != "lifecycle:blocked") and
            after["label_ids"] == sorted(i for i in before["label_ids"] if i != before["blocked_id"]) and
            len(before["label_ids"]) - len(after["label_ids"]) == 1, "release_readback_labels_changed")
    return after


def release_hold(runtime, config, px, readiness):
    if not readiness["ac6_ready"]:
        return "evidence_not_ready"
    if (runtime / "released.json").exists():
        return "already_released"
    binding = read_json(runtime / "hold-binding.json")
    require(binding.get("config") == digest(config), "hold_binding_config_changed")
    owner = "candybar:bb37-hook-observation:" + uuid.uuid4().hex
    lease_script = ROOT / "agents/hermes/pm/.scripts/board-lease.py"
    common = Path(command(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]).decode().strip())
    lock = common.parent / "agents/hermes/pm/runtime/wip-driver.lock"
    lease = [sys.executable, "-I", str(lease_script)]
    command([*lease, "acquire", str(lock), owner, "--ttl", "120"], timeout=5)
    try:
        intent_path = runtime / "release-intent.json"
        if intent_path.exists():
            # A crash/lost response never authorizes a second write. Only exact
            # readback of the already intended one-label effect may reconcile it.
            intent = read_json(intent_path)
            require(intent["config"] == digest(config) and
                    intent["before"]["hold_comment_sha256"] == binding["comment_sha256"], "release_intent_config_changed")
            after = verify_release(px.show(), config, intent["before"])
            reconciled = True
        else:
            first = px.show()
            before = release_snapshot(first, config)
            require(before["hold_comment_sha256"] == binding["comment_sha256"], "hold_comment_identity_changed")
            second = px.show()
            require(release_snapshot(second, config) == before and first.get("updated_at") == second.get("updated_at"),
                    "concurrent_ticket_change")
            command([*lease, "held", str(lock), owner], timeout=5)
            immutable(intent_path, {"config": digest(config), "before": before,
                                    "at": iso(now()), "lease_owner": owner})
            reconciled = False
            try:
                reply = px.call("label", "remove", "BB-37", "lifecycle:blocked")["label"]
                require(reply.get("ref") == "BB-37" and reply.get("id") == before["ticket"] and
                        reply.get("op") == "remove" and reply.get("label") == "lifecycle:blocked" and
                        reply.get("dry_run") is False, "release_reply_mismatch")
            except (Refusal, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
                reconciled = True
            after = verify_release(px.show(), config, before)
        command([*lease, "held", str(lock), owner], timeout=5)
        immutable(runtime / "released.json", {"config": digest(config), "at": iso(now()), "after": after,
                  "effect": "removed_only_lifecycle:blocked", "reconciled": reconciled,
                  "semantics": "supported_px_delta_advisory_lease_not_atomic"})
        return "released_verified" if not reconciled else "released_verified_reconciled"
    finally:
        command([*lease, "release", str(lock), owner], timeout=5)


def run(runtime, *, no_release=False):
    config = config_at(runtime)
    px = Px()
    ticket = px.show()
    if human(ticket):
        return {"ac6_ready": False, "stopped": "human_hold", "release": "none"}
    if ticket.get("state_name") != "In Progress" or ticket.get("state_group") != "started":
        return {"ac6_ready": False, "stopped": "ticket_state_changed", "release": "none"}
    if set(ticket["label_names"]) & {"lifecycle:needs-input", "lifecycle:review", "agent:failed", "agentfailed",
                                     "lifecycle:agentfailed", "lifecycle:agent-failed"}:
        return {"ac6_ready": False, "stopped": "protected_label", "release": "none"}
    if ticket.get("assignees") != []:
        return {"ac6_ready": False, "stopped": "assignment_changed", "release": "none"}
    if (ticket.get("completed_at") or ticket.get("archived_at") or ticket.get("deleted_at")
            or ticket.get("is_draft") is not False):
        return {"ac6_ready": False, "stopped": "ticket_terminal_or_archived", "release": "none"}
    if (runtime / "released.json").exists():
        return {"stopped": "already_released", "release": "none"}
    sample_once(runtime, config)
    result = report(runtime, config)
    capture_status = "existing_fresh_valid_witness" if result["gates"]["fresh_joined_graph_waybill"] else "not_attempted"
    # Failed/incomplete candidates remain private without aborting receipt
    # retention. Their validation error is surfaced; never pass them.
    if not result["gates"]["fresh_joined_graph_waybill"] or not result["gates"]["all_five_native_non_test_terminal"]:
        try:
            capture_status = capture_candidate(runtime, config)
        except (Refusal, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            capture_status, stored = diagnostic(runtime, error)
            require(stored and capture_status != "diagnostic_unavailable", "diagnostic_unavailable")
        result = report(runtime, config)
    result["capture"] = capture_status
    if not no_release:
        result["release"] = release_hold(runtime, config, px, result)
    return result


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=RUNTIME)
    sub = parser.add_subparsers(dest="action", required=True)
    init = sub.add_parser("init")
    init.add_argument("--journal", type=Path, default=Path.home() / ".local/state/33god/hook-hub/receipts.sqlite3")
    init.add_argument("--hold-actor", required=True, help="exact native PM actor UUID from the future hold comment")
    r = sub.add_parser("run")
    r.add_argument("--no-release", action="store_true")
    sub.add_parser("report")
    sub.add_parser("hold-comment")
    binding = sub.add_parser("bind-hold", help="read back the exact PM-created hold; no board write")
    binding.add_argument("--comment-id", required=True)
    sub.add_parser("capture")
    imp = sub.add_parser("import-waybill")
    imp.add_argument("path", type=Path)
    args = parser.parse_args()
    global DIAGNOSTIC_RUNTIME, DIAGNOSTIC_ACTION, ATTEMPT_ACTIVE
    runtime = args.runtime.absolute()
    DIAGNOSTIC_RUNTIME, DIAGNOSTIC_ACTION = runtime, args.action
    require(not runtime.is_symlink(), "runtime_symlink")
    with desk_lock(runtime):
        if args.action == "run":
            attempt_start(runtime)
            ATTEMPT_ACTIVE = True
            diagnostic_read(runtime)
        if args.action == "init":
            value = initialize(runtime, args.journal, args.hold_actor)
            result = {"initialized": True, "window": [value["start"], value["end"]],
                      "hold_comment": hold_text(value), "ac6_ready": False}
        else:
            config = config_at(runtime)
            if args.action == "run":
                result = run(runtime, no_release=args.no_release)
            elif args.action == "report":
                result = report(runtime, config)
            elif args.action == "hold-comment":
                result = {"text": hold_text(config), "actor": config["hold_actor"]}
            elif args.action == "bind-hold":
                result = bind_hold(runtime, config, Px(), args.comment_id)
            elif args.action == "capture":
                require(not human(Px().show()), "human_hold")
                result = capture_candidate(runtime, config)
            else:
                result = import_waybill(runtime, config, args.path)
        if args.action == "run":
            if result.get("stopped"):
                reason = result["stopped"]
                require(reason in STOP_REASONS, "invalid_data")
                _, stored = diagnostic(runtime, Refusal(reason), failed_run=True, missed_pass=True)
                require(stored, "diagnostic_unavailable")
            attempt_finish(runtime)
            ATTEMPT_ACTIVE = False
    print(json.dumps(result, sort_keys=True))
    result_file = os.environ.get("CANDYBAR_RESULT_FILE")
    if result_file:
        # Candybar created this file. Supply only safe aggregate status and zero inference spend.
        Path(result_file).write_bytes(canonical({"status": "success", "message": "BB37 bounded observation; see private desk report",
                                               "metrics": {"token_spend": 0, "cost_usd": 0}}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        code = error_code(error)
        if not ERROR_RECORDED:
            print(json.dumps({"collector_error": code}), file=sys.stderr, flush=True)
        print(json.dumps({"ac6_ready": False, "error": code, "release": "none"}))
        raise SystemExit(1)
