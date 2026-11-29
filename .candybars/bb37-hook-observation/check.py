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
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid

DESK = Path(__file__).resolve().parent
ROOT = DESK.parent.parent
RUNTIME = DESK / "runtime"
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
UTC = timezone.utc
INV_COLUMNS = "rowid,invocation_id,cli,native,role,session_id,identity_kind,received_at,status"
RANGE_SQL = (f"SELECT {INV_COLUMNS} FROM invocations INDEXED BY invocation_recent "
             "WHERE received_at >= ? AND received_at < ? ORDER BY received_at LIMIT ?")


class Refusal(Exception):
    """Only fixed safe codes reach stdout; source text is never an error message."""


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


def immutable(path, value):
    private_dir(path.parent)
    data = canonical(value) + b"\n"
    require(len(data) <= MAX_FILE_BYTES, "file_budget")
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
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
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


def eligible(ticket, config):
    names = set(ticket.get("label_names", []))
    require(not human(ticket), "human_hold")
    require(ticket.get("state_name") == "In Progress" and ticket.get("state_group") == "started"
            and not ticket.get("completed_at") and not ticket.get("archived_at")
            and not ticket.get("deleted_at") and ticket.get("is_draft") is False, "ticket_state_changed")
    require({"lifecycle:triaged", "lifecycle:blocked"} <= names, "evidence_hold_absent")
    require(not (names & {"lifecycle:needs-input", "lifecycle:review", "agent:failed", "agentfailed",
                          "lifecycle:agentfailed", "lifecycle:agent-failed"}), "protected_label")
    require(ticket.get("assignees") == [], "assignment_changed")
    comments = ticket.get("comments")
    require(isinstance(comments, list) and comments, "hold_comment_absent")
    latest = max(comments, key=lambda c: stamp(c["created_at"]))
    require(latest.get("text") == hold_text(config) and latest.get("actor_id") == config["hold_actor"],
            "hold_owner_or_marker_changed")
    require(stamp(latest["created_at"]) >= stamp(config["start"]), "stale_hold_comment")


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
                  "provenance_policy": "explicit-native-session-attestation-v1"}
    immutable(runtime / "config.json", config)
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
    files = sorted(folder.glob("*.json")) if folder.exists() else []
    require(len(files) <= MAX_FILES and sum(f.stat().st_size for f in files) <= MAX_LEDGER_BYTES,
            "ledger_budget")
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
        value.update({k: sample[k] for k in ("anchor", "anchor_id", "pending")})
        value["watermark"] = sample["hi"]
        value["invalid"].extend(sample["invalid"])
        for row in sample["rows"]:
            key = (row["invocation"], row["handler"])
            old = value["rows"].get(key)
            if old and old["status"] in TERMINAL and row != old:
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
                pending.append({"rowid": inv["rowid"], "invocation": identity(inv["invocation_id"])})
            executions = db.execute("SELECT handler_id,status,reason,finished_at,exit_code FROM executions "
                                    "WHERE invocation_id=?", (inv["invocation_id"],)).fetchall()
            for execution in executions:
                if execution["handler_id"] in HANDLERS and received < stamp(config["end"]):
                    safe.append(safe_row(inv, execution))
                if execution["status"] not in TERMINAL and received < hi and inv["status"] in TERMINAL:
                    invalid.append("inconsistent_terminal_invocation")
        # Out-of-window future traffic need not be revisited after the whole window
        # is sampled. Pending in-window work is retained until its true terminal.
        if hi == stamp(config["end"]):
            pending = [p for p in pending if stamp(observed[p["rowid"]]["received_at"]) < hi]
    sample = {"config": digest(config), "previous": digest(samples[-1]) if samples else digest(config),
              "lo": iso(lo), "hi": iso(hi), "sampled_at": iso(at), "source": current_pin,
              "anchor": high[0], "anchor_id": identity(high[1]), "pending": sorted(pending, key=lambda p: p["rowid"]),
              "rows": sorted(safe, key=lambda r: (r["rowid"], r["handler"])),
              "invalid": sorted(set(invalid)), "range_index": "invocation_recent",
              "provenance": "receipt_metadata_only_not_assumed_natural"}
    immutable(runtime / "samples" / f"{len(samples)+1:06d}.json", sample)
    return sample


def attest(runtime, config, cli, session, start, end):
    require(isinstance(session, str) and 0 < len(session) <= 256 and
            not session.lower().startswith(FIXTURE_PREFIXES) and cli in {"claude", "codex"}, "invalid_attestation")
    require(stamp(config["start"]) <= stamp(start) < stamp(end) <= stamp(config["end"]), "attestation_outside_window")
    value = {"config": digest(config), "cli": cli, "session": identity(session), "start": iso(stamp(start)),
             "end": iso(stamp(end)), "basis": "operator_verified_native_non_test_session",
             "recorded_at": iso(now())}
    immutable(runtime / "provenance" / f"{digest(value)}.json", value)
    return value


def attestations(runtime, config):
    paths = list((runtime / "provenance").glob("*.json"))
    require(len(paths) <= 200, "provenance_budget")
    result = [read_json(p) for p in paths]
    require(all(p.get("config") == digest(config) and p.get("basis") ==
                "operator_verified_native_non_test_session" for p in result), "provenance_config_mismatch")
    return result


def natural(row, provenance):
    native_handler = {
        "codegraph-prompt": {("claude", "UserPromptSubmit")},
        "code-review-graph-status": {("claude", "SessionStart")},
        "code-review-graph-update": {("claude", "PostToolUse")},
        "claude-notify": {("claude", "Notification"), ("claude", "PermissionRequest"),
                          ("codex", "Notification"), ("codex", "PermissionRequest")},
        "codex-turn-notify": {("codex", "Stop")},
    }
    return (not row["fixture"] and (row["cli"], row["native"]) in native_handler[row["handler"]] and
            any(p["session"] == row["session"] and p["cli"] == row["cli"] and
                p["start"] <= row["received_at"] < p["end"] for p in provenance))


def validate_waybill(value, config, state, provenance, at):
    require(value.get("format") == "33god.waybill" and value.get("version") == 1, "waybill_format")
    recorder = value.get("recorder", {})
    require(recorder.get("name") == "waybill" and recorder.get("mode") == "capture", "waybill_not_capture")
    require(isinstance(recorder.get("version"), str) and 0 < len(recorder["version"]) <= 64,
            "waybill_version_absent")
    recorded = stamp(value["recorded_at"])
    require(timedelta(0) <= at - recorded <= timedelta(hours=1), "waybill_not_fresh")
    clock = value["clock"]
    t0, t_end = stamp(clock["t0"]), stamp(clock["t_end"])
    require(stamp(config["start"]) <= t0 <= t_end <= recorded + timedelta(seconds=5), "waybill_clock")
    require(t0 < stamp(config["end"]) and recorded >= stamp(config["start"]), "waybill_window")
    require(timedelta(0) <= recorded - t_end <= timedelta(hours=1), "waybill_old_turn")
    sources = [s for s in value["sources"] if s.get("id") == "hookhub"]
    require(len(sources) == 1 and sources[0].get("status") == "ok" and
            sources[0].get("error") is None, "waybill_hookhub_unavailable")
    origin = value["origin"]
    session = identity(origin.get("session_id"))
    cli = origin.get("cli")
    require(any(p["session"] == session and p["cli"] == cli for p in provenance), "waybill_provenance_unverified")
    spans = [s for s in value["spans"] if s.get("kind") == "handler" and s.get("name") in GRAPH]
    require({s["name"] for s in spans} == set(GRAPH), "waybill_graph_coverage_missing")
    evidence = []
    for span in spans:
        require(span.get("component") == "hook-hub" and "hookhub" in span.get("evidence", []), "waybill_span_source")
        attrs, refs = span["attrs"], span["refs"]
        key = (identity(refs.get("invocation_id")), span["name"])
        row = state["rows"].get(key)
        if row is None:
            raise Refusal("waybill_receipt_join_missing")
        require(row["session"] == session and row["cli"] == cli and
                natural(row, provenance), "waybill_receipt_join_missing")
        require(refs.get("handler_id") == row["handler"] and attrs.get("receipt_status") == row["status"]
                and attrs.get("finished_at") == row["finished_at"] and attrs.get("exit_code") == row["wrapper_exit"]
                and attrs.get("selected_at") is not None, "waybill_receipt_mismatch")
        require(stamp(row["finished_at"]) <= recorded and
                t0 - timedelta(seconds=30) <= stamp(row["received_at"]) <= t_end, "waybill_receipt_clock")
        ok = (row["status"], row["reason"], span.get("status"), span.get("reason"))
        require(ok in {("succeeded", "handler_completed", "ok", "handler_completed"),
                       ("skipped", "repository_not_indexed", "skipped", "repository_not_indexed")},
                "waybill_graph_not_success_or_legitimate_skip")
        # Wrapper zero alone is NEVER promoted to a native child success claim.
        evidence.append({"invocation": row["invocation"], "handler": row["handler"],
                         "status": row["status"], "reason": row["reason"], "finished_at": row["finished_at"]})
    return {"config": digest(config), "recorded_at": iso(recorded), "clock": {"t0": iso(t0), "t_end": iso(t_end)},
            "raw_sha256": digest(canonical(value)), "waybill_version": recorder["version"],
            "graph": evidence, "provenance": "explicit_native_session_attestation"}


def import_waybill(runtime, config, path):
    require(path.stat().st_mode & 0o077 == 0 and path.stat().st_uid == os.getuid(), "waybill_must_be_private_0600")
    require(path.parent.stat().st_mode & 0o077 == 0, "waybill_directory_must_be_private_0700")
    value = read_json(path)
    state = view(config, load_samples(runtime, config))
    result = validate_waybill(value, config, state, attestations(runtime, config), now())
    # Keep the full source private, even a public-profile capture. Never publish it.
    raw = runtime / "waybills" / f"{result['raw_sha256']}.waybill.json"
    if not raw.exists():
        immutable(raw, value)
    proof = runtime / "witnesses" / f"{digest(result)}.json"
    if not proof.exists():
        immutable(proof, result)
    return result


def capture_candidate(runtime, config, px=None):
    # Native turn discovery belongs to Waybill, not a new transcript/session scanner.
    # Refuse disk growth as well as per-file size; failed captures stay private
    # evidence, but cannot accumulate indefinitely under a future schedule.
    private_dir(runtime / "waybills")
    captures = list((runtime / "waybills").glob("*.json"))
    require(len(captures) < 200 and sum(p.stat().st_size for p in captures) < MAX_LEDGER_BYTES,
            "private_capture_budget")
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("WAYBILL_"):
            env.pop(key)
    exe = str(Path.home() / ".local/bin/waybill")
    candidates = json.loads(command([exe, "list", "--cli", "claude", "--limit", "12", "--json"], env=env, timeout=15))
    require(isinstance(candidates, list) and len(candidates) <= 12, "candidate_budget")
    provenance = attestations(runtime, config)
    for candidate in candidates:
        if (candidate.get("turn_source") != "transcript" or candidate.get("cli") != "claude" or
                not isinstance(candidate.get("session_id"), str)):
            continue
        timestamp = stamp(candidate["received_at"])
        if not (stamp(config["start"]) <= timestamp < stamp(config["end"]) and
                timedelta(seconds=SETTLE_S) <= now() - timestamp <= timedelta(hours=1)):
            continue
        if not any(p["session"] == identity(candidate["session_id"]) and p["start"] <= iso(timestamp) < p["end"]
                   and p["cli"] == "claude" for p in provenance):
            continue
        path = runtime / "waybills" / f"capture-{uuid.uuid4().hex}.waybill.json"
        private_dir(path.parent)
        command([exe, "capture", "--session", candidate["session_id"], "--at", iso(timestamp),
                 "--cli", "claude", "--profile", "public", "--only", "hookhub", "--timeout", "5",
                 "-o", str(path)], env=env, timeout=25)
        path.chmod(0o600)
        return import_waybill(runtime, config, path)
    raise Refusal("operator_evidence_needed_no_attested_native_candidate")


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
    require(len(paths) <= 200, "witness_budget")
    for path in paths:
        proof = read_json(path)
        raw = runtime / "waybills" / f"{proof['raw_sha256']}.waybill.json"
        try:
            check = validate_waybill(read_json(raw), config, state, provenance, at)
            require(check == proof, "waybill_proof_changed")
            witness = True
        except Refusal:
            continue
    gates = {"exact_24h_elapsed": at >= stamp(config["end"]),
             "complete_interval_coverage": state["watermark"] == config["end"] and not state["invalid"],
             "all_in_window_invocations_terminal": not state["pending"] and unresolved == 0,
             "zero_handler_binary_missing": missing == 0,
             "all_five_native_non_test_terminal": all(real[h] > 0 for h in HANDLERS),
             "fresh_joined_graph_waybill": witness}
    return {"window": {"start": config["start"], "end": config["end"], "watermark": state["watermark"]},
            "config_sha256": digest(config), "gates": gates, "ac6_ready": all(gates.values()),
            "counts": {h: dict(c) for h, c in counts.items()}, "attested_native_terminal": dict(real),
            "invalid": sorted(set(state["invalid"])), "missing_binary": missing,
            "provenance": "unattested_receipts_remain_unknown_not_natural",
            "release": "not_attempted",
            "release_capability": "unavailable_no_atomic_revision_human_absence_guard"}


def release_hold(runtime, config, px, readiness):
    if not readiness["ac6_ready"]:
        return "evidence_not_ready"
    owner = "candybar:bb37-hook-observation:" + uuid.uuid4().hex
    lease_script = ROOT / "agents/hermes/pm/.scripts/board-lease.py"
    # Resolve the shared primary runtime through git-common-dir, never create a
    # second worktree-local board lease.
    common = Path(command(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]).decode().strip())
    lock = common.parent / "agents/hermes/pm/runtime/wip-driver.lock"
    lease = [sys.executable, "-I", str(lease_script)]
    command([*lease, "acquire", str(lock), owner, "--ttl", "120"], timeout=5)
    try:
        first = px.show()
        eligible(first, config)
        second = px.show()
        eligible(second, config)
        require(first == second, "concurrent_ticket_change")
        command([*lease, "held", str(lock), owner], timeout=5)
        # px's legacy Plane label command currently has NO expected-revision /
        # atomic human-absence guard. A lease does not fence humans or webhooks.
        # Never trade the requested fail-closed boundary for an optimistic PATCH.
        # No invented flag, API bypass, full-label rewrite or pretend release.
        return "operator_not_person_needed:px_atomic_label_guard_unavailable"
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
    if not result["gates"]["fresh_joined_graph_waybill"]:
        try:
            capture_candidate(runtime, config)
            capture_status = "validated"
        except (Refusal, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            capture_status = str(error) if isinstance(error, Refusal) else type(error).__name__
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
    sub.add_parser("capture")
    p = sub.add_parser("attest-session", help="trusted operator assertion, NEVER feed from receipt text")
    p.add_argument("--cli", choices=["claude", "codex"], required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--start", required=True)
    p.add_argument("--end", required=True)
    p.add_argument("--verified-native-non-test", action="store_true", required=True)
    imp = sub.add_parser("import-waybill")
    imp.add_argument("path", type=Path)
    args = parser.parse_args()
    runtime = args.runtime.absolute()
    require(not runtime.is_symlink(), "runtime_symlink")
    with desk_lock(runtime):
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
            elif args.action == "attest-session":
                attest(runtime, config, args.cli, args.session, args.start, args.end)
                result = {"attested": True, "basis": "operator_verified_native_non_test_session"}
            elif args.action == "capture":
                require(not human(Px().show()), "human_hold")
                result = capture_candidate(runtime, config)
            else:
                result = import_waybill(runtime, config, args.path)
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
    except (Refusal, OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        code = str(error) if isinstance(error, Refusal) else type(error).__name__
        print(json.dumps({"ac6_ready": False, "error": code, "release": "none"}))
        raise SystemExit(1)
