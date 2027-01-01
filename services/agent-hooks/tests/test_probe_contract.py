"""system.probe.*: what a host guard publishes is valid; a fact that misstates the change is not (INFR-155)."""
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "agent-hooks"))
from core.validate import ContractViolation, EnvelopeInvalid, validate_envelope  # noqa: E402

AT = "2027-01-01T16:05:48Z"


def envelope(action, data, entity="probe", domain="system"):
    kind = f"bloodbank.{domain}.{entity}.{action}"
    return {"specversion": "1.0", "id": str(uuid.uuid4()), "source": "urn:33god:service:infra-doctor", "type": kind,
            "subject": f"bloodbank.evt.{domain}.{entity}.{action}", "time": AT, "datacontenttype": "application/json",
            "dataschema": f"apicurio://holyfields/{kind}/versions/1", "schemaref": f"{kind}.v1", "correlationid": str(uuid.uuid4()),
            "causationid": None, "producer": "infra-doctor", "service": "infra-doctor", "domain": domain, "kind": "event",
            "traceparent": "00-00000000000000000000000000000000-0000000000000000-00",
            "actor": {"type": "service", "agent_id": "infra-doctor"}, "ordering_key": "probe:infra-doctor:zellij-web-public", "data": data}


GUARD = {"monitor": "infra-doctor", "unit": "infra-doctor.service"}


def seen(**over):
    return {**GUARD, "probe": "zellij-web-public", "reason": None, "action": None, "detail": "HTTP 302 (expected 200)",
            "incident_id": str(uuid.uuid4()), "paged": True, "observed_at": AT, **over}


def summary(**over):
    return {**GUARD, "count": 60, "window": {"start": AT, "end": AT}, "failed_runs": 1, "failing": [], "warning": ["x"], **over}


class ProbeContract(unittest.TestCase):
    def refused(self, env):
        with self.assertRaises((ContractViolation, EnvelopeInvalid)):
            validate_envelope(env)

    def test_the_three_facts_are_valid(self):
        validate_envelope(envelope("transitioned", seen(**{"from": "OK", "to": "FAIL"})))
        validate_envelope(envelope("transitioned", seen(**{"from": "NEW", "to": "FAIL"}, reason="gave_up", action="restart")))
        validate_envelope(envelope("notified", seen(level="FAIL", reason="repair_started", action="repair")))
        validate_envelope(envelope("recorded", summary()))

    def test_a_level_nobody_defined_is_refused(self):
        self.refused(envelope("transitioned", seen(**{"from": "OK", "to": "DOWN"})))
        self.refused(envelope("transitioned", seen(**{"from": "OK", "to": "NEW"})))

    def test_a_summary_stands_for_at_least_one_run(self):
        self.refused(envelope("recorded", summary(count=0)))

    def test_a_probe_belongs_to_the_system_domain_and_has_three_actions(self):
        self.refused(envelope("completed", summary()))
        self.refused(envelope("recorded", summary(), domain="agent"))


if __name__ == "__main__":
    unittest.main()
