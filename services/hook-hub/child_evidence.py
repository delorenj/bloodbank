"""Allowlisted child-process evidence; never persist diagnostic text."""
from __future__ import annotations

from typing import Any

FAILURE_CATEGORIES = frozenset({
    "connection", "timeout", "server", "malformed_response", "validation", "unknown",
})
CHILD_STATES = frozenset({
    "exited", "terminated", "wrapper_deadline", "spawn_failed", "not_started", "unknown",
})


def child_evidence(value: dict[str, Any]) -> dict[str, Any]:
    """Select bounded values at both metadata intake and journal write boundaries.

    Null means unavailable, including legacy rows. A deadline is not a measured
    child exit. Negative return codes are observed signal termination on POSIX.
    """
    state = value.get("child_state")
    state = state if isinstance(state, str) and state in CHILD_STATES else None
    code = value.get("child_exit_code")
    if type(code) is not int or not -255 <= code <= 255:
        code = None
    if state not in {"exited", "terminated"}:
        code = None
    if code is not None and ((state == "exited" and code < 0) or (state == "terminated" and code >= 0)):
        code = None
    category = value.get("failure_category")
    category = category if isinstance(category, str) and category in FAILURE_CATEGORIES else None
    return {"child_state": state, "child_exit_code": code, "failure_category": category}
