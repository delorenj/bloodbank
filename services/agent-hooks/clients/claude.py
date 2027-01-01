"""Claude Code adapter for the canonical Bloodbank hook publisher.

Encapsulates Claude Code-specific payload reading, data shaping, session
paths, and actor defaults.  Behavioral source of truth: the original
``claude/publish.py`` (now a thin wrapper).
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from core.session import (
    SessionState,
    git_branch,
    git_commits_since,
    git_files_modified,
    git_remote,
    git_status_word,
)

from .base import ClientAdapter, last_assistant_text_from_transcript, reply_fields

_CLAUDE_STATE_DIR = Path.home() / ".claude"


class ClaudeAdapter(ClientAdapter):
    name = "claude"
    source = "urn:33god:agent:claude-code"
    producer = "claude-code"
    service = "claude-code"
    actor_base = {
        "type": "agent_cli",
        "agent_id": "bloodbank.agent.claude",
        "cli": "claude",
        "provider": "anthropic",
        "model": None,
    }
    nats_client_name = "agent-hooks-claude"
    session_file = _CLAUDE_STATE_DIR / "bloodbank-session.json"
    sessions_dir = _CLAUDE_STATE_DIR / "bloodbank-sessions"
    error_log = _CLAUDE_STATE_DIR / "bloodbank-sessions" / "publish-errors.log"

    default_map = {
        "session-start": ("bloodbank.agent.session.started", "session"),
        "session-end": ("bloodbank.agent.session.ended", "session"),
        "session-stop": ("bloodbank.agent.session.ended", "session"),
        "Stop": ("bloodbank.conversation.turn.completed", "thread"),
        "SessionEnd": ("bloodbank.agent.session.ended", "session"),
        "prompt-submitted": ("bloodbank.conversation.turn.started", "thread"),
        "tool-request": ("bloodbank.agent.tool.requested", "invocation"),
        "tool-action": ("bloodbank.agent.tool.completed", "invocation"),
        "subagent-stopped": ("bloodbank.agent.invocation.completed", "invocation"),
        # The turn itself died -- a 4xx, a rate limit, out of tokens. Distinct
        # from a failed TOOL, which is ordinary and must not be reported as an
        # outage. Without this the bus carried no failure signal at all, so no
        # consumer could ever show an errored agent.
        "stop-failure": ("bloodbank.agent.invocation.failed", "invocation"),
    }

    @property
    def agent_dir(self) -> Path:
        return Path(__file__).resolve().parent.parent / "claude"

    def skip_reason(self, ce_type: str, payload: Any) -> str | None:
        # Claude Code runs side agents of its own and fires SubagentStop for them, never SubagentStart (BB-133).
        # They have an empty agent_type and no transcript file; every agent somebody asked for names its type.
        if (ce_type == "bloodbank.agent.invocation.completed" and isinstance(payload, dict)
                and payload.get("agent_type") == ""):
            return "internal_side_agent"
        return None

    def attended(self) -> bool:
        # Claude Code sets this itself in every session: "1" at a prompt box, "0" for `claude -p`, also when one
        # session starts the other.
        return os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "1"

    def shape_data(
        self,
        session: SessionState,
        ce_type: str,
        hook_name: str,
        payload: Any,
        argv: list[str],
    ) -> dict[str, Any]:
        cwd = os.getcwd()

        if ce_type == "bloodbank.agent.session.started":
            return {
                "session_id": session.session_id,
                "working_directory": cwd,
                "git_branch": git_branch(cwd),
                "git_remote": git_remote(cwd),
                "started_at": session.started_at,
            }

        if ce_type == "bloodbank.agent.session.ended":
            end_reason = (payload.get("reason") or payload.get("end_reason")
                          or (argv[2] if len(argv) > 2 else "user_stop"))
            try:
                started = datetime.fromisoformat(
                    session.started_at.replace("Z", "+00:00")
                )
                duration = int(
                    (datetime.now(started.tzinfo) - started).total_seconds()
                )
            except (ValueError, TypeError):
                duration = 0
            return {
                "session_id": session.session_id,
                "end_reason": end_reason,
                "duration_seconds": duration,
                "total_turns": session.conversation_turn_number,
                "tools_used": session.tools_used,
                "files_modified": git_files_modified(cwd),
                "git_commits": git_commits_since(session.started_at, cwd),
                "final_status": "success",
                "working_directory": cwd,
                "git_branch": git_branch(cwd),
            }

        if ce_type == "bloodbank.conversation.turn.started":
            prompt_text = str(payload.get("prompt", ""))
            turn_id = self.native_turn_id(payload) or session.current_turn_id
            return {
                "thread_id": session.session_id,
                "turn_id": turn_id,
                "prompt_text": prompt_text,
                "prompt_length": len(prompt_text.encode("utf-8")),
                "working_directory": cwd,
                "git_branch": git_branch(cwd),
            }

        if ce_type == "bloodbank.conversation.turn.completed":
            data = {"thread_id": session.session_id,
                    "turn_id": self.native_turn_id(payload) or session.current_turn_id,
                    "outcome": "failed" if payload.get("error") else "completed",
                    "working_directory": cwd}
            # The assistant's final reply. Claude Code's Stop payload carries
            # it as last_assistant_message; older builds only point at the
            # transcript, so tail-read that (bounded, fail-open).
            reply = payload.get("last_assistant_message")
            if not isinstance(reply, str) or not reply.strip():
                reply = last_assistant_text_from_transcript(payload.get("transcript_path"))
            data.update(reply_fields(reply))
            return data

        if ce_type == "bloodbank.agent.tool.requested":
            tool_name = str(payload.get("tool_name", "unknown"))
            tool_input = payload.get("tool_input") or {}
            turn_number = session.turn_number + 1
            return {
                "invocation_id": session.session_id,
                "tool_call_id": payload.get("tool_use_id") or payload.get("tool_call_id") or _tool_call_id(session, tool_name, turn_number),
                "tool_name": tool_name,
                "arguments": tool_input,
                "working_directory": cwd,
                "git_branch": git_branch(cwd),
                "turn_number": turn_number,
            }

        if ce_type == "bloodbank.agent.tool.completed":
            tool_name = str(payload.get("tool_name", "unknown"))
            tool_input = payload.get("tool_input") or {}
            turn_number = session.turn_number + 1
            outcome = _tool_outcome(payload)
            data = {
                "invocation_id": session.session_id,
                "tool_call_id": payload.get("tool_use_id") or payload.get("tool_call_id") or _tool_call_id(session, tool_name, turn_number),
                "tool_name": tool_name,
                "arguments": tool_input,
                "outcome": outcome,
                "working_directory": cwd,
                "git_branch": git_branch(cwd),
                "git_status": git_status_word(cwd),
                "turn_number": turn_number,
            }
            # Carry the failure text on failures only. `result` is already in
            # tool.completed.json as an open shape, so this needs no schema
            # change; see _tool_error_text for why it is worth the bytes.
            if outcome == "error":
                error_text = _tool_error_text(payload)
                if error_text:
                    data["result"] = error_text
            return data

        if ce_type == "bloodbank.agent.invocation.completed":
            return {
                # The subagent that ended, under the id its start was published with.
                "invocation_id": str(payload.get("agent_id") or session.session_id),
                "stop_reason": "completed",
                "working_directory": cwd,
            }

        if ce_type == "bloodbank.agent.invocation.started":
            return {"invocation_id": str(payload.get("agent_id") or session.session_id),
                    "parent_invocation_id": session.session_id, "working_directory": cwd}

        if ce_type == "bloodbank.agent.invocation.failed":
            # `invocation_id` is required by invocation.failed.json. Data-level
            # schema validation is off at hook time and ON in CI, so omitting it
            # would publish fine on this machine and fail the build.
            return {
                "invocation_id": session.session_id,
                "stop_reason": "failed",
                "working_directory": cwd,
            }

        return {"payload": payload}

    def before_publish(
        self, session: SessionState, ce_type: str, payload: Any, argv: list[str]
    ) -> None:
        if ce_type == "bloodbank.agent.tool.completed":
            session.bump_tool(str(payload.get("tool_name", "unknown")))

    def post_publish(
        self, session: SessionState, ce_type: str, payload: Any, argv: list[str]
    ) -> None:
        return None

    def after_publish_attempt(
        self,
        session: SessionState,
        ce_type: str,
        payload: Any,
        argv: list[str],
        *,
        published: bool,
    ) -> None:
        if ce_type == "bloodbank.agent.session.ended" and self.sessions_dir:
            session.archive(self.sessions_dir)


def _tool_call_id(session: SessionState, tool_name: str, turn_number: int) -> str:
    seed = f"{session.session_id}:{turn_number}:{tool_name}"
    return hashlib.sha1(seed.encode("utf-8"), usedforsecurity=False).hexdigest()[:32]


def _tool_outcome(payload: dict) -> str:
    if isinstance(payload, dict):
        if payload.get("is_error") or payload.get("hook_event_name") == "PostToolUseFailure":
            return "error"
        resp = payload.get("tool_response") or payload.get("tool_result")
        if isinstance(resp, dict) and (resp.get("error") or resp.get("is_error")):
            return "error"
    return "success"


# Max characters of failure text carried on a tool.completed event.
# Deliberately small: this rides on every failed tool call fleet-wide, and the
# point is the first line of the traceback / stderr, not the whole log.
_ERROR_TEXT_MAX = 600


def _tool_error_text(payload: dict) -> str | None:
    """The WHY behind outcome='error', truncated.

    Added 2026-09-24. A memory audit found that of 9,765 error-bearing
    tool.completed events, ZERO carried any error text -- `result` is populated
    on 1.95% of the corpus overall and on none of the failures. The consequence
    is that any narrative built from these events can say WHERE something broke
    and never WHY, which throws away negative knowledge ("X did not work,
    because Y") -- the most durable and least recoverable thing a work log holds.

    Errors only, and capped: a full tool result on every call is what made this
    field too expensive to carry in the first place.
    """
    if not isinstance(payload, dict):
        return None

    candidates = (
        payload.get("error"),
        payload.get("tool_response"),
        payload.get("tool_result"),
    )
    for cand in candidates:
        text: str | None = None
        if isinstance(cand, str):
            text = cand
        elif isinstance(cand, dict):
            for key in ("error", "stderr", "message", "content", "output", "stdout"):
                val = cand.get(key)
                if isinstance(val, str) and val.strip():
                    text = val
                    break
        elif isinstance(cand, list):
            parts = [
                blk.get("text")
                for blk in cand
                if isinstance(blk, dict) and isinstance(blk.get("text"), str)
            ]
            if parts:
                text = "\n".join(parts)
        if text and text.strip():
            text = text.strip()
            return text if len(text) <= _ERROR_TEXT_MAX else text[:_ERROR_TEXT_MAX] + "…[truncated]"
    return None
