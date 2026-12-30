"""BB-117: optional agent event attribution through the real validator."""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "agent-hooks"))
from core.envelope import build_envelope  # noqa: E402
from core.validate import ContractViolation, EnvelopeInvalid, validate_envelope  # noqa: E402

UUID = "11111111-1111-4111-8111-111111111111"


def event(ce_type="bloodbank.agent.session.started", data=None):
    return build_envelope(
        ce_type=ce_type, source="urn:33god:test:bb117", producer="bb117-test",
        service="bb117-test", actor={"type": "agent_cli", "agent_id": "test-agent"},
        data=data if data is not None else {"session_id": "session-1"},
        correlation_id=UUID, causation_id=UUID, ordering_key="session:session-1",
        validate=True,
    )


class AgentProjectEnvelopeTests(unittest.TestCase):
    def test_every_agent_event_schema_inherits_base(self):
        paths = sorted((ROOT / "schemas/bloodbank/agent").glob("*.json"))
        event_paths = []
        for path in paths:
            schema = json.loads(path.read_text())
            if schema.get("properties", {}).get("kind", {}).get("const") != "event":
                continue
            event_paths.append(path)
            with self.subTest(path=path.name):
                self.assertIn("../../_common/cloudevent_base.v1.json",
                              [item.get("$ref") for item in schema.get("allOf", [])])
        self.assertGreater(len(event_paths), 1)

    def test_legacy_null_and_populated_in_real_validator(self):
        cases = (("bloodbank.agent.session.started", {"session_id": "session-1"}),
                 ("bloodbank.agent.tool.invoked", {"invocation_id": "inv-1", "tool_call_id": "call-1", "tool_name": "read"}))
        for ce_type, data in cases:
            original = event(ce_type, data)
            for value in (None, "bb", "a", "a--9", "a" * 128):
                with self.subTest(ce_type=ce_type, project=value):
                    candidate = copy.deepcopy(original)
                    candidate["project"] = value
                    validate_envelope(candidate)
                    self.assertEqual(json.loads(json.dumps(candidate))["project"], value)
            self.assertNotIn("project", original)
            validate_envelope(original)
            self.assertNotIn("project", json.loads(json.dumps(original)))

    def test_malformed_ids_rejected_by_real_validator(self):
        for value in ("", "-a", "a-", "A", "a.b", "a_b", "a b", "a\n", "é", "a" * 129, 42, True, {}, []):
            with self.subTest(project=value):
                candidate = event()
                candidate["project"] = value
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(candidate)

    def test_existing_checks_remain_for_legacy_and_populated(self):
        for populated in (False, True):
            for field in ("correlationid", "actor", "ordering_key"):
                with self.subTest(populated=populated, missing=field):
                    candidate = event()
                    if populated:
                        candidate["project"] = "bloodbank"
                    del candidate[field]
                    with self.assertRaises(ContractViolation):
                        validate_envelope(candidate)
            candidate = event()
            if populated:
                candidate["project"] = "bloodbank"
            del candidate["data"]["session_id"]
            with self.assertRaises(EnvelopeInvalid):
                validate_envelope(candidate)

    def test_non_agent_and_commands_are_not_constrained_by_this_slice(self):
        base = json.loads((ROOT / "schemas/_common/cloudevent_base.v1.json").read_text())
        # Exercise just the new conditional: the rest of the base has unrelated required fields.
        conditional = Draft202012Validator(base["allOf"][1])
        for ce_type, kind in (("bloodbank.agent.invocation.start", "command"),
                              ("bloodbank.cron.candybar.invoked", "event")):
            with self.subTest(ce_type=ce_type):
                self.assertTrue(conditional.is_valid({"type": ce_type, "kind": kind, "project": {"legacy": True}}))


if __name__ == "__main__":
    unittest.main()
