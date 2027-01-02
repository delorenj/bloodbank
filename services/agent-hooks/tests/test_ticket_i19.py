"""BB-97: schema compatibility only, not Krebs authority behavior."""
import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path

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
        for patch in ({"to_turn": 5}, {"predecessor_rev": None}, {"binding_key": "claude:other:uncertified"}, {"native_session_id": ""}, {"session_incarnation": "fake"}, {"ticket_key": "BB-97"}, {"source": "inherited"}):
            bad = copy.deepcopy(e); bad["data"]["binding"].update(patch); self.invalid(bad)

    def test_nested_required_fields(self):
        paths = {
            "provenance": [("evidence",), ("ticket",), ("root_vector", 0)],
            "lineage": [("evidence",), ("root_vector", 0), ("history", 0)],
            "binding": [("evidence",), ("binding",)],
            "start_decision": [("evidence",), ("ticket",), ("decision",), ("decision", "provider_transition")],
            "parent": [("parent",)],
            "state": [("from_state",), ("to_state",)],
        }
        for entity, objects in paths.items():
            original = event(entity)
            for path in objects:
                node = original["data"]
                for component in path:
                    node = node[component]
                for field in node:
                    bad = copy.deepcopy(original)
                    target = bad["data"]
                    for component in path:
                        target = target[component]
                    del target[field]
                    with self.subTest(entity=entity, path=path, field=field):
                        if path == ("history", 0) and field == "workspace_key":
                            validate_envelope(bad)  # enclosing cut supplies workspace
                        else:
                            self.invalid(bad)

    def assert_cli(self, envelope, valid):
        repo = Path(__file__).resolve().parents[3]
        result = subprocess.run(
            [sys.executable, str(repo / "cli/bb.py"), "verify-envelope", "--schema"],
            input=json.dumps(envelope), text=True, capture_output=True, cwd=repo,
        )
        self.assertEqual(result.returncode, 0 if valid else 1, result.stdout + result.stderr)
        self.assertIn("PASS" if valid else "FAIL", result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_v17_late_repair_exact_interval_cli(self):
        for start, end, valid in ((1, 2, True), (3, None, False), (1, None, False), (6, 8, False), (1, 3, False)):
            e = event("binding")
            e["data"]["binding"].update(source="late_repair", from_turn=start, to_turn=end)
            with self.subTest(start=start, end=end):
                self.assert_cli(e, valid)

    def test_v18_binding_native_identity_cli(self):
        e = event("binding")
        e["data"]["binding"].update(native_session_id="urn:session:123", binding_key="claude:urn:session:123:12:start")
        e["ordering_key"] = "binding:" + e["data"]["binding"]["binding_key"]
        self.assert_cli(e, True)
        e["data"]["binding"].update(source="inherited", parent_binding_key="hermes:tenant:parent:31:boot")
        self.assert_cli(e, True)
        e["data"]["binding"]["parent_binding_key"] = "codex:tenant:parent:uncertified"
        self.assert_cli(e, True)
        for parent in (None, "invalid", "fake:session:uncertified", "claude::uncertified", "claude:session:0:start", "claude:session:12:"):
            e["data"]["binding"]["parent_binding_key"] = parent
            with self.subTest(parent=parent):
                self.assert_cli(e, False)
        e["data"]["binding"].update(source="correction", parent_binding_key=None, binding_key="claude:other:12:start")
        self.assert_cli(e, False)

    def test_session_incarnation_full_string_cli(self):
        for incarnation in ("uncertified", "12:start"):
            for suffix, valid in (("", True), ("\n", False)):
                with self.subTest(incarnation=incarnation, suffix=repr(suffix)):
                    e = event("binding")
                    binding = e["data"]["binding"]
                    binding["session_incarnation"] = incarnation + suffix
                    binding["binding_key"] = f"{binding['harness']}:{binding['native_session_id']}:{incarnation}{suffix}"
                    e["ordering_key"] = "binding:" + binding["binding_key"]
                    self.assert_cli(e, valid)

    def test_v26_history_cut_sequence_and_producer_actor_cli(self):
        e = event("lineage")
        row = e["data"]["history"][0]
        row["actor"] = "operator:jarad"
        del row["workspace_key"]  # Krebs mutate.mjs writeOutbox embeds cut workspace outside each row.
        for seq, suffix in ((1, "44444444-4444-4444-8444-444444444444"), (2, "55555555-5555-4555-8555-555555555555")):
            child = copy.deepcopy(row)
            child.update(seq=seq, ticket_key=W + ":" + suffix, change="root_move")
            e["data"]["history"].append(child)
        self.assert_cli(e, True)
        e["data"]["history"][0]["actor"] = {"agent_id": "jarad"}
        self.assert_cli(e, True)
        e["data"]["history"][1]["seq"] = 0
        self.assert_cli(e, False)
        e["data"]["history"][1]["seq"] = 1
        e["data"]["history"][0]["actor"] = None
        self.assert_cli(e, False)

    def test_cross_family_extras_do_not_crash_cli(self):
        for entity in ("provenance", "lineage", "binding", "start_decision"):
            e = event(entity)
            if entity not in {"provenance", "start_decision"}:
                e["data"]["ticket"] = None
            if entity not in {"provenance", "lineage"}:
                e["data"]["root_vector"] = 42
            if entity != "lineage":
                e["data"]["history"] = None
            with self.subTest(entity=entity):
                self.assert_cli(e, True)
                e["data"]["revision"] = "invalid"
                self.assert_cli(e, False)

    def test_qualified_identity_trailing_newline_cli(self):
        e = event("parent")
        e["data"]["ticket_key"] += "\n"
        e["ordering_key"] += "\n"
        self.assert_cli(e, False)
        e = event("lineage")
        e["data"]["workspace_key"] += "\n"
        e["ordering_key"] += "\n"
        self.assert_cli(e, False)
        e = event("lineage")
        e["data"]["root_vector"][0]["root_key"] += "\n"
        self.assert_cli(e, False)
        e = event("parent")
        e["data"]["parent"] = {"present": True, "value": R + "\n"}
        self.assert_cli(e, False)
        self.assert_cli(event("parent"), True)

    def test_schema_metadata_and_actor(self):
        e = event("provenance")
        for field in ("actor", "causationid", "schemaref", "dataschema"):
            bad = copy.deepcopy(e); del bad[field]; self.invalid(bad)
        bad = copy.deepcopy(e); bad["data"]["ticket"]["origin"] = "agent"; self.invalid(bad)
        bad = copy.deepcopy(e); bad["data"]["evidence"]["actor_member_uuid"] = "not-uuid"; self.invalid(bad)

    def test_missing_source_or_evidence(self):
        for entity in ("provenance", "lineage", "binding", "start_decision"):
            for change in (lambda d: d.pop("evidence"), lambda d: d.update(evidence=None), lambda d: d["evidence"].pop("source"),
                           lambda d: d["evidence"].update(ref=""), lambda d: d["evidence"].pop("observed_at")):
                bad = event(entity); change(bad["data"])
                with self.subTest(entity=entity):
                    self.invalid(bad)
        for source in (None, "", "guessed"):
            bad = event("binding"); bad["data"]["binding"]["source"] = source; self.invalid(bad)

    def test_a_cut_with_a_mixed_or_pending_root_is_refused(self):
        for entity in ("provenance", "lineage"):
            for root in ({"before_rev": None, "after_rev": None}, {"after_rev": 0}, {"after_rev": "pending"}, {"before_rev": 3}, {"before_rev": 4}):
                bad = event(entity); bad["data"]["root_vector"][0].update(root)
                with self.subTest(entity=entity, root=root):
                    self.invalid(bad)
            bad = event(entity); bad["data"]["root_vector"] = []; self.invalid(bad)
        bad = event("lineage"); bad["data"]["root_vector"] = bad["data"]["root_vector"][:1]; self.invalid(bad)  # one of two affected roots

    def test_what_krebs_writes_to_its_outbox_is_what_bb_emit_accepts(self):
        """fixtures/krebs-outbox.json: every row a throwaway Krebs authority wrote for three creates, a reparent, five
        bindings (match, correction, uncertified, two conflicting explicit ones) and a permitted and a refused start."""
        repo = Path(__file__).resolve().parents[3]
        rows = json.loads((Path(__file__).parent / "fixtures/krebs-outbox.json").read_text())
        self.assertEqual({r["type"].split(".")[2] for r in rows}, {"provenance", "lineage", "binding", "start_decision"})
        self.assertEqual(len({r["id"] for r in rows}), len(rows))

        def emit(row, data):  # the arguments of krebs/lineage/publish.mjs bbEmitter; --check publishes nothing
            return subprocess.run(
                [sys.executable, str(repo / "bin/bb-emit"), "--type", row["type"], "--id", row["id"], "--ordering-key", row["ordering_key"],
                 "--correlation", row["correlationid"], "--producer", "krebs", "--source", "krebs.authority", "--strict", "--ack", "--check",
                 "--actor-type", row["actor"]["type"], "--actor-id", row["actor"]["id"]],
                input=json.dumps(data), text=True, capture_output=True, cwd=repo)

        for row in rows:
            with self.subTest(type=row["type"], key=row["ordering_key"]):
                done = emit(row, row["data"])
                self.assertEqual(done.returncode, 0, done.stderr)
        # The two explicit bindings that contradict each other: the second names no ticket, and says what it follows.
        conflict = [r["data"]["binding"] for r in rows if r["type"].endswith("binding.recorded")][-1]
        self.assertEqual((conflict["ticket_key"], conflict["source"], conflict["predecessor_rev"], conflict["binding_rev"]), (None, "explicit", 1, 2))
        bad = copy.deepcopy(rows[0]["data"]); del bad["evidence"]
        self.assertNotEqual(emit(rows[0], bad).returncode, 0)

    def test_duplicate_and_conflicting_deliveries_are_told_apart(self):
        """The same fact sent twice is byte for byte the same under one id. Two facts are never one id, and two bindings
        that claim the same revision differ in operation_id, so a consumer can refuse the second."""
        rows = json.loads((Path(__file__).parent / "fixtures/krebs-outbox.json").read_text())
        for row in rows:
            self.assertEqual(row["correlationid"], row["data"]["operation_id"])
        bindings = [r["data"]["binding"] for r in rows if r["type"].endswith("binding.recorded")]
        self.assertEqual(len({(b["binding_key"], b["binding_rev"]) for b in bindings}), len(bindings))
        for patch in ({"binding_rev": 1}, {"predecessor_rev": 2}, {"predecessor_rev": 7}):  # a revision must follow its predecessor
            bad = event("binding"); bad["data"]["binding"].update(patch); self.invalid(bad)


if __name__ == "__main__":
    unittest.main()
