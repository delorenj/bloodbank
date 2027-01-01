"""Hermes agent adapter for the canonical Bloodbank hook publisher.

Encapsulates Hermes-specific payload flattening (lifting ``extra``), session
path (HERMES_HOME-aware), correlation-id preference (Hermes-provided
session_id), and data shaping.  Behavioral source of truth: the original
``hermes/publish.py`` (now a thin wrapper).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from core.session import SessionState

from .base import ClientAdapter

_HERMES_STATE_DIR = Path(
    os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")
)


class HermesAdapter(ClientAdapter):
    name = "hermes"
    source = "urn:33god:agent:hermes"
    # Attributed per PROFILE, not just "hermes-agent". The bare value left
    # 29,681 hook events in 7 days unattributable across a 23-PM fleet -- you
    # could see that Hermes was busy but never WHICH agent. The gateway path
    # already stamped `hermes-agent:{profile}` (contract.py:328); the hook path
    # never did, and HERMES_HOME names the profile in every hermes process.
    @property
    def producer(self) -> str:                     # type: ignore[override]
        profile = os.path.basename(
            os.environ.get("HERMES_HOME", "").rstrip("/")
        )
        # ~/.hermes itself is the home of the profile Hermes calls "default".
        if profile == ".hermes":
            profile = "default"
        return f"hermes-agent:{profile}" if profile else "hermes-agent"
    service = "hermes-hooks"
    actor_base = {
        "type": "agent_cli",
        "agent_id": "bloodbank.agent.hermes",
        "cli": "hermes",
        "provider": None,
        "model": None,
    }
    nats_client_name = "hermes-hooks-bridge"
    session_file = _HERMES_STATE_DIR / "bloodbank-session.json"
    sessions_dir = None
    error_log = None

    default_map = {
        "on_session_start": ("bloodbank.agent.session.started", "session"),
        "on_session_end": ("bloodbank.conversation.turn.completed", "thread"),
        "on_session_finalize": ("bloodbank.agent.session.ended", "session"),
        "pre_llm_call": ("bloodbank.conversation.turn.started", "thread"),
        "pre_tool_call": ("bloodbank.agent.tool.requested", "invocation"),
        "post_tool_call": ("bloodbank.agent.tool.completed", "invocation"),
        "subagent_stop": ("bloodbank.agent.invocation.completed", "invocation"),
    }

    @property
    def agent_dir(self) -> Path:
        return Path(__file__).resolve().parent.parent / "hermes"

    def resolve_hook_name(self, argv: list[str], payload: Any) -> str | None:
        if len(argv) > 1 and argv[1].strip():
            return argv[1].strip()
        if isinstance(payload, dict):
            v = payload.get("hook_event_name")
            return v.strip() if isinstance(v, str) and v.strip() else None
        return None

    def get_correlation_id(self, session: SessionState, payload: Any) -> str:
        return super().get_correlation_id(session, payload)

    def get_causation_id(
        self,
        session: SessionState,
        ce_type: str,
        hook_name: str,
        correlation_id: str,
    ) -> str:
        if ce_type == "bloodbank.agent.session.started":
            return correlation_id
        return session.last_event_id or correlation_id

    def get_event_id(
        self, session: SessionState, ce_type: str, correlation_id: str
    ) -> str | None:
        if ce_type == "bloodbank.agent.session.started":
            return correlation_id
        return None

    def get_actor(self, payload: Any) -> dict[str, Any]:
        actor = dict(self.actor_base)
        flat = _flatten(payload) if isinstance(payload, dict) else {}
        actor["model"] = _model(flat)
        return actor

    def shape_data(
        self,
        session: SessionState,
        ce_type: str,
        hook_name: str,
        payload: Any,
        argv: list[str],
    ) -> dict[str, Any]:
        flat = _flatten(payload) if isinstance(payload, dict) else {}
        correlation = self.native_session_id(payload) or session.session_id
        raw = {"payload": payload}
        # The agent's cwd, on EVERY event -- not just session.started, and not
        # os.getcwd(). Hermes runs under systemd, so the hook process's cwd is
        # the unit's, not the agent's; the real one is in the payload and was
        # simply never promoted. Consumers that attribute an event to a repo read
        # data.working_directory, so without this the entire fleet is invisible
        # to them: Deckard logged "event REFUSED: ... carries no
        # working_directory" and dropped 16,014 events over three days.
        cwd = _value(flat, "cwd", "working_directory") or os.getcwd()

        if ce_type == "bloodbank.conversation.turn.started":
            # Extract the user prompt so subscribers (compressors, sidecars,
            # roll-up summarizers) can read what was actually said without
            # hitting Hindsight. Hermes' pre_llm_call hook carries it as
            # `user_message` (under `extra`), while older / operator payloads
            # use `prompt` or `user_input`.
            prompt_text = str(
                _value(
                    flat,
                    "user_message",
                    "prompt",
                    "user_input",
                    "user_prompt",
                    "message",
                    "content",
                )
                or ""
            )
            data_out = {
                "thread_id": correlation,
                "turn_id": self.native_turn_id(payload) or session.current_turn_id,
                "prompt_text": prompt_text,
                "prompt_length": len(prompt_text.encode("utf-8")),
                "working_directory": cwd,
            }
            # `user_message` is the key the hook-hub normalized shape uses
            # (concerns.normalized); promote it alongside prompt_text so
            # downstream consumers need no Hermes-specific lookup.
            if prompt_text:
                data_out["user_message"] = prompt_text
            return {**data_out, **raw}

        if ce_type == "bloodbank.conversation.turn.completed":
            outcome = "canceled" if flat.get("interrupted") else "failed" if flat.get("failed") else "completed"
            # The agent's final reply for this turn — subscribers need the
            # actual response, not just the outcome label. Hermes' on_session_end
            # (fired once per turn by turn_finalizer) carries it as
            # `final_response` (hermes-agent 1a046ce7be); the other keys cover
            # operator-written hooks and other harness dialects.
            reply_text = str(
                _value(flat, "final_response", "last_assistant_message", "assistant_message", "response", "reply", "output", "result") or ""
            )
            data_out = {"thread_id": correlation,
                    "turn_id": self.native_turn_id(payload) or session.current_turn_id,
                    "outcome": outcome,
                    "reply_text": reply_text,
                    "reply_length": len(reply_text.encode("utf-8")),
                    "working_directory": cwd}
            # Promote explicit user-facing delivery markers when the native
            # payload carries them (delivered/user_facing truthy, or
            # deliverables/attachments lists). The artifact sidecar's
            # conversation_reply_delivered gate reads exactly these keys;
            # without a marker the reply stays process, never a deliverable.
            data_out.update(_delivered_markers(payload, flat))
            # Operator policy (2026-12-04, replaces the 2026-10-17 blanket
            # `delivered: true`): a Hermes reply is conversation, not an
            # artifact. Marking every completed reply delivered turned ~87% of
            # all artifacts into chat replies and parked ~1,400 of them as
            # unattributable holds. What a Hermes turn DOES deliver is a file:
            # the `MEDIA:<absolute path>` tokens the gateway sends as
            # attachments. Those become `deliverables` (the sidecar reads the
            # real bytes under its capture-roots policy); the reply text stays
            # process. A subagent handing a result to its parent delivers
            # nothing to a person.
            if outcome == "completed" and _value(flat, "platform") != "subagent":
                media = _media_paths(reply_text)
                if media and "deliverables" not in data_out:
                    data_out["deliverables"] = media
            return {**data_out, **raw}

        if ce_type == "bloodbank.agent.session.started":
            return {
                "session_id": correlation,
                "working_directory": cwd,
                **raw,
            }

        if ce_type == "bloodbank.agent.session.ended":
            return {
                "session_id": correlation,
                "end_reason": _value(flat, "reason", "end_reason"),
                "working_directory": cwd,
                **raw,
            }

        if ce_type == "bloodbank.agent.tool.requested":
            call_id = _tool_call_id(correlation, flat)
            return {
                "invocation_id": correlation,
                "tool_call_id": call_id,
                **_parent_call(call_id),
                "tool_name": _tool_name(flat),
                "arguments": _tool_arguments(flat) or {},
                "working_directory": cwd,
                **raw,
            }

        if ce_type == "bloodbank.agent.tool.completed":
            call_id = _tool_call_id(correlation, flat)
            data_out = {
                "invocation_id": correlation,
                "tool_call_id": call_id,
                **_parent_call(call_id),
                "tool_name": _tool_name(flat),
                "outcome": _outcome(flat),
                "working_directory": cwd,
            }
            # Hermes post_tool_call payloads carry the call's arguments as
            # `tool_input` (shell_hooks wire) and the raw result; completed
            # events previously published neither, so downstream consumers
            # (artifact sidecar) saw tool_name/outcome/cwd only. Promote
            # both, additively; both are absent-safe.
            arguments = _tool_arguments(flat)
            if arguments:
                data_out["arguments"] = arguments
            result = _value(flat, "result", "tool_response", "tool_output")
            if result is not None:
                data_out["result"] = result
            data_out.update(_delivered_markers(payload, flat))
            return {**data_out, **raw}

        if ce_type == "bloodbank.agent.invocation.completed":
            return {
                # The child that ended, under the id its start was published with.
                "invocation_id": str(_value(flat, "child_session_id") or correlation),
                "stop_reason": _value(flat, "reason", "stop_reason") or "completed",
                **raw,
            }

        if ce_type == "bloodbank.agent.invocation.started":
            return {"invocation_id": str(_value(flat, "child_session_id") or correlation),
                    "parent_invocation_id": correlation, "working_directory": cwd, **raw}

        return raw


def _flatten(payload: dict) -> dict:
    if not isinstance(payload, dict):
        return {}
    merged = dict(payload.get("extra") or {})
    merged.update({k: v for k, v in payload.items() if k != "extra"})
    return merged


def _value(payload: dict, *keys: str) -> Any:
    for k in keys:
        if payload.get(k) not in (None, ""):
            return payload[k]
    return None


def _model(payload: dict) -> Any:
    return _value(payload, "model", "model_name") or os.environ.get("HERMES_MODEL") or None


# Hermes (shell_hooks wire, agent/shell_hooks.py _payload_fields) sends the
# tool call arguments as `tool_input` — top-level on the payload for tool
# events, landing under `extra` for kwargs the bridge did not promote. The
# earlier shape read only `arguments`, which post_tool_call payloads NEVER
# carry: every completed write event reached the bus with empty arguments.
_TOOL_ARGUMENT_KEYS = ("tool_input", "arguments", "toolInput", "args")


def _tool_arguments(payload: dict) -> Any:
    """The tool call's argument object, or {} when the payload carries none."""
    value = _value(payload, *_TOOL_ARGUMENT_KEYS)
    if isinstance(value, dict):
        return value
    return {}


_MEDIA_TOKEN = re.compile(r"MEDIA:(/[^\s|)\]\"'`]+)")


def _media_paths(reply_text: str) -> list[str]:
    """Absolute file paths a Hermes reply delivers as attachments, in order, deduped.

    The gateway's attachment syntax is `MEDIA:<absolute path>` inside the
    final response; the artifact sidecar parses the same token shape
    (discovery._MEDIA_PATH_RE).
    """
    seen: list[str] = []
    for match in _MEDIA_TOKEN.finditer(reply_text or ""):
        path = match.group(1).rstrip(".,;:")
        if path not in seen:
            seen.append(path)
    return seen


def _delivered_markers(payload: dict, flat: dict) -> dict[str, Any]:
    """User-facing delivery markers lifted from the native Hermes payload.

    Hermes does not name deliverables in its hook payload today; when it (or
    an operator-written hook) starts to, `delivered` / `user_facing` /
    `deliverables` / `attachments` are the keys this adapter promotes, so the
    artifact sidecar's explicit delivery gate has a real producer to read.
    Only explicit native truth is promoted — never inferred from content.
    """
    markers: dict[str, Any] = {}
    for key in ("delivered", "user_facing"):
        value = _value(flat, key) if isinstance(flat, dict) else None
        value = value if value is not None else _value(payload, key)
        if value is True:
            markers[key] = True
    for key in ("deliverables", "attachments"):
        value = _value(flat, key) if isinstance(flat, dict) else None
        value = value if value is not None else _value(payload, key)
        if isinstance(value, (list, tuple)) and value:
            markers[key] = list(value)
    return markers


def _tool_name(payload: dict) -> str:
    v = _value(payload, "tool_name", "tool", "name")
    if isinstance(v, dict):
        v = v.get("name")
    return str(v or "unknown")


def _tool_call_id(session_id: str, payload: dict) -> str:
    """Hermes' own call id, always preferred. Since DW-56 that includes a call an execute_code
    script makes (`<outer id>#nested-<n>`, on both pre and post). The input-hash fallback is for an
    id-less call only (older Hermes, a caller with no enclosing call): it pairs requested with
    completed, but two identical calls in one session share it."""
    v = _value(payload, "tool_call_id", "tool_use_id", "id")
    if isinstance(v, str) and v:
        return v
    seed = f"{session_id}:{_tool_name(payload)}:{json.dumps(payload.get('tool_input'), sort_keys=True, default=str)}"
    return hashlib.sha1(seed.encode("utf-8"), usedforsecurity=False).hexdigest()[:32]


# The two ids Hermes derives for a call made beneath another one: `<outer>#nested-<n>` (a call an
# execute_code script makes, model_tools.enclosing_tool_call) and `<outer>#<position>` (a
# connector batch entry, tools/connectors/dispatch.py). Greedy, so the parent is the nearest one.
_DERIVED_CALL_ID = re.compile(r"^(?P<parent>.+)#(?:nested-\d+|\d+)$")


def _parent_call(call_id: str) -> dict[str, str]:
    """`{"parent_tool_call_id": <outer id>}` for a Hermes-derived id, else nothing."""
    match = _DERIVED_CALL_ID.match(call_id or "")
    return {"parent_tool_call_id": match.group("parent")} if match else {}


def _outcome(payload: dict) -> str:
    if payload.get("is_error") or payload.get("error"):
        return "error"
    if str(payload.get("status", "")).lower() in {"error", "failed", "failure", "blocked"}:
        return "error"
    res = payload.get("result")
    if isinstance(res, dict) and (res.get("error") or res.get("is_error")):
        return "error"
    if isinstance(res, str) and res.lstrip().startswith("{"):
        try:
            j = json.loads(res)
        except json.JSONDecodeError:
            j = None
        if isinstance(j, dict) and (j.get("error") or j.get("is_error")):
            return "error"
    return "success"
