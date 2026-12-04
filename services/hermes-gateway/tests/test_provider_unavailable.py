"""A turn the model provider could not serve closes as provider_unavailable.

The AutomaticAI auto pool ran dry on 2026-12-03/04 and every turn closed as
hermes_turn_error / native.terminal_missing: the provider cause was lost and
krebs counted an outage as an agent failure. The gateway now names it.
"""
from __future__ import annotations

import pytest
from bloodbank_hermes_gateway.adapter import PROVIDER_UNAVAILABLE_CODE
from bloodbank_hermes_gateway.plugin import (
    api_request_error,
    on_session_end,
    post_api_request,
    post_llm_call,
    pre_api_request,
    pre_llm_call,
)
from bloodbank_hermes_gateway.refusals import provider_failure_reason
from conftest import FixtureRunner
from test_adapter import FakeMessage, make_adapter

NATIVE = dict(session_id="s", turn_id="t", task_id="k", platform="bloodbank")
OTHER = dict(session_id="s2", turn_id="t2", task_id="k2", platform="bloodbank")
NO_ROUTE = (
    "HTTP 429: no eligible route for role subagent: account:insufficient_quota; "
    "account:exhausted:monthly"
)


class OwningRunner(FixtureRunner):
    """A runner with _run_agent: the adapter then requires a native finalizer."""

    async def _run_agent(self, *_args, **_kwargs):  # pragma: no cover - marker only
        raise AssertionError("not called")


def err(reason, message=NO_ROUTE, **native):
    api_request_error(**(native or NATIVE), reason=reason,
                      error={"type": "RateLimitError", "message": message})


async def run_turn(tmp_path, valid_command, script, reply="the provider failed"):
    adapter = make_adapter(tmp_path)

    async def execute(_event):
        pre_llm_call(**NATIVE, parent_session_id="")
        script()
        return reply

    adapter.set_message_handler(OwningRunner(execute).handle_message)
    message = FakeMessage(valid_command)
    await adapter._handle_broker_message(message)
    assert message.acked == 1 and message.nacked == 0
    row = adapter.execution_state.get(valid_command["command_id"])
    assert row is not None and row.outcome == "failure"
    fact = row.terminal_events[0]
    assert fact["type"] == "bloodbank.agent.invocation.failed"
    return row, fact["data"]


@pytest.mark.parametrize("reason", [
    "rate_limit", "upstream_rate_limit", "billing", "billing_unverified",
    "overloaded", "server_error", "timeout",
])
@pytest.mark.asyncio
async def test_missing_terminal_after_provider_error_is_provider_unavailable(
    tmp_path, valid_command, reason
):
    def script():
        pre_api_request(**NATIVE)
        err(reason)

    row, data = await run_turn(tmp_path, valid_command, script)
    assert row.failure_code == PROVIDER_UNAVAILABLE_CODE == "provider_unavailable"
    assert data["error_code"] == "provider_unavailable"
    assert data["failure_reason"] == reason
    assert data["refusal"] == "native.terminal_missing"
    assert "provider was unavailable" in data["error_message"]


@pytest.mark.asyncio
async def test_native_failed_finalizer_after_provider_error_is_provider_unavailable(
    tmp_path, valid_command
):
    def script():
        pre_api_request(**NATIVE)
        err("rate_limit")
        on_session_end(**NATIVE, completed=False, failed=True, interrupted=False,
                       turn_exit_reason="max_retries_exhausted")

    row, data = await run_turn(tmp_path, valid_command, script)
    assert row.capture_outcome == "failure"
    assert data["error_code"] == "provider_unavailable"
    assert data["failure_reason"] == "rate_limit"
    assert data["refusal"] == "native.failed"


@pytest.mark.asyncio
async def test_unclassified_no_eligible_route_text_is_provider_unavailable(
    tmp_path, valid_command
):
    def script():
        pre_api_request(**NATIVE)
        err("unknown")

    _row, data = await run_turn(tmp_path, valid_command, script)
    assert data["error_code"] == "provider_unavailable"
    assert data["failure_reason"] == "insufficient_quota"


@pytest.mark.parametrize("reason", [
    "auth", "auth_permanent", "model_not_found", "content_policy_blocked",
    "context_overflow", "format_error",
])
@pytest.mark.asyncio
async def test_non_provider_reasons_keep_hermes_turn_error(tmp_path, valid_command, reason):
    def script():
        pre_api_request(**NATIVE)
        err(reason, message="bad request")

    row, data = await run_turn(tmp_path, valid_command, script)
    assert row.failure_code == data["error_code"] == "hermes_turn_error"
    assert "failure_reason" not in data


@pytest.mark.asyncio
async def test_classified_auth_is_not_promoted_by_quota_text(tmp_path, valid_command):
    def script():
        pre_api_request(**NATIVE)
        err("auth", message=NO_ROUTE)

    _row, data = await run_turn(tmp_path, valid_command, script)
    assert data["error_code"] == "hermes_turn_error"


@pytest.mark.asyncio
async def test_recovered_provider_error_does_not_name_a_later_failure(
    tmp_path, valid_command
):
    def script():
        pre_api_request(**NATIVE)
        err("rate_limit")
        pre_api_request(**NATIVE)  # the retry
        post_api_request(**NATIVE)  # ... succeeded; the turn died for another reason

    _row, data = await run_turn(tmp_path, valid_command, script)
    assert data["error_code"] == "hermes_turn_error"
    assert "failure_reason" not in data


@pytest.mark.asyncio
async def test_a_retry_after_the_error_clears_it(tmp_path, valid_command):
    def script():
        pre_api_request(**NATIVE)
        err("rate_limit")
        pre_api_request(**NATIVE)  # the turn was interrupted before the retry answered

    _row, data = await run_turn(tmp_path, valid_command, script)
    assert data["error_code"] == "hermes_turn_error"


@pytest.mark.asyncio
async def test_a_delegated_turns_provider_error_never_names_the_root(
    tmp_path, valid_command
):
    def script():
        pre_api_request(**NATIVE)
        pre_api_request(**OTHER)
        err("rate_limit", **OTHER)

    _row, data = await run_turn(tmp_path, valid_command, script)
    assert data["error_code"] == "hermes_turn_error"


@pytest.mark.parametrize("reply, reason", [
    ("⏱️ The AI model service is rate-limiting requests. Wait a moment, then use /retry.",
     "rate_limit"),
    ("⚠️ The AI model service kept failing. Use /retry to try again, or /model to "
     "switch models.", "server_error"),
    ("⚠️ The AI model service isn't reachable right now", "timeout"),
])
@pytest.mark.asyncio
async def test_provider_error_notice_is_provider_unavailable(
    tmp_path, valid_command, reply, reason
):
    adapter = make_adapter(tmp_path)

    async def execute(_event):
        return reply  # no native turn ran: Hermes answered with its notice

    adapter.set_message_handler(FixtureRunner(execute).handle_message)
    message = FakeMessage(valid_command)
    await adapter._handle_broker_message(message)
    row = adapter.execution_state.get(valid_command["command_id"])
    data = row.terminal_events[0]["data"]
    assert row.failure_code == data["error_code"] == "provider_unavailable"
    assert data["failure_reason"] == reason
    assert data["refusal"].startswith("gateway.errors.")


@pytest.mark.asyncio
async def test_auth_notice_after_provider_error_stays_hermes_turn_error(
    tmp_path, valid_command
):
    adapter = make_adapter(tmp_path)

    async def execute(_event):
        pre_llm_call(**NATIVE, parent_session_id="")
        pre_api_request(**NATIVE)
        err("rate_limit")
        return "⚠️ Sign-in to the AI model service failed."

    adapter.set_message_handler(FixtureRunner(execute).handle_message)
    message = FakeMessage(valid_command)
    await adapter._handle_broker_message(message)
    row = adapter.execution_state.get(valid_command["command_id"])
    assert row.failure_code == "hermes_turn_error"


def test_provider_failure_reason_contract():
    assert provider_failure_reason("rate_limit") == "rate_limit"
    assert provider_failure_reason("billing_unverified") == "billing_unverified"
    assert provider_failure_reason("unknown", NO_ROUTE) == "insufficient_quota"
    assert provider_failure_reason(None, "no eligible fast route") == "no_eligible_route"
    for reason in ("auth", "auth_permanent", "model_not_found",
                   "content_policy_blocked", "context_overflow"):
        assert provider_failure_reason(reason, NO_ROUTE) is None
    assert provider_failure_reason("unknown", "something else") is None
