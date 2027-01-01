"""BB-117: optional agent event attribution through the real validator."""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "agent-hooks"))
from core.envelope import build_envelope  # noqa: E402
from core.validate import ContractViolation, EnvelopeInvalid, validate_envelope  # noqa: E402

UUID = "11111111-1111-4111-8111-111111111111"


def event(ce_type="bloodbank.agent.session.started", data=None):
    """A legacy event: dated 2026, before the pair became mandatory."""
    return build_envelope(
        occurred_at="2026-12-30T00:00:00Z",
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

    def test_legacy_and_all_kinds_in_real_validator(self):
        cases = (("bloodbank.agent.session.started", {"session_id": "session-1"}),
                 ("bloodbank.agent.tool.invoked", {"invocation_id": "inv-1", "tool_call_id": "call-1", "tool_name": "read"}))
        pairs = (("project", "bb"), ("domain", "3d-art"), ("agent", "penny"),
                 ("service", "hook-hub"), ("directory", "/"),
                 ("directory", "/tmp/work"), ("directory", r"C:\work"),
                 ("directory", r"\\server\share\work"), ("project", "a" * 128))
        for ce_type, data in cases:
            original = event(ce_type, data)
            validate_envelope(original)
            self.assertNotIn("project", json.loads(json.dumps(original)))
            for kind, value in pairs:
                with self.subTest(ce_type=ce_type, kind=kind, project=value):
                    candidate = copy.deepcopy(original)
                    candidate.update(project=value, project_kind=kind)
                    validate_envelope(candidate)
                    self.assertEqual(json.loads(json.dumps(candidate))["project"], value)

    def test_presence_is_required_from_2027_on(self):
        """BB-116: the event's own time decides, so replayed 2026 bytes stay valid."""
        # A positive offset on New Year's Day can still be 2026 in UTC, so it is exempt.
        for when in ("2026-12-31T23:59:59Z", "2026-01-01T00:00:00+00:00", "2027-01-01T00:30:00+01:00"):
            with self.subTest(legacy=when):
                validate_envelope({**event(), "time": when})
        for when in ("2027-01-01T00:00:00Z", "2027-01-01T00:00:00-05:00",
                     "2027-01-02T00:00:00+14:00", "2027-11-30T00:00:00+01:00",
                     "2030-06-01T00:00:00.123+00:00", "2100-01-01T00:00:00Z"):
            with self.subTest(required=when):
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope({**event(), "time": when})
                validate_envelope({**event(), "time": when, "project": "bb", "project_kind": "project"})

    def test_a_turn_may_name_its_project_and_need_not(self):
        """BB-131: same pair, same rules, no cutoff date yet."""
        turn = {"thread_id": "t-1", "turn_id": "t-1:1"}
        for when in ("2026-12-30T00:00:00Z", "2027-06-01T00:00:00Z"):
            with self.subTest(when=when):
                original = {**event("bloodbank.conversation.turn.started", turn), "time": when}
                validate_envelope(original)
                validate_envelope({**original, "project": "bb", "project_kind": "project"})
                validate_envelope({**original, "project": "/tmp/work", "project_kind": "directory"})
                for fields in ({"project": "bb"}, {"project_kind": "project"},
                               {"project": None, "project_kind": None},
                               {"project": "/tmp/work", "project_kind": "project"}):
                    with self.assertRaises(EnvelopeInvalid):
                        validate_envelope({**original, **fields})

    def test_invalid_pairs_rejected_by_real_validator(self):
        invalid = [
            {"project": "bb"}, {"project_kind": "project"},
            {"project": None, "project_kind": "project"},
            {"project": "bb", "project_kind": None},
            {"project": "", "project_kind": "project"},
            {"project": "bb", "project_kind": ""},
            {"project": "bb", "project_kind": "unknown"},
            {"project": "relative/path", "project_kind": "directory"},
            {"project": "C:relative", "project_kind": "directory"},
            {"project": "/tmp/work", "project_kind": "project"},
            {"project": "/tmp/\x00bad", "project_kind": "directory"},
            {"project": "C:\\work\\\x00bad", "project_kind": "directory"},
        ]
        for value in ("", "-a", "a-", "A", "a.b", "a_b", "a b", "a\n", "é", "a" * 129, 42, True, {}, []):
            invalid.append({"project": value, "project_kind": "agent"})
        for fields in invalid:
            with self.subTest(fields=fields):
                candidate = event()
                candidate.update(fields)
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(candidate)

    def test_existing_checks_remain_for_legacy_and_populated(self):
        for populated in (False, True):
            for field in ("correlationid", "actor", "ordering_key"):
                with self.subTest(populated=populated, missing=field):
                    candidate = event()
                    if populated:
                        candidate.update(project="bloodbank", project_kind="project")
                    del candidate[field]
                    with self.assertRaises(ContractViolation):
                        validate_envelope(candidate)
            candidate = event()
            if populated:
                candidate.update(project="bloodbank", project_kind="project")
            del candidate["data"]["session_id"]
            with self.assertRaises(EnvelopeInvalid):
                validate_envelope(candidate)

    def test_non_agent_and_commands_are_not_constrained_by_this_slice(self):
        cases = (
            ("bloodbank.agent.invocation.start", "command",
             {"target_agent_id": "test-agent", "prompt": "test"}),
            ("bloodbank.system.heartbeat.received", "event", {"source_id": "test"}),
        )
        for ce_type, kind, data in cases:
            original = build_envelope(
                ce_type=ce_type, kind=kind, source="urn:33god:test:bb117",
                producer="bb117-test", service="bb117-test",
                actor={"type": "service", "agent_id": "test-agent"}, data=data,
                correlation_id=UUID, causation_id=UUID, ordering_key="test:1",
                command_id=UUID if kind == "command" else None,
                idempotency_key="test:1" if kind == "command" else None,
                validate=True,
            )
            for fields in ({"project": {"legacy": True}},
                           {"project_kind": "legacy-kind"},
                           {"project": None, "project_kind": None}):
                with self.subTest(ce_type=ce_type, fields=fields):
                    candidate = copy.deepcopy(original)
                    candidate.update(fields)
                    validate_envelope(candidate)


if __name__ == "__main__":
    unittest.main()
