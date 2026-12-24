"""BB-97: schema compatibility only, not Krebs authority behavior."""
import copy
import unittest

from core.validate import ContractViolation, EnvelopeInvalid, assert_type_shape, validate_envelope

U = "11111111-1111-4111-8111-111111111111"
W = "plane:" + U
T = W + ":22222222-2222-4222-8222-222222222222"
R = W + ":33333333-3333-4333-8333-333333333333"
TIME = "2026-12-24T00:00:00Z"
EVIDENCE = {"source": "activity", "ref": "activity:1", "observed_at": TIME, "actor_member_uuid": U}
TICKET = {"ticket_key": T, "aliases": ["BB-97"], "origin": "human", "human_root": True}
VECTOR = [{"root_key": T, "before_rev": 2, "after_rev": 3}, {"root_key": R, "before_rev": 5, "after_rev": 6}]
BASE = {"contract": "krebs-i19-authority/3", "operation_id": U, "workspace_key": W, "incarnation": U, "revision": 9, "evidence": EVIDENCE}
BINDING = {"binding_key": "claude:session:12:start", "harness": "claude", "native_session_id": "session", "session_incarnation": "12:start", "binding_rev": 2, "predecessor_rev": 1, "ticket_key": T, "source": "correction", "from_turn": 5, "to_turn": None, "parent_binding_key": None}
HISTORY = {"workspace_key": W, "revision": 9, "seq": 0, "ticket_key": T, "change": "reparent", "old_parent": None, "new_parent": R, "old_root": T, "new_root": R, "actor": {}, "evidence": {}}


def event(entity):
    action = {"provenance": "recorded", "lineage": "updated", "binding": "recorded", "start_decision": "recorded", "parent": "observed", "state": "observed"}[entity]
    typ = f"bloodbank.ticket.{entity}.{action}"
    data = copy.deepcopy(BASE)
    key = "ticket:" + T
    if entity == "provenance":
        data.update(ticket=copy.deepcopy(TICKET), root_vector=copy.deepcopy(VECTOR))
    elif entity == "lineage":
        key = "workspace:" + W
        data.update(root_vector=copy.deepcopy(VECTOR), history=[copy.deepcopy(HISTORY)])
    elif entity == "binding":
        data["binding"] = copy.deepcopy(BINDING)
        key = "binding:" + BINDING["binding_key"]
    elif entity == "start_decision":
        data.update(ticket=copy.deepcopy(TICKET), decision={"decision": "permitted", "reasons": [], "policy_rev": "r1", "writer": "krebs", "provider_transition": {"from_state": "Todo", "to_state": "In Progress", "updated_at": TIME}})
    elif entity == "parent":
        data = {"ticket_key": T, "parent": {"present": False}, "actor_member_uuid": U, "activity_id": "activity:1", "provider_updated_at": TIME}
    else:
        data = {"ticket_key": T, "from_state": {"name": "Todo", "group": "unstarted"}, "to_state": {"name": "In Progress", "group": "started"}, "actor_member_uuid": U, "activity_id": "activity:1"}
    return {"specversion": "1.0", "id": U, "source": "urn:33god:test", "type": typ, "subject": typ.replace("bloodbank.", "bloodbank.evt.", 1), "time": TIME, "correlationid": U, "causationid": None, "producer": "test", "service": "test", "domain": "ticket", "kind": "event", "actor": {"type": "service", "agent_id": "test"}, "ordering_key": key, "schemaref": typ + ".v1", "dataschema": "apicurio://holyfields/" + typ + "/versions/1", "data": data}


class TicketContract(unittest.TestCase):
    def invalid(self, e):
        with self.assertRaises((EnvelopeInvalid, ContractViolation)):
            validate_envelope(e)

    def test_six_registered_and_required(self):
        for entity in ("provenance", "lineage", "binding", "start_decision", "parent", "state"):
            with self.subTest(entity=entity):
                e = event(entity)
                validate_envelope(e)
                for field in list(e["data"]):
                    bad = copy.deepcopy(e)
                    del bad["data"][field]
                    self.invalid(bad)
                bad = copy.deepcopy(e)
                bad["subject"] = "bloodbank.evt.ticket.state.observed" if entity != "state" else "wrong"
                self.invalid(bad)
                bad = copy.deepcopy(e)
                bad["ordering_key"] += "wrong"
                self.invalid(bad)

    def test_naming(self):
        assert_type_shape("bloodbank.crank.binding.created")
        for typ in ("bloodbank.session.ticket.bound", "bloodbank.ticket.binding.created", "bloodbank.ticket.task.recorded", "bloodbank.repo.lineage.updated"):
            with self.subTest(typ=typ), self.assertRaises(ContractViolation):
                assert_type_shape(typ)

    def test_v13_parent_presence(self):
        for parent in ({"present": False}, {"present": True, "value": None}, {"present": True, "value": R}):
            e = event("parent"); e["data"]["parent"] = parent; validate_envelope(e)
        for parent in ({}, {"present": True}, {"present": False, "value": None}, {"present": True, "value": "BB-97"}):
            e = event("parent"); e["data"]["parent"] = parent; self.invalid(e)

    def test_v02_v26_cut(self):
        e = event("lineage"); validate_envelope(e)
        for change in (lambda x: x["root_vector"].reverse(), lambda x: x["root_vector"].pop(), lambda x: x["root_vector"][0].pop("before_rev"), lambda x: x["root_vector"][0].update(after_rev=9), lambda x: x["history"][0].update(revision=8)):
            bad = copy.deepcopy(e); change(bad["data"]); self.invalid(bad)
        e["data"]["root_vector"] = [{"root_key": T, "before_rev": None, "after_rev": 1}]
        e["data"]["history"][0].update(old_root=None, new_root=T)
        validate_envelope(e)

    def test_v15_v17_v18_binding_intervals(self):
        e = event("binding"); validate_envelope(e)
        for patch in ({"source": "late_repair", "from_turn": 1, "to_turn": 2}, {"source": "inherited", "parent_binding_key": "claude:parent:uncertified"}):
            good = copy.deepcopy(e); good["data"]["binding"].update(patch); validate_envelope(good)
        for patch in ({"to_turn": 5}, {"predecessor_rev": None}, {"binding_key": "claude:other:uncertified"}, {"native_session_id": "bad:session"}, {"session_incarnation": "fake"}, {"ticket_key": "BB-97"}, {"source": "inherited"}):
            bad = copy.deepcopy(e); bad["data"]["binding"].update(patch); self.invalid(bad)

    def test_schema_metadata_and_actor(self):
        e = event("provenance")
        for field in ("actor", "causationid", "schemaref", "dataschema"):
            bad = copy.deepcopy(e); del bad[field]; self.invalid(bad)
        bad = copy.deepcopy(e); bad["data"]["ticket"]["origin"] = "agent"; self.invalid(bad)
        bad = copy.deepcopy(e); bad["data"]["evidence"]["actor_member_uuid"] = "not-uuid"; self.invalid(bad)


if __name__ == "__main__":
    unittest.main()
