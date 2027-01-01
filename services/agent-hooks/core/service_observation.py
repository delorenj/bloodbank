"""Cross-field BB-53 monitoring rules; no I/O or producer implementation."""
from __future__ import annotations

import json
import math
import re
import uuid
from datetime import datetime

SERVICE_TYPES = frozenset(f"bloodbank.system.service.{a}" for a in ("failed", "restarted", "oom_killed"))
TOKEN_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:;=-]*$"
UNIT_PATTERN = r"^(?:[A-Za-z0-9_.:@-]|\\x[0-9a-fA-F]{2})+\.(?:service|scope|slice|socket|target|timer|path|mount|automount|swap|device)$"
TIME_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$"
# Underscores are regex word characters; credential components need identifier
# boundaries, not \b. Match any compound suffix up to the assignment delimiter.
_CREDENTIAL = re.compile(
    r"(?:\bBearer\b|(?<![A-Za-z0-9])(?:password|passwd|token|secret|api[_-]*key)"
    r"(?:[_-][A-Za-z0-9_-]*)?\s*[=:])",
    re.IGNORECASE,
)
_SAFE_CONTEXT = {
    "unit_failed": "Unit failure observed; context withheld.",
    "restart_observed": "Service restart observed; context withheld.",
    "kernel_kill_confirmed": "Kernel victim kill confirmed; context withheld.",
    "oomd_kill_confirmed": "oomd cgroup kill confirmed; context withheld.",
}


def source_partition(source: dict) -> tuple:
    """Normalize semantic identities for hashing, without rewriting caller bytes."""
    uid = source["manager_uid"]
    if uid is not None:
        if (isinstance(uid, bool) or not isinstance(uid, (int, float))
                or not 0 <= uid <= 4294967294 or not math.isfinite(uid) or uid != int(uid)):
            raise ValueError("manager_uid must be a bounded integral UID or null")
        uid = int(uid)
    return source["host"], str(uuid.UUID(source["boot_id"])), source["manager"], uid


def observation_id(ce_type: str, source: dict, source_record_id: str) -> str:
    """Identity excludes windows, delivery count, timestamp and publisher boot."""
    parts = [ce_type, *source_partition(source), source_record_id]
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(parts, separators=(",", ":"))))


def batch_id(ce_type: str, observation_ids: list[str]) -> str:
    members = sorted(str(uuid.UUID(value)) for value in observation_ids)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([ce_type, members], separators=(",", ":"))))


def _time(value: str) -> datetime:
    if not re.fullmatch(TIME_PATTERN, value):
        raise ValueError("monitoring timestamps require RFC3339 with at most six fractional digits")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def assert_safe_token(value: str) -> None:
    if not re.fullmatch(TOKEN_PATTERN, value) or _CREDENTIAL.search(value):
        raise ValueError("expected sanitized opaque token, not prose, credentials, email or raw path")


def _privacy(value, path=()):
    if isinstance(value, dict):
        for key, item in value.items():
            _privacy(item, (*path, key))
    elif isinstance(value, list):
        for item in value:
            _privacy(item, (*path, "[]"))
    elif isinstance(value, str):
        key = path[-1]
        if key in {"start", "end", "occurred_at"}:
            _time(value)
        elif path == ("context", "[]", "summary"):
            # Exact summary/code binding is checked separately.
            if value not in _SAFE_CONTEXT.values():
                raise ValueError("context must be a fixed safe summary")
        elif path == ("observations", "[]", "unit"):
            if not re.fullmatch(UNIT_PATTERN, value) or _CREDENTIAL.search(value):
                raise ValueError("unit must be an observed systemd unit identifier")
        elif path == ("observations", "[]", "cgroup"):
            # Only this attribution field admits a systemd cgroup path.
            parts = value.split("/")
            if (parts[0] != "" or parts[1] not in {"user.slice", "system.slice", "machine.slice", "init.scope"}
                    or any(not re.fullmatch(r"(?:[A-Za-z0-9_.:@-]|\\x[0-9a-fA-F]{2})+", p)
                           or p in {".", ".."} for p in parts[1:]) or _CREDENTIAL.search(value)):
                raise ValueError("cgroup must be an observed systemd cgroup identifier, not a filesystem path")
        else:
            assert_safe_token(value)


def assert_service_observation(envelope: dict) -> None:
    """Called after JSON Schema validation; reject noncanonical identity encodings."""
    ce_type = envelope["type"]
    if ce_type not in SERVICE_TYPES:
        return
    data = envelope["data"]
    source = data["source"]
    partition = source_partition(source)
    if source["boot_id"] != partition[1] or (source["manager_uid"] is not None and type(source["manager_uid"]) is not int):
        raise ValueError("source identity requires canonical lowercase UUID and JSON integer UID")
    if source["manager"] != "user" and source["manager_uid"] is not None:
        raise ValueError("system or unknown manager has no user-manager UID; use null")
    _time(envelope["time"])
    assert_safe_token(envelope["ordering_key"])
    observations = data["observations"]
    ids = [row["observation_id"] for row in observations]
    if len(set(ids)) != len(ids) or data["count"] != len(ids):
        raise ValueError("count must equal distinct represented observations")
    if data["mode"] == "initial" and data["count"] != 1:
        raise ValueError("initial batch represents exactly one observation")
    expected_batch = batch_id(ce_type, ids)
    if data["batch_id"] != expected_batch or envelope["id"] != expected_batch:
        raise ValueError("envelope and batch id must bind exact sorted membership")
    start, end = (_time(data["window"][key]) for key in ("start", "end"))
    if not 0 < (end - start).total_seconds() <= 300:
        raise ValueError("window must be positive, half-open and at most 300 seconds")
    coverage = data["coverage"]
    expected = {
        "bloodbank.system.service.failed": {"failed_executions", "terminal_failed_state_notifications"},
        "bloodbank.system.service.restarted": {"observed_restarts"},
        "bloodbank.system.service.oom_killed": {"confirmed_kill_actions"},
    }[ce_type]
    if coverage["basis"] not in expected:
        raise ValueError("coverage basis contradicts observation family")
    if coverage["journal_gap"] != (coverage["gap_reason"] is not None):
        raise ValueError("a journal gap requires a reason; no gap requires null")
    if coverage["late_records"] > data["count"]:
        raise ValueError("late_records cannot exceed membership")
    for row in observations:
        if row["observation_id"] != observation_id(ce_type, source, row["source_record_id"]):
            raise ValueError("observation id does not match source identity")
        if not start <= _time(row["occurred_at"]) < end:
            raise ValueError("observation outside half-open source window")
        if (row["incident_id"] is None) != (row["incident_evidence"] is None):
            raise ValueError("incident linking requires explicit source evidence")
        if ce_type.endswith(".failed"):
            code, status, signal = row["exit_code"], row["exit_status"], row["signal"]
            if ((code is None and (status is not None or signal is not None))
                    or (code == "exited" and signal is not None)
                    or (code in {"killed", "dumped"} and status is not None)):
                raise ValueError("exit evidence contradicts code; unknown stays null")
    for row in data["context"]:
        if row["summary"] != _SAFE_CONTEXT[row["code"]]:
            raise ValueError("context summary must be the fixed redacted code summary")
    _privacy(data)
