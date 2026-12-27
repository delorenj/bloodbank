"""Compatibility of the three closed Candybar invocation fact schemas.

Run: python3 -m unittest discover -s services/agent-hooks/tests -p 'test_candybar_origin_project.py' -v
"""
from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[3]
SCHEMAS = ROOT / "schemas"
ACTIONS = ("invoked", "completed", "failed")
UUID = "11111111-1111-4111-8111-111111111111"
COMMON_REQUIRED = {"schema_version", "candybar_id", "name", "invocation_id", "trigger", "tick_id"}
REQUIRED = {
    "invoked": COMMON_REQUIRED,
    "completed": COMMON_REQUIRED | {"exit_code", "runtime_ms", "metrics"},
    "failed": COMMON_REQUIRED | {"exit_code", "runtime_ms", "error"},
}


def legacy_envelope(action: str) -> dict:
    event_type = f"bloodbank.cron.candybar.{action}"
    data = {
        "schema_version": 1,
        "candybar_id": UUID,
        "name": "sample-job",
        "invocation_id": UUID,
        "trigger": "manual",
        "tick_id": None,
    }
    if action == "completed":
        data.update(exit_code=0, runtime_ms=12, metrics={"token_spend": 0, "cost_usd": None})
    elif action == "failed":
        data.update(exit_code=None, runtime_ms=None,
                    error={"message": None, "stderr_tail": "", "redacted": True})
    return {
        "specversion": "1.0", "id": UUID, "source": "urn:33god:service:candybar",
        "type": event_type, "subject": f"bloodbank.evt.cron.candybar.{action}",
        "time": "2026-12-25T12:00:00Z", "datacontenttype": "application/json",
        "dataschema": f"apicurio://holyfields/{event_type}/versions/1",
        "correlationid": UUID, "causationid": None, "producer": "candybar",
        "service": "candybar", "domain": "cron", "kind": "event",
        "schemaref": f"{event_type}.v1", "actor": {"type": "service", "agent_id": "candybar"},
        "ordering_key": f"candybar:{UUID}", "data": data,
    }


class CandybarOriginCompatibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        resources = []
        for path in SCHEMAS.rglob("*.json"):
            schema = json.loads(path.read_text())
            resources.append((schema["$id"], Resource.from_contents(schema)))
        registry = Registry().with_resources(resources)
        cls.schemas = {}
        cls.validators = {}
        for action in ACTIONS:
            path = SCHEMAS / "bloodbank" / "cron" / f"candybar.{action}.json"
            schema = json.loads(path.read_text())
            Draft202012Validator.check_schema(schema)
            cls.schemas[action] = schema
            cls.validators[action] = Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())

    def valid(self, action, envelope):
        self.assertEqual(list(self.validators[action].iter_errors(envelope)), [])

    def invalid(self, action, envelope, keyword):
        errors = list(self.validators[action].iter_errors(envelope))
        self.assertTrue(any(error.validator == keyword for error in errors),
                        f"expected {keyword}, got {[str(error) for error in errors]}")

    def test_legacy_and_canonical_envelopes(self):
        for action in ACTIONS:
            with self.subTest(action=action):
                envelope = legacy_envelope(action)
                self.valid(action, envelope)
                envelope["data"]["project"] = "mobile-deploy-hub"
                self.valid(action, envelope)

    def test_project_invalid_values_and_unrelated_extra(self):
        for action in ACTIONS:
            for value in (None, "", True, False, 0, 1.5, [], {}):
                with self.subTest(action=action, project=value):
                    envelope = legacy_envelope(action)
                    envelope["data"]["project"] = value
                    self.invalid(action, envelope, "minLength" if value == "" else "type")
            with self.subTest(action=action, extra=True):
                envelope = legacy_envelope(action)
                envelope["data"].update(project="mobile-deploy-hub", unrelated="no")
                self.invalid(action, envelope, "additionalProperties")

    def test_required_fields_remain_required(self):
        for action in ACTIONS:
            self.assertEqual(set(self.schemas[action]["properties"]["data"]["required"]), REQUIRED[action])
            for field in REQUIRED[action]:
                with self.subTest(action=action, missing=field):
                    envelope = legacy_envelope(action)
                    del envelope["data"][field]
                    self.invalid(action, envelope, "required")
            for field in self.schemas[action]["required"]:
                with self.subTest(action=action, missing_envelope=field):
                    envelope = legacy_envelope(action)
                    del envelope[field]
                    self.invalid(action, envelope, "required")

    def test_stable_address_revision_and_closed_payload(self):
        for action in ACTIONS:
            with self.subTest(action=action):
                schema = self.schemas[action]
                props = schema["properties"]
                envelope = legacy_envelope(action)
                for field in ("type", "subject", "dataschema", "schemaref"):
                    self.assertEqual(props[field]["const"], envelope[field])
                self.assertFalse(props["data"]["additionalProperties"])
                self.assertNotIn("project", props["data"]["required"])
                for field in ("type", "subject", "dataschema", "schemaref"):
                    altered = copy.deepcopy(envelope)
                    altered[field] += "-wrong"
                    self.invalid(action, altered, "const")


if __name__ == "__main__":
    unittest.main()
