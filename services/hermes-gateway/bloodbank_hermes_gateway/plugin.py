"""Adapt the pinned Hermes turn-finalizer hooks to one scoped command result."""

from __future__ import annotations

import re
import threading
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from gateway.response_filters import is_intentional_silence_response

from .contract import (
    Invocation,
    RouteInvalid,
    final_answer_event,
    validate_fact,
)
from .execution_state import ExecutionRecord, ExecutionStateStore
from .inbound import pre_gateway_dispatch
from .refusals import provider_failure_reason
from .turn_models import TurnModels


@dataclass
class CommandBinding:
    invocation: Invocation
    digest: str
    store: ExecutionStateStore
    native: tuple[str, str, str] | None = None
    candidate: str | None = None
    candidate_native: tuple[str, str, str] | None = None
    result: ExecutionRecord | None = None
    error: Exception | None = None
    end_flags: tuple[Any, ...] | None = None
    post_seen: bool = False
    post_evidence: tuple[Any, ...] | None = None
    # Provider-outage reason of the root turn's LAST model API call, while that
    # call is the last thing that happened (a later request or a success clears
    # it). Hermes stamps failure_reason on the failed result, but the handler
    # hands the adapter only a reply string, so the per-attempt hook is the
    # narrowest channel that still carries the classifier's verdict.
    provider_failure: str | None = None
    # Which models the root turn called and who replied (data.model_actual).
    models: TurnModels = field(default_factory=TurnModels)
    closed: bool = False
    lock: Any = field(default_factory=threading.RLock)

    def observe(self, phase: str, payload: dict[str, Any]) -> None:
        with self.lock:
            if self.closed or self.error is not None:
                return
            try:
                self._observe(phase, payload)
            except Exception as exc:
                # Hermes swallows observer exceptions. Keep a sticky error for
                # on_processing_complete so a failed capture cannot become ACK.
                self.error = exc
                self.store.poison_capture(
                    command_id=self.invocation.invocation_id, digest=self.digest
                )
                raise

    def _observe(self, phase: str, payload: dict[str, Any]) -> None:
        native = (
            payload.get("session_id"),
            payload.get("turn_id"),
            payload.get("task_id"),
        )
        if phase == "pre":
            if payload.get("platform") != "bloodbank" or payload.get(
                "parent_session_id"
            ):
                return
            if any(not isinstance(value, str) or not value for value in native):
                raise ValueError(
                    "root finalizer must expose native session, turn and task IDs"
                )
            if self.native is None:
                self.native = native
            # Nested invocations inherit the binding but must never replace it.
            return
        # Compaction may rotate the native session during a root turn. Its
        # task/turn remain stable; delegated invocations have their own turn.
        if self.native is None or native[1:] != self.native[1:]:
            return
        if phase in {"api_request", "api_ok"}:
            self.provider_failure = None
            if phase == "api_request":
                self.models.call_started(payload)
            else:
                self.models.call_answered(payload)
            return
        if phase == "api_error":
            self.models.call_failed(payload)
            error = payload.get("error")
            message = error.get("message") if isinstance(error, dict) else None
            self.provider_failure = provider_failure_reason(
                payload.get("reason"), message
            )
            return
        if phase == "post":
            text = payload.get("assistant_response")
            evidence = (text, *native)
            if self.post_seen and evidence != self.post_evidence:
                raise RuntimeError("conflicting final assistant capture")
            self.post_seen = True
            self.post_evidence = evidence
            if not isinstance(text, str) or not text.strip():
                return
            if is_intentional_silence_response(text):
                return
            if not isinstance(native[0], str) or not native[0]:
                raise ValueError("finalizer must expose the observed native session")
            self.candidate = re.sub(r"[\ud800-\udfff]", "\ufffd", text)
            self.candidate_native = native
            return
        flags = tuple(
            payload.get(key) for key in ("completed", "failed", "interrupted")
        )
        if any(type(flag) is not bool for flag in flags):
            raise ValueError("finalizer outcome flags must be explicit booleans")
        reason = payload.get("turn_exit_reason")
        evidence = (*flags, reason, *native)
        if self.end_flags is not None:
            if evidence != self.end_flags:
                raise RuntimeError("conflicting final execution outcome")
            return
        completed, failed, interrupted = flags
        outcome = (
            "cancelled"
            if interrupted
            else "success"
            if completed and not failed
            else "failure"
        )
        events: tuple[dict[str, Any], ...] = ()
        eligible = reason in {
            "text_response(finish_reason=stop)",
            "text_response(finish_reason=end_turn)",
            "text_response(finish_reason=None)",
        }
        if outcome == "success" and eligible and self.candidate is not None:
            assert self.candidate_native is not None
            answer = final_answer_event(
                self.invocation,
                role="assistant",
                final_answer=True,
                text=self.candidate,
                native_session_id=self.candidate_native[0],
                native_turn_id=self.candidate_native[1],
            )
            events = (answer, *events)
        for event in events:
            validate_fact(event)
        self.result = self.store.mark_captured(
            command_id=self.invocation.invocation_id,
            digest=self.digest,
            outcome=outcome,
            events=events,
        )
        self.end_flags = evidence


command_binding: ContextVar[CommandBinding | None] = ContextVar(
    "bloodbank_command_binding", default=None
)


def _observe(phase: str, payload: dict[str, Any]) -> None:
    binding = command_binding.get()
    if binding is not None:
        binding.observe(phase, payload)


def pre_llm_call(**payload: Any) -> None:
    _observe("pre", payload)


def post_llm_call(**payload: Any) -> None:
    _observe("post", payload)


def on_session_end(**payload: Any) -> None:
    _observe("end", payload)


def pre_api_request(**payload: Any) -> None:
    _observe("api_request", payload)


def post_api_request(**payload: Any) -> None:
    _observe("api_ok", payload)


def api_request_error(**payload: Any) -> None:
    _observe("api_error", payload)


class CaptureUnavailable(RouteInvalid):
    reason = "final_answer_capture_unavailable_before_dispatch"


class CapturePlan(NamedTuple):
    # An owning native agent must finalize the turn.
    required: bool
    # The model Hermes resolved for the turn before it runs, when it says so.
    model: str


def prepare_capture(handler: Any, event: Any) -> CapturePlan:
    """Preflight the observer; say what the turn must deliver and its planned model."""
    from gateway.run import _load_gateway_config, _profile_runtime_scope
    from hermes_cli.plugins import discover_plugins, get_plugin_manager
    from hermes_cli.profiles import get_profile_dir
    from hermes_constants import get_hermes_home

    owner = getattr(handler, "__self__", None)
    if owner is None:
        for cell in getattr(handler, "__closure__", ()) or ():
            value = cell.cell_contents
            if callable(getattr(value, "_resolve_session_agent_runtime", None)):
                owner = value
                break
    if owner is None or not callable(
        getattr(owner, "_resolve_session_agent_runtime", None)
    ):
        raise CaptureUnavailable("unsupported Hermes handler capture interface")
    expected_home = get_profile_dir(event.source.profile).resolve()
    multiplex = getattr(owner.config, "multiplex_profiles", False)
    home = (
        owner._resolve_profile_home_for_source(event.source).resolve()
        if multiplex
        else get_hermes_home().resolve()
    )
    if home != expected_home:
        raise CaptureUnavailable("execution home differs from the resolved profile")
    scope = _profile_runtime_scope(home) if multiplex else nullcontext()
    with scope:
        if owner._get_proxy_url():
            raise CaptureUnavailable("proxy runtime has no local final-answer observer")
        config = _load_gateway_config()
        model, runtime = owner._resolve_session_agent_runtime(
            source=event.source, user_config=config
        )
        route = owner._resolve_turn_agent_config(event.text, model, runtime)
        if route["runtime"].get("api_mode") not in {
            "chat_completions", "anthropic_messages", "codex_responses"
        }:
            raise CaptureUnavailable("runtime bypasses the supported finalizer")
        discover_plugins()
        manager = get_plugin_manager()
        for name, callback in (
            ("pre_llm_call", pre_llm_call),
            ("post_llm_call", post_llm_call),
            ("on_session_end", on_session_end),
        ):
            if callback not in manager.iter_hook_callbacks(name):
                # Each multiplexed profile has its own plugin manager and a turn
                # fires hooks on it, so the plugin must be linked into the
                # profile's own plugins dir, not only the launch home (BB-43).
                raise CaptureUnavailable(
                    "resolved profile lacks the final-answer observer: "
                    f"{home / 'plugins' / 'bloodbank-platform'} is not loaded; "
                    "run hermes-plugin/install.sh --links-only, then restart the gateway"
                )
    # Fixture handlers and the owning GatewayRunner use the same hook preflight.
    # Only the owning agent path requires a root finalizer terminal; a Hermes
    # ingress refusal can legitimately answer without starting an agent turn.
    planned = route.get("model")
    return CapturePlan(
        required=callable(getattr(owner, "_run_agent", None)),
        model=planned if isinstance(planned, str) else "",
    )


def register_hooks(ctx: Any) -> None:
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("post_llm_call", post_llm_call)
    ctx.register_hook("on_session_end", on_session_end)
    # Optional observers (not part of the capture preflight): they only name the
    # provider outage behind a turn that ends without a native finalizer.
    ctx.register_hook("pre_api_request", pre_api_request)
    ctx.register_hook("post_api_request", post_api_request)
    ctx.register_hook("api_request_error", api_request_error)
    ctx.register_hook("pre_gateway_dispatch", pre_gateway_dispatch)
