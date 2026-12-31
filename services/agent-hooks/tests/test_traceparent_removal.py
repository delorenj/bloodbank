"""BB-40: new facts omit trace context, including through turn derivation."""
import asyncio
import copy
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import tempfile

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "agent-hooks"))
from core.envelope import build_envelope
from core.validate import validate_envelope

ID = "11111111-1111-4111-8111-111111111111"
CORRELATION = "22222222-2222-4222-8222-222222222222"
VALID = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
ZERO_TRACE = "00-00000000000000000000000000000000-00f067aa0ba902b7-01"
ZERO_SPAN = "00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01"
ZERO_BOTH = "00-00000000000000000000000000000000-0000000000000000-00"


def source(**kwargs):
    return build_envelope(ce_type="bloodbank.conversation.turn.completed", source="urn:test",
        producer="test", service="test", actor={"type": "service", "agent_id": "test"},
        data={"thread_id": "thread", "turn_id": "turn", "outcome": "completed", "reply_text": "A substantive reply"},
        event_id=ID, correlation_id=CORRELATION, causation_id=ID, ordering_key="turn:turn", **kwargs)


class TraceparentRegression(unittest.TestCase):
    def test_builder_and_derived_consumer(self):
        spec = importlib.util.spec_from_file_location("bb40_turn_enricher", ROOT / "services/turn-enricher/main.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        for context in (None, VALID, "malformed", ZERO_TRACE, ZERO_SPAN, ZERO_BOTH):
            with self.subTest(context=context):
                produced = source(traceparent=context, validate=True)
                self.assertNotIn("traceparent", produced)
                self.assertEqual((produced["id"], produced["correlationid"], produced["causationid"]), (ID, CORRELATION, ID))
                # Also exercise the consumer against complete old inbound envelopes.
                inbound = copy.deepcopy(produced)
                if context is not None:
                    inbound["traceparent"] = context
                before = copy.deepcopy(inbound)
                captured = []
                async def gate(_):
                    return 200, {"answers": {"signal": {"noul": 0.9}}}, None
                async def publish(subject, payload):
                    captured.append((subject, json.loads(payload)))
                worker = module.TurnEnricher(gate=gate, extract=None, publish=publish)
                self.assertEqual(asyncio.run(worker.handle(inbound)), "annotated")
                self.assertEqual(inbound, before)
                self.assertEqual(len(captured), 1)
                subject, derived = captured[0]
                self.assertEqual(subject, module.PUBLISH_SUBJECT)
                self.assertNotIn("traceparent", derived)
                self.assertEqual(derived["correlationid"], CORRELATION)
                self.assertEqual(derived["causationid"], ID)
                validate_envelope(derived)

    def test_schema_accepts_absence_and_legacy_values(self):
        from jsonschema import Draft202012Validator
        for name in ("cloudevent_base.v1.json", "cloudevent_envelope.v1.json"):
            schema = json.loads((ROOT / "schemas/_common" / name).read_text())
            # Check the optional property itself independently of relative $refs.
            validator = Draft202012Validator({"type": "object", "properties": {"traceparent": schema["properties"]["traceparent"]}})
            for value in (None, VALID, ZERO_TRACE, ZERO_SPAN, ZERO_BOTH):
                item = {} if value is None else {"traceparent": value}
                self.assertTrue(validator.is_valid(item), (name, item))
            self.assertFalse(validator.is_valid({"traceparent": None}))
            self.assertFalse(validator.is_valid({"traceparent": "malformed"}))
        validate_envelope(source())
        for context in (VALID, ZERO_TRACE, ZERO_SPAN, ZERO_BOTH):
            legacy = source()
            legacy["traceparent"] = context
            validate_envelope(legacy)

    def test_replay_preserves_wire_including_legacy_context(self):
        import importlib.machinery
        loader = importlib.machinery.SourceFileLoader("bb40_emit", str(ROOT / "bin/bb-emit"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        from test_incident_contract import event as incident_event
        for value in (None, VALID, ZERO_BOTH):
            event = incident_event("opened")
            event.update(actor={"type": "service", "agent_id": "incident"},
                         ordering_key=f"incident:{ID}", subject="bloodbank.evt.system.incident.opened")
            if value is not None:
                event["traceparent"] = value
            raw = json.dumps(event, indent=2).encode() + b"\n"
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "event.json"
                path.write_bytes(raw)
                with patch.object(sys, "argv", ["bb-emit", "--replay-envelope", str(path), "--ack", "--strict"]), \
                     patch.object(module, "_nats_publish_acked", return_value={"stream": "BLOODBANK_EVENTS", "seq": 1}) as send:
                    self.assertEqual(module.main(), 0)
                    self.assertEqual(send.call_args.args[1], raw)
                    self.assertEqual(send.call_args.args[4], ID)


if __name__ == "__main__":
    unittest.main()
