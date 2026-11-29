"""Cross-field BB-53 monitoring rules; no I/O or producer implementation."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime

SERVICE_TYPES = frozenset(f"bloodbank.system.service.{a}" for a in ("failed", "restarted", "oom_killed"))


def observation_id(ce_type: str, source: dict, source_record_id: str) -> str:
    """Identity excludes windows, delivery count, timestamp and publisher boot."""
    parts = [ce_type, source["host"], source["boot_id"], source["manager"], source["manager_uid"], source_record_id]
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(parts, separators=(",", ":"))))


def batch_id(ce_type: str, observation_ids: list[str]) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([ce_type, sorted(observation_ids)], separators=(",", ":"))))


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


_PRIVATE = re.compile(
    r"(?:https?://|(?:^|[\s\"'])(?:/|~/)|\b(?:bearer|password|passwd|token|secret|api[_-]?key)\b|[\w.+-]+@[\w.-]+\.[a-z]{2,})",
    re.IGNORECASE,
)
_SAFE_CONTEXT = {
    "unit_failed": "Unit failure observed; context withheld.",
    "restart_observed": "Service restart observed; context withheld.",
    "kernel_kill_confirmed": "Kernel victim kill confirmed; context withheld.",
    "oomd_kill_confirmed": "oomd cgroup kill confirmed; context withheld.",
}


def assert_service_observation(envelope: dict) -> None:
    """Called after JSON Schema validation so arithmetic never substitutes shape checks."""
    ce_type = envelope["type"]
    if ce_type not in SERVICE_TYPES:
        return
    data = envelope["data"]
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
        if row["observation_id"] != observation_id(ce_type, data["source"], row["source_record_id"]):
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
    # Context is never raw journal text: fixed safe summaries are the redacted
    # representation. Cardinality and string length are separately schema-bounded.
    for row in data["context"]:
        if row["summary"] != _SAFE_CONTEXT[row["code"]]:
            raise ValueError("context summary must be the fixed redacted code summary")
    def privacy(value):
        if isinstance(value, str) and _PRIVATE.search(value):
            raise ValueError("monitoring payload contains a private-content marker")
        if isinstance(value, dict):
            for key, item in value.items():
                # cgroup is a kernel attribution path, not an arbitrary file path.
                if key == "cgroup" and isinstance(item, str):
                    if not re.fullmatch(r"/(?:[A-Za-z0-9_.@:-]+/)*[A-Za-z0-9_.@:-]+", item):
                        raise ValueError("cgroup must be an observed cgroup identifier")
                    if any(part in {"home", "Users", "tmp", "etc"} for part in item.split("/")):
                        raise ValueError("filesystem path is not cgroup attribution")
                else:
                    privacy(item)
        elif isinstance(value, list):
            for item in value:
                privacy(item)
    privacy(data)
