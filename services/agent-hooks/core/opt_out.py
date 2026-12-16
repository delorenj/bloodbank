"""Operator-memory opt-out for bus events: `.no-operator-memory` redacts content.

A `.no-operator-memory` file in a directory, or any ancestor, marks protected
client work (first used for the Curi pilot, whose agreement keeps operator
memory free of Curi content). hook-hub's Hindsight capture, recall and jot flush
skip such sessions (services/hook-hub/hindsight.py `memory_opted_out`); this is
the same check for the bus. Events still flow, so session, turn and tool
lifecycles stay observable, but every field that can carry the client's words
(prompts, replies, tool arguments and output, raw payloads) is emptied before
the envelope is built. Downstream readers of those fields (turn-enricher, the
rollups, the Dev Journal narrator) then never see the content.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

MARKER = ".no-operator-memory"
REDACTED = "[redacted: operator-memory opt-out]"

# Keys whose values can carry the client's words. Lengths and ids stay.
CONTENT_KEYS = frozenset({
    "prompt_text", "reply_text", "arguments", "payload", "result", "output", "tool_output",
    "tool_response", "error", "error_message", "error_text", "message", "content", "summary",
    "stdout", "stderr", "diff", "files_modified", "git_commits",
})


def opted_out(*paths: str | Path | None) -> str:
    """The marker covering any of `paths`, or "" when none does."""
    for raw in paths:
        if not raw:
            continue
        try:
            path = Path(raw).expanduser().resolve()
        except (OSError, ValueError, RuntimeError):
            continue
        for folder in (path, *path.parents):
            try:
                if (folder / MARKER).is_file():
                    return str(folder / MARKER)
            except OSError:
                continue
    return ""


def _empty(value: Any) -> Any:
    if isinstance(value, dict):
        return {}
    if isinstance(value, list):
        return []
    if isinstance(value, str):
        return REDACTED
    return None


def redact(data: Any, *paths: str | Path | None) -> Any:
    """`data` with every content field emptied when a path is covered; else unchanged."""
    if not isinstance(data, dict) or not opted_out(data.get("working_directory"), *paths):
        return data
    out = {key: (_empty(value) if key in CONTENT_KEYS else value) for key, value in data.items()}
    out["content_redacted"] = "operator_memory_opt_out"
    return out
