#!/usr/bin/env python3
"""LLM usage and allowance contract smoketest.

Validates both new observability facts against the real schema tree and checks
the cross-field rules JSON Schema cannot express: deterministic ordering keys,
event time equal to observation time, and normalized input-token arithmetic.
"""
from __future__ import annotations

import copy
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "services" / "agent-hooks"
if str(HOOKS) not in sys.path:
    sys.path.insert(0, str(HOOKS))

from core.validate import EnvelopeInvalid, subject_for, validate_envelope  # noqa: E402

USAGE_TYPE = "bloodbank.llm.usage.recorded"
ALLOWANCE_TYPE = "bloodbank.llm.allowance.observed"
ANNOTATED_TYPE = "bloodbank.llm.task.annotated"


def usage_payload() -> dict:
    return {
        "schema_version": 1,
        "usage_id": "newapi-log:42",
        "gateway_log_id": 42,
        "request_id": "req-42",
        "occurred_at": "2026-10-02T19:00:00Z",
        "provider": "anthropic",
        "account_id": "claude-personal",
        "billing_class": "subscription",
        "route": "automaticai/personal/claude-sonnet-5.5",
        "requested_model": "automaticai/personal/claude-sonnet-5.5",
        "native_model": "claude-sonnet-5-5",
        "returned_model": "claude-sonnet-5-5",
        "requested_effort": "max",
        "effective_effort": "max",
        "effort_defaulted": False,
        "consumer": {
            "kind": "gateway_token",
            "token_id": 29,
            "token_name": "aai:codex:1790770774997259503",
            "agent": "codex",
        },
        "session_id": "01a0fd53-54bb-79f1-bc8d-ca57627ba8b9",
        "project_id": "delocontainers",
        "request_path": "/v1/responses",
        "stream": True,
        "outcome": "completed",
        "status_code": 200,
        "latency_ms": 196_600,
        "time_to_first_token_ms": 789,
        "usage": {
            "input_tokens": 120,
            "uncached_input_tokens": 20,
            "cache_read_input_tokens": 50,
            "cache_write_input_tokens": 50,
            "output_tokens": 10,
            "reasoning_output_tokens": 8,
        },
    }


def attribution_payload(**changes) -> dict:
    """data.attribution as the exporter reads it from a Genesis bot's ledger row."""
    return {
        "group": "genesis",
        "user_id": 10,
        "channel_id": 55,
        "family": "automaticai/genesis/auto",
        "upstream_cost_usd": 0.00123,
        "cost_source": "openrouter_usage_cost",
        "billed_quota": 615,
        "group_ratio": 1,
        "upstream_request_id": "gen-1792000000-AbCdEf",
        **changes,
    }


def routing_payload(**changes) -> dict:
    """data.routing as the exporter reads it from an auto request's ledger row."""
    return {
        "requested_model": "automaticai/metered/auto/subagent",
        "mode": "auto",
        "strategy": "metered",
        "strategy_hash": "3f9a1c07be52",
        "role": "subagent",
        "role_source": "header",
        "rung": 2,
        "tier": "mid",
        "effort": "medium",
        "policy_version": 7,
        "decision_id": "dec-01a0fd53bb79",
        **changes,
    }


def task_payload(**changes) -> dict:
    """data.task as the exporter reads it from the task, agent and parent-session ledger keys."""
    return {"ref": "AAI-123", "agent_id": "agent-a1b2c3d4", "parent_session_id": "01a0fd53-54bb-79f1-bc8d", **changes}


def cost_payload(**changes) -> dict:
    """data.cost for a metered request priced from its upstream-reported figure."""
    return {"usd": 0.00123, "basis": "upstream_reported", **changes}


def ledger_payload(**changes) -> dict:
    """data.ledger: which request of which gateway ledger the row is."""
    return {"incarnation": "pg:7695922051279081508", "logical_request_id": "20270102100000123456789AbCd",
            "cost_scope": "request", "usage_source": "completed", **changes}


def work_payload(**changes) -> dict:
    """data.work: the session, turn and dispatch the request named."""
    return {"binding_key": "claude:01a0fd53-54bb-79f1-bc8d-ca57627ba8b9:uncertified", "turn_seq": 3,
            "dispatch_ticket": "BB-33", **changes}


def spend_rule_violations(data: dict) -> list[str]:
    """The cross-field rules of data.routing and data.cost that JSON Schema cannot express."""
    problems: list[str] = []
    routing = data.get("routing")
    if routing is not None:
        if routing["strategy_hash"] is not None and routing["strategy"] is None:
            problems.append("strategy_hash needs a strategy")
        if routing["mode"] != "auto" and (routing["strategy_hash"] is not None or routing["role"] is not None):
            problems.append("only an auto request carries a strategy hash or a role")
    cost = data.get("cost")
    if cost is not None:
        usd, basis = cost["usd"], cost["basis"]
        if basis in ("upstream_reported", "derived_quota") and usd is None:
            problems.append(f"{basis} needs a usd figure")
        if basis == "subscription" and (usd is not None or data["billing_class"] != "subscription"):
            problems.append("a subscription cost is null and only on a subscription row")
        if basis == "free" and (usd != 0 or data["billing_class"] != "free"):
            problems.append("a free cost is 0 and only on a free row")
        if basis == "derived_quota" and data["billing_class"] != "metered":
            problems.append("only a metered row derives its cost from quota")
        if basis is None and usd is not None:
            problems.append("a usd figure needs a basis")
    return problems


def allowance_payload() -> dict:
    return {
        "schema_version": 1,
        "observation_id": "newapi-req-42:claude-5h",
        "observed_at": "2026-10-02T19:00:00Z",
        "provider": "anthropic",
        "account_id": "claude-personal",
        "limit_id": "unified",
        "window": "five_hour",
        "utilization_percent": 42.0,
        "reset_at": "2026-10-02T21:00:00Z",
        "source": "response_header",
        "request_id": "req-42",
        "route": "automaticai/personal/claude-sonnet-5.5",
        "native_model": "claude-sonnet-5-5",
    }


def envelope(ce_type: str, data: dict, ordering_key: str) -> dict:
    return {
        "specversion": "1.0",
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"automaticai:{ce_type}:{ordering_key}")),
        "source": "urn:33god:service:automaticai-gateway",
        "type": ce_type,
        "subject": subject_for(ce_type, "event"),
        "time": (
            data["occurred_at"]
            if ce_type == USAGE_TYPE
            else data["observed_at"] if ce_type == ALLOWANCE_TYPE else "2026-10-02T19:00:00Z"
        ),
        "datacontenttype": "application/json",
        "dataschema": f"apicurio://holyfields/{ce_type}/versions/1",
        "correlationid": str(uuid.uuid4()),
        "causationid": None,
        "producer": "automaticai-usage-exporter",
        "service": "automaticai-gateway",
        "domain": "llm",
        "kind": "event",
        "schemaref": f"{ce_type}.v1",
        "actor": {
            "type": "service",
            "agent_id": "bloodbank.service.automaticai-gateway",
            "cli": None,
            "provider": None,
            "model": None,
        },
        "ordering_key": ordering_key,
        "data": data,
    }


def usage_envelope(**overrides) -> dict:
    data = usage_payload()
    env = envelope(USAGE_TYPE, data, f"usage:{data['usage_id']}")
    for key, value in overrides.items():
        if key.startswith("data."):
            data[key[5:]] = value
        else:
            env[key] = value
    return env


def annotated_payload(**changes) -> dict:
    """data of a root task's story point, as `candystore spend value set` emits it."""
    return {
        "schema_version": 1,
        "root_ref": "AAI-123",
        "kind": "fib",
        "value": 5,
        "source": "human",
        "by": "jarad",
        "basis": "two services and a migration",
        **changes,
    }


def annotated_envelope(**overrides) -> dict:
    data = annotated_payload(**{k[5:]: v for k, v in overrides.items() if k.startswith("data.")})
    env = envelope(ANNOTATED_TYPE, data, f"task:{data['root_ref']}")
    env["source"] = "urn:33god:service:candystore"
    env["producer"] = env["service"] = "candystore"
    env["actor"] = {"type": "operator", "agent_id": "jarad"}
    for key, value in overrides.items():
        if not key.startswith("data."):
            env[key] = value
    return env


def allowance_envelope(**overrides) -> dict:
    data = allowance_payload()
    env = envelope(
        ALLOWANCE_TYPE,
        data,
        f"allowance:{data['provider']}:{data['account_id']}:{data['window']}",
    )
    for key, value in overrides.items():
        if key.startswith("data."):
            data[key[5:]] = value
        else:
            env[key] = value
    return env


class LLMContractTests(unittest.TestCase):
    def test_usage_validates(self) -> None:
        validate_envelope(usage_envelope())

    def test_usage_old_event_without_input_estimated_validates(self) -> None:
        env = usage_envelope()
        self.assertNotIn("input_estimated", env["data"]["usage"])
        validate_envelope(env)

    def test_usage_client_channel_event_validates(self) -> None:
        usage = {
            "input_tokens": 900, "uncached_input_tokens": 900,
            "cache_read_input_tokens": 0, "cache_write_input_tokens": 0,
            "output_tokens": 40, "reasoning_output_tokens": 0,
            "input_estimated": False,
        }
        for provider, account in (("openai", "channel-26"), ("openrouter", "channel-1")):
            with self.subTest(provider=provider):
                validate_envelope(usage_envelope(**{
                    "data.provider": provider,
                    "data.account_id": account,
                    "data.billing_class": "client",
                    "data.route": "deepseek/deepseek-chat",
                    "data.requested_model": "deepseek/deepseek-chat",
                    "data.native_model": "deepseek/deepseek-chat",
                    "data.usage": usage,
                }))

    def test_usage_estimated_event_validates(self) -> None:
        usage = dict(usage_payload()["usage"], input_estimated=True)
        validate_envelope(usage_envelope(**{
            "data.provider": "gateway",
            "data.account_id": "channel-24",
            "data.billing_class": "client",
            "data.route": "hyper/some-model",
            "data.usage": usage,
        }))

    def test_usage_input_estimated_must_be_boolean(self) -> None:
        for value in (None, 1, 0, "true", "false", [], {}):
            with self.subTest(value=value):
                usage = dict(usage_payload()["usage"], input_estimated=value)
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.usage": usage}))

    def test_usage_input_estimated_belongs_to_usage_only(self) -> None:
        with self.assertRaises(EnvelopeInvalid):
            validate_envelope(usage_envelope(**{"data.input_estimated": True}))

    def test_usage_existing_billing_classes_still_validate(self) -> None:
        for billing in ("subscription", "metered", "free", "client"):
            with self.subTest(billing=billing):
                validate_envelope(usage_envelope(**{"data.billing_class": billing}))

    def test_usage_free_openrouter_catalog_route_validates(self) -> None:
        validate_envelope(usage_envelope(**{
            "data.provider": "openrouter",
            "data.billing_class": "free",
            "data.route": "automaticai/deepseek-chat:free",
        }))

    def test_usage_rejects_invalid_billing_class(self) -> None:
        for billing in ("Client", "clients", "dedicated", "", None, 1, ["client"]):
            with self.subTest(billing=billing):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.billing_class": billing}))

    def test_usage_old_event_without_attribution_validates(self) -> None:
        env = usage_envelope()
        self.assertNotIn("attribution", env["data"])
        validate_envelope(env)

    def test_usage_attributed_genesis_event_validates(self) -> None:
        validate_envelope(usage_envelope(**{
            "data.provider": "openrouter",
            "data.account_id": "openrouter-genesis",
            "data.billing_class": "metered",
            "data.route": "automaticai/openrouter-genesis/deepseek-v4",
            "data.attribution": attribution_payload(),
        }))

    def test_usage_attribution_accepts_all_nulls(self) -> None:
        nulls = {key: None for key in attribution_payload()}
        validate_envelope(usage_envelope(**{"data.attribution": nulls}))

    def test_usage_attribution_requires_every_key(self) -> None:
        for key in attribution_payload():
            with self.subTest(key=key):
                partial = attribution_payload()
                del partial[key]
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.attribution": partial}))

    def test_usage_attribution_rejects_invalid_values(self) -> None:
        bad = {
            "group": ("", "x" * 65, 7),
            "user_id": (0, -1, "10", 1.5, True),
            "channel_id": (0, "55"),
            "family": ("genesis/auto", "automaticai/Genesis", ""),
            "upstream_cost_usd": (-0.01, "0.0012", True),
            "cost_source": ("OpenRouter", "", "has space"),
            "billed_quota": (-1, 1.5, "781"),
            "group_ratio": (-1, "1"),
            "upstream_request_id": ("", "x" * 201, 5),
        }
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    with self.assertRaises(EnvelopeInvalid):
                        validate_envelope(usage_envelope(**{"data.attribution": attribution_payload(**{key: value})}))

    def test_usage_attribution_refuses_unrequested_fields(self) -> None:
        for extra in ("prompt_sha256", "user_prompt_sha256", "credential", "username"):
            with self.subTest(extra=extra):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.attribution": attribution_payload(**{extra: "x"})}))

    def test_usage_attribution_must_be_an_object(self) -> None:
        for value in (None, [], "genesis", 1):
            with self.subTest(value=value):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.attribution": value}))

    def test_usage_old_event_without_spend_objects_validates(self) -> None:
        env = usage_envelope()
        for key in ("routing", "task", "cost"):
            self.assertNotIn(key, env["data"])
        validate_envelope(env)
        self.assertEqual(env["data"]["schema_version"], 1)
        self.assertEqual(env["dataschema"], f"apicurio://holyfields/{USAGE_TYPE}/versions/1")

    def test_usage_spend_event_validates(self) -> None:
        env = usage_envelope(**{
            "data.provider": "openrouter",
            "data.account_id": "openrouter-genesis",
            "data.billing_class": "metered",
            "data.route": "automaticai/openrouter-genesis/deepseek-v4",
            "data.attribution": attribution_payload(),
            "data.routing": routing_payload(),
            "data.task": task_payload(),
            "data.cost": cost_payload(),
        })
        validate_envelope(env)
        self.assertEqual(spend_rule_violations(env["data"]), [])

    def test_usage_each_spend_object_is_independent(self) -> None:
        for key, value in (("routing", routing_payload()), ("task", task_payload()), ("cost", cost_payload())):
            with self.subTest(key=key):
                validate_envelope(usage_envelope(**{f"data.{key}": value}))

    def test_usage_old_row_routing_carries_its_family_name(self) -> None:
        routing = routing_payload(
            requested_model="automaticai/auto", strategy="auto", strategy_hash=None, role=None, role_source=None,
            rung=None, tier=None, effort=None, policy_version=None, decision_id=None,
        )
        env = usage_envelope(**{"data.routing": routing})
        validate_envelope(env)
        self.assertEqual(spend_rule_violations(env["data"]), [])

    def test_usage_free_and_explicit_routing_validate(self) -> None:
        nulls = dict.fromkeys(routing_payload(), None)
        for mode, model in (("free", "automaticai/free"), ("explicit", "automaticai/personal/claude-sonnet-5.5")):
            with self.subTest(mode=mode):
                env = usage_envelope(**{"data.routing": {**nulls, "requested_model": model, "mode": mode}})
                validate_envelope(env)
                self.assertEqual(spend_rule_violations(env["data"]), [])

    def test_usage_routing_requires_every_key(self) -> None:
        for key in routing_payload():
            with self.subTest(key=key):
                partial = routing_payload()
                del partial[key]
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.routing": partial}))

    def test_usage_routing_rejects_invalid_values(self) -> None:
        bad = {
            "requested_model": ("", "has space", "x" * 201, 5),
            "mode": (None, "", "Auto", "manual", 1),
            "strategy": ("", "Metered", "has space", "x" * 65, 3),
            "strategy_hash": ("", "ABCDEF012345", "xyz", "abc", "0" * 65, 12),
            "role": ("", "Subagent", "has space", "x" * 33),
            "role_source": ("", "Header", "x" * 33),
            "rung": (-1, 1001, 1.5, "2", True),
            "tier": ("", "Mid", "x" * 33),
            "effort": ("", "High", "x" * 33),
            "policy_version": (-1, 1.5, "7", True),
            "decision_id": ("", "has space", "x" * 65, 9),
        }
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    with self.assertRaises(EnvelopeInvalid):
                        validate_envelope(usage_envelope(**{"data.routing": routing_payload(**{key: value})}))

    def test_usage_routing_refuses_unrequested_fields_and_non_objects(self) -> None:
        for extra in ("prompt_sha256", "user_prompt_sha256", "credential", "target", "account"):
            with self.subTest(extra=extra):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.routing": routing_payload(**{extra: "x"})}))
        for value in (None, [], "auto", 1):
            with self.subTest(value=value):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.routing": value}))

    def test_usage_routing_rules_across_fields(self) -> None:
        orphan = usage_envelope(**{"data.routing": routing_payload(strategy=None)})
        validate_envelope(orphan)  # valid by schema; the cross-field rule is what refuses it
        self.assertEqual(spend_rule_violations(orphan["data"]), ["strategy_hash needs a strategy"])
        explicit = usage_envelope(**{"data.routing": routing_payload(mode="explicit", strategy=None)})
        self.assertTrue(spend_rule_violations(explicit["data"]))

    def test_usage_task_validates_with_any_subset(self) -> None:
        for keys in (("ref",), ("agent_id",), ("parent_session_id",), ("ref", "agent_id")):
            with self.subTest(keys=keys):
                task = {key: (task_payload()[key] if key in keys else None) for key in task_payload()}
                validate_envelope(usage_envelope(**{"data.task": task}))

    def test_usage_task_requires_every_key_and_valid_values(self) -> None:
        for key in task_payload():
            with self.subTest(missing=key):
                partial = task_payload()
                del partial[key]
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.task": partial}))
        bad = {
            "ref": ("", "has space", "fix the login bug", "x" * 65, 12),
            "agent_id": ("", "has space", "x" * 81, 7),
            "parent_session_id": ("", "two words", "x" * 81, 7),
        }
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    with self.assertRaises(EnvelopeInvalid):
                        validate_envelope(usage_envelope(**{"data.task": task_payload(**{key: value})}))

    def test_usage_task_refuses_unrequested_fields_and_non_objects(self) -> None:
        for extra in ("prompt", "title", "ticket"):
            with self.subTest(extra=extra):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.task": task_payload(**{extra: "x"})}))
        for value in (None, [], "AAI-123", 1):
            with self.subTest(value=value):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.task": value}))

    def test_usage_ledger_and_work_are_optional_and_independent(self) -> None:
        for key, value in (
            ("ledger", ledger_payload()),
            ("ledger", ledger_payload(cost_scope="attempt", usage_source="operator_correction")),
            ("ledger", {k: v for k, v in ledger_payload().items() if k != "usage_source"}),
            ("work", work_payload()),
            ("work", work_payload(binding_key="hermes:s:4242:1783654")),
            ("work", {"dispatch_ticket": "plane:11111111-1111-4111-8111-111111111111:22222222-2222-4222-8222-222222222222"}),
            ("work", {"binding_key": "codex:t:uncertified"}),
        ):
            with self.subTest(key=key, value=value):
                validate_envelope(usage_envelope(**{f"data.{key}": value}))
        validate_envelope(usage_envelope(**{"data.ledger": ledger_payload(), "data.work": work_payload()}))

    def test_usage_ledger_and_work_reject_invalid_values(self) -> None:
        for key, build, changes in (
            ("ledger", ledger_payload, (("incarnation", "pg:"), ("incarnation", "7695922051279081508"), ("incarnation", None),
                                        ("logical_request_id", ""), ("logical_request_id", "two words"), ("logical_request_id", 42),
                                        ("cost_scope", "total"), ("cost_scope", None), ("usage_source", "guess"), ("request_id", "req-42"))),
            ("work", work_payload, (("binding_key", "claude:s"), ("binding_key", "s:uncertified\n"), ("binding_key", ":s:uncertified"),
                                    ("turn_seq", 0), ("turn_seq", True), ("turn_seq", "3"), ("dispatch_ticket", "please fix the login"),
                                    ("dispatch_ticket", ""), ("prompt", "x"))),
        ):
            for field, value in changes:
                with self.subTest(key=key, field=field, value=value):
                    with self.assertRaises(EnvelopeInvalid):
                        validate_envelope(usage_envelope(**{f"data.{key}": build(**{field: value})}))
            for value in (None, {}, [], "x"):
                with self.subTest(key=key, value=value):
                    with self.assertRaises(EnvelopeInvalid):
                        validate_envelope(usage_envelope(**{f"data.{key}": value}))
        for missing in ("incarnation", "logical_request_id", "cost_scope"):  # half an identity is none
            with self.subTest(missing=missing):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.ledger": {k: v for k, v in ledger_payload().items() if k != missing}}))

    def test_usage_cost_bases_validate(self) -> None:
        cases = (
            ("metered", cost_payload()),
            ("metered", cost_payload(usd=0.5, basis="derived_quota")),
            ("subscription", {"usd": None, "basis": "subscription"}),
            ("free", {"usd": 0, "basis": "free"}),
            ("client", {"usd": None, "basis": None}),
        )
        for billing, cost in cases:
            with self.subTest(billing=billing, basis=cost["basis"]):
                env = usage_envelope(**{"data.billing_class": billing, "data.cost": cost})
                validate_envelope(env)
                self.assertEqual(spend_rule_violations(env["data"]), [])

    def test_usage_cost_rejects_invalid_values(self) -> None:
        bad = {
            "usd": (-0.01, "0.0012", True, [], {}),
            "basis": ("estimated", "Free", "", 1, ["free"]),
        }
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    with self.assertRaises(EnvelopeInvalid):
                        validate_envelope(usage_envelope(**{"data.cost": cost_payload(**{key: value})}))
        for key in cost_payload():
            with self.subTest(missing=key):
                partial = cost_payload()
                del partial[key]
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.cost": partial}))
        for value in (None, [], 0.5, "free"):
            with self.subTest(value=value):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(usage_envelope(**{"data.cost": value}))
        with self.assertRaises(EnvelopeInvalid):
            validate_envelope(usage_envelope(**{"data.cost": cost_payload(currency="EUR")}))

    def test_usage_cost_rules_across_fields(self) -> None:
        wrong = (
            ("metered", {"usd": None, "basis": "upstream_reported"}),
            ("metered", {"usd": None, "basis": "derived_quota"}),
            ("subscription", {"usd": 1.0, "basis": "subscription"}),
            ("metered", {"usd": None, "basis": "subscription"}),
            ("metered", {"usd": 0, "basis": "free"}),
            ("free", {"usd": 0.1, "basis": "free"}),
            ("subscription", {"usd": 0.1, "basis": "derived_quota"}),
            ("metered", {"usd": 0.1, "basis": None}),
        )
        for billing, cost in wrong:
            with self.subTest(billing=billing, cost=cost):
                env = usage_envelope(**{"data.billing_class": billing, "data.cost": cost})
                validate_envelope(env)  # valid by schema; the cross-field rule refuses it
                self.assertTrue(spend_rule_violations(env["data"]))

    def test_task_annotation_validates(self) -> None:
        validate_envelope(annotated_envelope())

    def test_task_annotation_accepts_session_roots_agents_and_no_basis(self) -> None:
        validate_envelope(annotated_envelope(**{
            "data.root_ref": "session:01a0fd53-54bb-79f1-bc8d-ca57627ba8b9",
            "data.kind": "points",
            "data.value": 2.5,
            "data.source": "agent",
            "data.by": "agent:claude-code:abc123",
            "data.basis": None,
            "ordering_key": "task:session:01a0fd53-54bb-79f1-bc8d-ca57627ba8b9",
        }))

    def test_task_annotation_rejects_invalid_values(self) -> None:
        for field, value in (
            ("root_ref", "aai-123"),
            ("root_ref", "AAI-"),
            ("root_ref", "a prompt sentence"),
            ("kind", "hours"),
            ("value", 0),
            ("value", -3),
            ("value", 1001),
            ("value", "5"),
            ("source", "model"),
            ("by", "somebody"),
            ("by", "agent:"),
            ("basis", ""),
            ("basis", "x" * 501),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(annotated_envelope(**{f"data.{field}": value}))

    def test_task_annotation_requires_every_key_and_refuses_extras(self) -> None:
        for field in annotated_payload():
            with self.subTest(missing=field):
                env = annotated_envelope()
                del env["data"][field]
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(env)
        with self.assertRaises(EnvelopeInvalid):
            validate_envelope(annotated_envelope(**{"data.prompt_text": "secret"}))

    def test_task_annotation_rejects_wrong_ordering_key(self) -> None:
        for key in ("usage:AAI-123", "task:", "AAI-123"):
            with self.subTest(key=key):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(annotated_envelope(ordering_key=key))

    def test_allowance_validates(self) -> None:
        validate_envelope(allowance_envelope())

    def test_allowance_legacy_windows_and_limits_validate_without_mutation(self) -> None:
        for window in ("five_hour", "daily", "weekly", "monthly"):
            for limit_id in (None, "unified"):
                with self.subTest(window=window, limit_id=limit_id):
                    env = allowance_envelope(**{
                        "data.window": window,
                        "data.limit_id": limit_id,
                        "ordering_key": f"allowance:anthropic:claude-personal:{window}",
                    })
                    original = copy.deepcopy(env)
                    validate_envelope(env)
                    self.assertEqual(env, original)
                    self.assertEqual(env["data"]["schema_version"], 1)
                    self.assertEqual(env["schemaref"], f"{ALLOWANCE_TYPE}.v1")
                    self.assertEqual(
                        env["dataschema"], f"apicurio://holyfields/{ALLOWANCE_TYPE}/versions/1"
                    )

    def test_allowance_custom_window_validates(self) -> None:
        for seconds in (1, 10_800, 9007199254740991):
            with self.subTest(seconds=seconds):
                validate_envelope(allowance_envelope(**{
                    "data.window": "custom",
                    "data.window_seconds": seconds,
                    "ordering_key": "allowance:anthropic:claude-personal:custom",
                }))

    def test_allowance_rejects_invalid_window_seconds(self) -> None:
        for seconds in (0, -1, 1.5, 9007199254740992, None, True, "10800"):
            with self.subTest(seconds=seconds):
                env = allowance_envelope(**{"data.window_seconds": seconds})
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(env)

    def test_allowance_named_window_accepts_optional_duration(self) -> None:
        validate_envelope(allowance_envelope(**{"data.window_seconds": 18_000}))

    def test_allowance_quota_units_and_partial_amounts_validate(self) -> None:
        for unit in ("tokens", "requests", "credits", "tool_calls"):
            for field in ("quota_limit", "quota_used", "quota_remaining"):
                for amount in (0, 0.5, 9007199254740991):
                    with self.subTest(unit=unit, field=field, amount=amount):
                        validate_envelope(allowance_envelope(**{
                            "data.quota_unit": unit,
                            f"data.{field}": amount,
                        }))

    def test_allowance_remaining_only_validates(self) -> None:
        validate_envelope(allowance_envelope(**{
            "data.quota_unit": "requests",
            "data.quota_remaining": 75,
        }))

    def test_allowance_complete_quota_validates(self) -> None:
        validate_envelope(allowance_envelope(**{
            "data.quota_unit": "credits",
            "data.quota_limit": 100.5,
            "data.quota_used": 25.25,
            "data.quota_remaining": 75.25,
        }))

    def test_allowance_quota_unit_does_not_require_amounts(self) -> None:
        validate_envelope(allowance_envelope(**{"data.quota_unit": "tokens"}))

    def test_allowance_each_quota_amount_requires_unit(self) -> None:
        for field in ("quota_limit", "quota_used", "quota_remaining"):
            with self.subTest(field=field):
                env = allowance_envelope(**{f"data.{field}": 0})
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(env)

    def test_allowance_rejects_invalid_quota_amounts(self) -> None:
        for field in ("quota_limit", "quota_used", "quota_remaining"):
            for amount in (-1, -0.5, 9007199254740992, None, True, "75"):
                with self.subTest(field=field, amount=amount):
                    env = allowance_envelope(**{
                        "data.quota_unit": "requests",
                        f"data.{field}": amount,
                    })
                    with self.assertRaises(EnvelopeInvalid):
                        validate_envelope(env)

    def test_allowance_rejects_unknown_quota_units(self) -> None:
        for unit in ("usd", "token", "", None, 1):
            with self.subTest(unit=unit):
                env = allowance_envelope(**{"data.quota_unit": unit})
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(env)

    def test_allowance_applies_to_shared_account_and_canonical_routes(self) -> None:
        for routes in ([], [
            "automaticai/personal/claude-sonnet-5.5",
            "automaticai/personal/claude-opus-5.6",
            "automaticai/personal/gpt-5.5",
            "automaticai/personal/kimi-k3",
            "automaticai/personal/glm-5.3",
            "automaticai/openrouter/~vendor/family/model:free+variant",
        ]):
            with self.subTest(routes=routes):
                validate_envelope(allowance_envelope(**{"data.applies_to": routes}))

    def test_allowance_applies_to_accepts_item_and_length_boundaries(self) -> None:
        prefix = "automaticai/personal/"
        longest_route = prefix + "x" * (255 - len(prefix))
        routes = [f"automaticai/personal/model-{index}" for index in range(99)]
        routes.append(longest_route)
        validate_envelope(allowance_envelope(**{"data.applies_to": routes}))

    def test_allowance_rejects_invalid_applies_to(self) -> None:
        route = "automaticai/personal/gpt-5.5"
        invalid = [
            None, route, [None], [1], [""], [route, route],
            [f"automaticai/personal/model-{index}" for index in range(101)],
            ["automaticai/personal/" + "x" * 235],
            ["aai/personal/gpt-5.5"], ["gpt-5.5"], ["automaticai/personal/*"],
            ["automaticai/personal/"], ["automaticai//gpt-5.5"],
            ["automaticai/openrouter/vendor//model"],
            ["automaticai/personal/../model"], ["automaticai/openrouter/vendor/.."],
            ["automaticai/personal/gpt 5.5"], ["automaticai/personal/gpt,5.5"],
        ]
        for routes in invalid:
            with self.subTest(routes=routes):
                env = allowance_envelope(**{"data.applies_to": routes})
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(env)

    def test_allowance_limit_specific_ordering_keys_validate(self) -> None:
        for window in ("five_hour", "daily", "weekly", "monthly", "custom"):
            for limit_id in ("unified", "TOKENS_LIMIT", "tool-calls.v1", "x" * 128):
                with self.subTest(window=window, limit_id=limit_id):
                    validate_envelope(allowance_envelope(**{
                        "data.window": window,
                        "data.limit_id": limit_id,
                        "ordering_key": f"allowance:anthropic:claude-personal:{window}:{limit_id}",
                    }))

    def test_allowance_ordering_key_accepts_maximum_components(self) -> None:
        provider, account_id, limit_id = "p" * 64, "a" * 200, "l" * 128
        validate_envelope(allowance_envelope(**{
            "data.provider": provider,
            "data.account_id": account_id,
            "data.limit_id": limit_id,
            "ordering_key": f"allowance:{provider}:{account_id}:five_hour:{limit_id}",
        }))

    def test_allowance_rejects_invalid_ordering_key_suffix(self) -> None:
        for suffix in ("", "x" * 129, "tool calls", "tool/calls", "limit:extra", "é", "*"):
            with self.subTest(suffix=suffix):
                env = allowance_envelope(
                    ordering_key=f"allowance:anthropic:claude-personal:weekly:{suffix}"
                )
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(env)

    def test_allowance_rejects_unknown_window_and_unrequested_fields(self) -> None:
        for field, value in (("window", "hourly"), ("collect_status", "ok")):
            with self.subTest(field=field):
                env = allowance_envelope(**{f"data.{field}": value})
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(env)

    def test_usage_rejects_prompt_material(self) -> None:
        env = usage_envelope(**{"data.prompt_text": "secret"})
        with self.assertRaises(EnvelopeInvalid):
            validate_envelope(env)

    def test_usage_rejects_wrong_ordering_key(self) -> None:
        env = usage_envelope(ordering_key="request:req-42")
        with self.assertRaises(EnvelopeInvalid):
            validate_envelope(env)

    def test_usage_input_tokens_are_normalized(self) -> None:
        env = usage_envelope()
        usage = env["data"]["usage"]
        self.assertEqual(
            usage["input_tokens"],
            usage["uncached_input_tokens"]
            + usage["cache_read_input_tokens"]
            + usage["cache_write_input_tokens"],
        )

    def test_allowance_rejects_wrong_ordering_key(self) -> None:
        env = allowance_envelope(ordering_key="account:claude-personal")
        with self.assertRaises(EnvelopeInvalid):
            validate_envelope(env)

    def test_allowance_time_matches_observation(self) -> None:
        env = allowance_envelope()
        self.assertEqual(env["time"], env["data"]["observed_at"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
