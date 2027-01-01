"""The terminal fact names the models that really answered the turn (BB-31).

On 2026-10-22 a turn asked for one model, the provider refused it, Hermes
answered with its fallback, and the completed fact still claimed the first one.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from bloodbank_hermes_gateway.plugin import (
    api_request_error,
    post_api_request,
    pre_api_request,
    pre_llm_call,
)
from bloodbank_hermes_gateway.turn_models import TurnModels, same_model
from conftest import FixtureRunner
from jsonschema import Draft202012Validator
from test_adapter import FakeMessage, completed_fact, lane, make_adapter, make_timeout_adapter, memo_command

NATIVE = dict(session_id="s", turn_id="t", task_id="k", platform="bloodbank")
CHILD = dict(session_id="s2", turn_id="t2", task_id="k2", platform="bloodbank")
WANTED = "automaticai/personal/claude-sonnet-5.5"
SCHEMA = Path(__file__).parents[3] / "schemas/bloodbank/agent/invocation.completed.json"


def call(model, provider="automaticai", *, error=None, chars=12, tools=0, reported=None, native=NATIVE):
    route = dict(model=model, provider=provider)
    pre_api_request(**native, **route)
    if error:
        api_request_error(**native, **route, reason=error, error={"type": "E", "message": "no"})
    else:
        post_api_request(**native, **route, response_model=reported or model,
                         assistant_content_chars=chars, assistant_tool_call_count=tools)


async def run(adapter, command, script, **kwargs):
    async def execute(_event):
        pre_llm_call(**NATIVE, parent_session_id="")
        script()
        return "done"

    adapter.set_message_handler(FixtureRunner(execute).handle_message)
    message = FakeMessage(command)
    await adapter._handle_broker_message(message, **kwargs)
    assert message.acked == 1
    data = completed_fact(adapter, command)["data"]
    field = json.loads(SCHEMA.read_text())["properties"]["data"]["properties"]["model_actual"]
    Draft202012Validator(field).validate(data.get("model_actual"))
    return data


@pytest.mark.asyncio
async def test_a_fallback_turn_names_the_model_that_answered(tmp_path, valid_command):
    adapter = make_timeout_adapter(tmp_path, timeout=5)
    command = memo_command(valid_command, "memo-fallback", model=WANTED)

    def script():
        call(WANTED, error="format_error")
        call("glm-5.3", "zai", chars=0, tools=1)
        call("automaticai/auto", native=CHILD)  # a delegated agent is not this turn
        call("glm-5.3", "zai")

    data = await run(adapter, command, script, lane=lane(adapter, "interactive"))
    assert data["model_override"] == {"requested": WANTED, "applied": True}
    assert data["model_actual"] == {
        "requested": WANTED,
        "answered": [{"model": "glm-5.3", "provider": "zai", "calls": 2}],
        "fallback": True,
        "fallbacks": [{"from": WANTED, "from_provider": "automaticai", "to": "glm-5.3",
                       "to_provider": "zai", "reason": "format_error"}],
    }


@pytest.mark.asyncio
async def test_a_normal_turn_says_no_fallback(tmp_path, valid_command):
    adapter = make_adapter(tmp_path)

    def script():
        call("automaticai/auto", error="timeout")  # retried on the same model
        call("automaticai/auto")

    data = await run(adapter, valid_command, script)
    assert "model_override" not in data
    assert data["model_actual"] == {
        "answered": [{"model": "automaticai/auto", "provider": "automaticai", "calls": 1}],
        "fallback": False,
    }


@pytest.mark.asyncio
async def test_a_turn_that_called_no_model_says_nothing(tmp_path, valid_command):
    data = await run(make_adapter(tmp_path), valid_command, lambda: None)
    assert "model_actual" not in data


def test_a_turn_that_starts_on_another_model_is_a_fallback():
    models = TurnModels(requested=WANTED)
    models.call_started({"model": "kimi-2.8", "provider": "kimi"})
    data = models.as_data()
    assert data["answered"] == [] and data["fallback"] is True
    assert data["fallbacks"] == [
        {"from": WANTED, "to": "kimi-2.8", "to_provider": "kimi", "reason": "before_first_call"}
    ]


def test_an_empty_reply_is_not_an_answer_and_explains_the_switch():
    models = TurnModels()
    for model, chars in (("a", 0), ("b", 5)):
        models.call_started({"model": model})
        models.call_answered({"model": model, "assistant_content_chars": chars})
    data = models.as_data()
    assert data["answered"] == [{"model": "b", "calls": 1}]
    assert data["fallbacks"] == [{"from": "a", "to": "b", "reason": "empty_response"}]


def test_the_model_the_provider_names_is_kept_when_it_differs():
    models = TurnModels(requested="automaticai/auto")
    for reported in ("auto", "glm-5.3", "glm-5.3", None, 7):
        models.call_started({"model": "automaticai/auto"})
        models.call_answered({"model": "automaticai/auto", "response_model": reported,
                              "assistant_content_chars": 1})
    assert models.as_data()["answered"] == [
        {"model": "automaticai/auto", "calls": 1},
        {"model": "automaticai/auto", "reported_model": "glm-5.3", "calls": 2},
        {"model": "automaticai/auto", "calls": 2},
    ]


@pytest.mark.parametrize("one, other, same", [
    ("automaticai/auto", "auto", True),
    ("auto", "automaticai/auto", True),
    ("claude-opus-5.6", "claude-opus-5-6", True),
    ("automaticai/auto", "automaticai/auto/fast", False),
    ("glm-5.3", "glm-5.3-air", False),
])
def test_same_model(one, other, same):
    assert same_model(one, other) is same
