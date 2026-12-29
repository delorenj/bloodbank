"""evaluation.run/assessment.recorded: every outcome is recordable, nothing private is, and the numbers add up."""
import copy
import json
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "agent-hooks"))
from core.validate import ContractViolation, EnvelopeInvalid, assert_contract, validate_envelope  # noqa: E402

NS = uuid.uuid5(uuid.NAMESPACE_URL, "https://33god.dev/evaluations/v1")
TRIGGER = "11111111-1111-4111-8111-111111111111"
AT = "2026-12-29T15:00:00Z"


def ident(*parts):
    return str(uuid.uuid5(NS, json.dumps(list(parts), ensure_ascii=False, separators=(",", ":"))))


def result(bucket="pushback", disposition="no_match", probability=0.1, reason=None, **over):
    return {"bucket_id": bucket, "bucket_version": "1", "bucket_sha256": "a" * 64, "disposition": disposition,
            "reason": reason, "probability": probability, "threshold": 0.7, "chunk_index": 0, "signal_id": None, **over}


def attempt(sequence=1, outcome="succeeded", **over):
    ok = outcome == "succeeded"
    return {"attempt_id": str(uuid.uuid4()), "sequence": sequence, "chunk_index": 0, "bucket_count": 1, "started_at": AT,
            "latency_ms": 310 if ok else None, "outcome": outcome, "error_code": None if ok else "timeout",
            "request_id": "req_1" if ok else None, "requested_model": "jev-latest", "returned_model": "jev-1.14.0" if ok else None,
            "input_tokens": 381 if ok else None, "output_tokens": 21 if ok else None, "cost_usd": None, **over}


def run(**over):
    data = {
        "schema_version": 1, "evaluation_id": ident("conversation-signals", TRIGGER), "revision": 1,
        "status": "completed", "reason": None, "retrying": False,
        "evaluator": {"id": "conversation-signals", "version": "conversation-signals:v1"},
        "trigger": {"key": TRIGGER, "event_type": "bloodbank.conversation.turn.completed", "event_id": TRIGGER, "observed_at": AT},
        "source": {"carrier": "claude", "actor_type": "agent_cli", "producer": "claude-code", "namespace": "n", "project_id": "infra",
                   "project_state": "resolved", "thread_id": "t", "turn_id": "t:turn:1", "event_ids": [TRIGGER]},
        "input": {"sha256": "b" * 64, "characters": 1200, "gaps": []},
        "taxonomy": {"sha256": "c" * 64, "bucket_count": 2, "enabled_count": 1},
        "results": [result(), result("dependency", "disabled", None, chunk_index=None)],
        "attempts": [attempt()],
        "usage": {"attempts": 1, "succeeded": 1, "failed": 0, "unknown": 0, "input_tokens": 381, "output_tokens": 21,
                  "attempts_with_tokens": 1, "cost_usd": None, "attempts_with_cost": 0, "latency_ms_total": 310},
        "timing": {"admitted_at": AT, "first_attempt_at": AT, "settled_at": AT, "recorded_at": AT}}
    data.update(over)
    return envelope("run.recorded", data, "conversation-signals", ident(data["evaluation_id"], data["revision"]),
                    data["trigger"]["event_id"], {"type": "service", "agent_id": "bloodbank.service.conversation-signals"})


def envelope(action, data, service, event_id, cause, actor):
    kind = f"bloodbank.evaluation.{action}"
    return {"specversion": "1.0", "id": event_id, "source": f"urn:33god:service:{service}", "type": kind,
            "subject": f"bloodbank.evt.evaluation.{action}", "time": AT, "datacontenttype": "application/json",
            "dataschema": f"apicurio://holyfields/{kind}/versions/1", "correlationid": data["evaluation_id"], "causationid": cause,
            "producer": service, "service": service, "domain": "evaluation", "schemaref": kind + ".v1", "kind": "event",
            "actor": actor, "ordering_key": "evaluation:" + data["evaluation_id"], "data": data}


def assessment(**over):
    run_id = ident("conversation-signals", TRIGGER)
    data = {"schema_version": 1, "assessment_id": str(uuid.uuid4()), "evaluation_id": run_id, "evaluation_revision": 1,
            "bucket_id": "pushback", "bucket_sha256": "a" * 64, "verdict": "invalid", "has_rationale": False,
            "rationale_sha256": None, "supersedes": None, "assessed_at": AT}
    data.update(over)
    return envelope("assessment.recorded", data, "evaluation-journal", data["assessment_id"],
                    ident(data["evaluation_id"], data["evaluation_revision"]), {"type": "operator", "agent_id": "operator:holocene"})


NO_USAGE = {"attempts": 0, "succeeded": 0, "failed": 0, "unknown": 0, "input_tokens": None, "output_tokens": None,
            "attempts_with_tokens": 0, "cost_usd": None, "attempts_with_cost": 0, "latency_ms_total": None}
FAILED = {**NO_USAGE, "attempts": 1, "failed": 1}


class EvaluationContract(unittest.TestCase):
    def ok(self, event):
        validate_envelope(event)

    def bad(self, event):
        with self.assertRaises((ContractViolation, EnvelopeInvalid)):
            validate_envelope(event)

    def test_every_outcome_is_recordable(self):
        disabled = result("dependency", "disabled", None, chunk_index=None)
        self.ok(run())
        self.ok(run(results=[result(disposition="matched", probability=0.9, signal_id=TRIGGER), disabled]))
        skipped = [result(disposition="not_evaluated", probability=None, reason="automation_excluded", chunk_index=None), disabled]
        for status in ("excluded", "gap"):
            self.ok(run(status=status, reason="automation_excluded", results=skipped, attempts=[], usage=NO_USAGE))
        self.ok(run(status="waiting", reason="missing_start", results=[result(disposition="pending", probability=None), disabled],
                    attempts=[], usage=NO_USAGE))
        self.ok(run(status="failed", reason="classifier_failed", retrying=True, attempts=[attempt(outcome="failed")], usage=FAILED,
                    results=[result(disposition="failed", probability=None, reason="timeout"), disabled]))
        self.ok(run(status="partial", reason="classifier_failed", retrying=True, taxonomy={"sha256": "c" * 64, "bucket_count": 2, "enabled_count": 2},
                    results=[result(), result("other", "failed", None, "timeout", chunk_index=1)],
                    attempts=[attempt(1), attempt(2, "failed")],
                    usage={**run()["data"]["usage"], "attempts": 2, "failed": 1}))
        self.ok(run(revision=2, status="invalidated", reason="source_conflict"))

    def test_unreadable_source_has_no_event_id(self):
        key = "sha256:" + "d" * 64
        none = {"carrier": None, "actor_type": None, "producer": None, "namespace": None, "project_id": None,
                "project_state": "not_checked", "thread_id": None, "turn_id": None, "event_ids": []}
        self.ok(run(status="rejected", reason="invalid_source", evaluation_id=ident("conversation-signals", key),
                    trigger={"key": key, "event_type": None, "event_id": None, "observed_at": AT}, source=none, taxonomy=None,
                    input={"sha256": None, "characters": None, "gaps": []}, results=[], attempts=[], usage=NO_USAGE))

    def test_no_private_text(self):
        for path, key in ((("data",), "prompt_text"), (("data", "input"), "excerpt"), (("data", "source"), "working_directory"),
                          (("data", "attempts", 0), "error_message"), (("data", "results", 0), "instructions"), ((), "transcript")):
            event = run(); target = event
            for step in path:
                target = target[step]
            target[key] = "private"
            with self.subTest(key=key):
                self.bad(event)
        event = assessment(); event["data"]["rationale"] = "private words"
        self.bad(event)

    def test_scores_match_dispositions(self):
        disabled = result("dependency", "disabled", None)
        for row in (result(disposition="matched", probability=0.2), result(disposition="no_match", probability=0.9),
                    result(disposition="no_match", probability=None), result(disposition="not_evaluated", probability=None),
                    result(disposition="pending", probability=None), result(signal_id=TRIGGER)):
            with self.subTest(row=row):
                self.bad(run(results=[row, disabled]))
        self.bad(run(results=[result()]))  # a configured bucket left out
        self.bad(run(results=[result(), result()]))

    def test_unknown_usage_is_never_zero_and_totals_add_up(self):
        usage = run()["data"]["usage"]
        for change in ({"cost_usd": 0}, {"attempts_with_tokens": 0}, {"attempts_with_tokens": 1, "input_tokens": None},
                       {"succeeded": 2}, {"attempts": 2, "succeeded": 2}):
            with self.subTest(change=change):
                self.bad(run(usage={**usage, **change}))
        self.bad(run(attempts=[attempt(outcome="failed", error_code=None)], usage=FAILED))

    def test_long_retry_history_keeps_the_newest_64(self):
        disabled = result("dependency", "disabled", None)
        failed = [result(disposition="failed", probability=None, reason="timeout"), disabled]
        rows = [attempt(n, "failed") for n in range(37, 101)]
        many = {**NO_USAGE, "attempts": 100, "failed": 100}
        self.ok(run(status="failed", reason="classifier_failed", results=failed, attempts=rows, usage=many))
        self.bad(run(status="failed", reason="classifier_failed", results=failed, attempts=rows[:-1], usage=many))

    def test_identity(self):
        for mutate in (lambda e: e.update(id=str(uuid.uuid4())), lambda e: e["data"].update(evaluation_id=str(uuid.uuid4())),
                       lambda e: e.update(causationid=str(uuid.uuid4())), lambda e: e.update(producer="another"),
                       lambda e: e.update(ordering_key="evaluation:" + str(uuid.uuid4())), lambda e: e["data"].update(revision=2),
                       lambda e: e["data"]["source"].update(project_id=None)):
            event = copy.deepcopy(run()); mutate(event)
            self.bad(event)

    def test_assessment(self):
        self.ok(assessment())
        self.ok(assessment(bucket_id=None, bucket_sha256=None, verdict="uncertain", has_rationale=True, rationale_sha256="e" * 64))
        for over in ({"bucket_sha256": None}, {"has_rationale": True}, {"verdict": "maybe"}):
            with self.subTest(over=over):
                self.bad(assessment(**over))
        event = assessment(); event["data"]["evaluation_revision"] = 2
        self.bad(event)

    def test_entities_belong_to_evaluation(self):
        for kind in ("bloodbank.system.run.recorded", "bloodbank.evaluation.run.completed", "bloodbank.evaluation.report.recorded"):
            event = run()
            domain = kind.split(".")[1]
            event.update(type=kind, domain=domain, subject=kind.replace("bloodbank.", "bloodbank.evt.", 1))
            with self.subTest(kind=kind), self.assertRaises((ContractViolation, EnvelopeInvalid)):
                assert_contract(event)


if __name__ == "__main__":
    unittest.main()
