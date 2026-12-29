"""A Jev bucket detection is source-bound metadata, not a decision or transcript."""
import copy
import json
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "agent-hooks"))
from core.validate import ContractViolation, EnvelopeInvalid, assert_contract, validate_envelope  # noqa: E402

SOURCE = "11111111-1111-4111-8111-111111111111"
BUCKET = "a" * 64
EXCERPT = "b" * 64
VERSION = "conversation-signals:v1"
MODEL = "jev-latest"
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://33god.dev/conversation-signals/v1")


def sample():
    seed = "|".join((SOURCE, "pushback", BUCKET, EXCERPT, VERSION, MODEL))
    signal_id = str(uuid.uuid5(NAMESPACE, seed))
    ce_type = "bloodbank.conversation.signal.detected"
    return {
        "specversion": "1.0", "id": signal_id,
        "source": "urn:33god:service:conversation-signals", "type": ce_type,
        "subject": "bloodbank.evt.conversation.signal.detected", "time": "2026-12-29T15:00:00Z",
        "datacontenttype": "application/json", "dataschema": f"apicurio://holyfields/{ce_type}/versions/1",
        "correlationid": SOURCE, "causationid": SOURCE,
        "producer": "conversation-signals", "service": "conversation-signals", "domain": "conversation",
        "schemaref": f"{ce_type}.v1", "kind": "event",
        "actor": {"type": "service", "agent_id": "bloodbank.service.conversation-signals"},
        "ordering_key": "conversation_signal:thread-1",
        "data": {
            "schema_version": 1, "signal_id": signal_id, "bucket_id": "pushback",
            "bucket_version": "1", "bucket_sha256": BUCKET, "excerpt_sha256": EXCERPT,
            "classifier_version": VERSION, "classifier_model": MODEL,
            "probability": 0.83, "threshold": 0.8, "project_id": "infra",
            "source_namespace": "urn:33god:agent:opencode|opencode|opencode", "thread_id": "thread-1",
            "turn_id": "turn-1", "source_event_ids": [SOURCE], "target_event_id": SOURCE,
            "context_complete": True, "gaps": [], "detected_at": "2026-12-29T15:00:00Z",
        },
    }


class ConversationSignalContract(unittest.TestCase):
    def test_valid_detected_match_and_shape(self):
        validate_envelope(sample())

    def test_no_private_text_or_extra_fields(self):
        for field, value in (("prompt_text", "private prompt"), ("summary", "claim"),
                             ("score", 100), ("source_path", "/home/user/private")):
            with self.subTest(field=field):
                event = sample()
                event["data"][field] = value
                with self.assertRaises((ContractViolation, EnvelopeInvalid)):
                    validate_envelope(event)

    def test_cross_source_or_identity_mismatch(self):
        for mutation in (lambda e: e["data"].update(signal_id=SOURCE),
                         lambda e: e["data"].update(target_event_id=str(uuid.uuid4())),
                         lambda e: e.update(causationid=str(uuid.uuid4())),
                         lambda e: e["data"].update(bucket_sha256="c" * 64),
                         lambda e: e.update(ordering_key="conversation_signal:another")):
            event = sample()
            mutation(event)
            with self.assertRaises((ContractViolation, EnvelopeInvalid)):
                validate_envelope(event)

    def test_only_positive_finite_probability(self):
        for probability in (True, -0.1, 0.5, 1.1, "0.9", float("nan")):
            event = sample()
            event["data"]["probability"] = probability
            with self.subTest(probability=probability), self.assertRaises((ContractViolation, EnvelopeInvalid)):
                validate_envelope(event)

    def test_signal_entity_cannot_claim_another_domain(self):
        event = sample()
        event.update(type="bloodbank.system.signal.detected", domain="system",
                     subject="bloodbank.evt.system.signal.detected")
        with self.assertRaises((ContractViolation, EnvelopeInvalid)):
            assert_contract(event)


if __name__ == "__main__":
    unittest.main()
