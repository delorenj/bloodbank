"""krebs.tick.completed and krebs.decision.recorded: what Krebs publishes is valid, and a fact that cannot say why is not."""
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "agent-hooks"))
from core.validate import EnvelopeInvalid, validate_envelope  # noqa: E402

AT = "2027-01-01T12:30:19.961Z"
TICK = "tick:2027-01-01T12:30:01.067Z"
COUNTS = ("scopes", "dispatched", "republished", "repaired", "released", "held", "paused", "woken", "triaged", "reviews", "busy", "errors")


def envelope(name, data, ordering_key):
    kind = f"bloodbank.krebs.{name}"
    return {"specversion": "1.0", "id": str(uuid.uuid4()), "source": "urn:33god:service:krebs-tick", "type": kind,
            "subject": f"bloodbank.evt.krebs.{name}", "time": AT, "datacontenttype": "application/json",
            "dataschema": f"apicurio://holyfields/{kind}/versions/1", "schemaref": f"{kind}.v1", "correlationid": str(uuid.uuid4()),
            "causationid": None, "producer": "krebs", "service": "krebs-tick", "domain": "krebs", "kind": "event",
            "traceparent": "00-00000000000000000000000000000000-0000000000000000-00",
            "actor": {"type": "service", "agent_id": "krebs.tick"}, "ordering_key": ordering_key, "data": {"schema_version": 1, **data}}


def tick(**over):
    return envelope("tick.completed", {"tick_id": TICK, "ok": True, "trigger": "schedule", **dict.fromkeys(COUNTS, 0), **over}, "krebs:tick")


def decision(**over):
    return envelope("decision.recorded", {"tick_id": TICK, "decision": "release", "ok": True, "ticket_ref": "33GOD-151", "board": "33GOD",
                                          "cause": "last turn completed 74 min ago; nothing since", **over}, "krebs:33GOD-151")


class KrebsContract(unittest.TestCase):
    def refused(self, env):
        with self.assertRaises(EnvelopeInvalid):
            validate_envelope(env)

    def test_a_quiet_run_and_a_busy_one_are_both_valid(self):
        validate_envelope(tick())
        validate_envelope(tick(ok=False, trigger="plane-edit", trigger_detail="BB-54 edited", board_id="b", dispatched=2, errors=1))

    def test_a_run_that_leaves_out_a_count_or_invents_one_is_refused(self):
        env = tick()
        del env["data"]["released"]
        self.refused(env)
        self.refused(tick(guesses=1))

    def test_every_decision_is_valid_and_needs_its_ticket_and_cause(self):
        for kind in ("dispatch", "drop", "repair", "release", "unstick", "hold", "pause", "wake", "triage", "review"):
            validate_envelope(decision(decision=kind))
        validate_envelope(decision(decision="dispatch", ok=False, error="nats: connection refused", republished=True, command_id="c", agent_id="x-pm"))
        self.refused(decision(decision="guess"))
        for key in ("ticket_ref", "cause", "tick_id"):
            env = decision()
            del env["data"][key]
            self.refused(env)


if __name__ == "__main__":
    unittest.main()
