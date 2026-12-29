"""Schema vectors for source-linked operational incident facts."""
import copy
import json
import importlib.machinery
import importlib.util
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[3]
SCHEMAS = ROOT / "schemas"
ID = "11111111-1111-4111-8111-111111111111"
EXTRAS = {
    "opened": {"title": "Reboots", "severity": "high", "hosts": ["host"],
               "components": [], "symptoms": ["reboot"],
               "source_prompt": {"kind": "prompt", "event_id": ID, "availability": "available"}},
    "recorded": {"entry_kind": "action", "result": "applied"},
    "resolved": {"action_event_id": ID, "previous_state_event_id": ID},
    "reopened": {"occurrence_id": ID, "previous_state_event_id": ID},
    "corrected": {"supersedes_event_id": ID},
    "report_linked": {"publication_event_id": ID, "artifact_id": "artifact", "revision": 1,
                      "manifest_sha256": "a" * 64, "entry_url": "https://example.com/report"},
}


def event(action):
    event_type = f"bloodbank.system.incident.{action}"
    return {"specversion": "1.0", "id": ID, "source": "urn:33god:incident", "type": event_type,
            "time": "2026-12-28T00:00:00Z", "correlationid": ID, "producer": "incident",
            "service": "incident", "domain": "system", "kind": "event",
            "data": {"incident_id": ID, "project_id": "infra", "occurred_at": "2026-12-28T00:00:00Z",
                     "summary": "summary", "body": "body", "source_refs": [], **copy.deepcopy(EXTRAS[action])}}


class IncidentContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        resources = [(obj["$id"], Resource.from_contents(obj)) for p in SCHEMAS.rglob("*.json")
                     for obj in [json.loads(p.read_text())]]
        registry = Registry().with_resources(resources)
        cls.validators = {action: Draft202012Validator(
            json.loads((SCHEMAS / "bloodbank" / "system" / f"incident.{action}.json").read_text()),
            registry=registry, format_checker=FormatChecker()) for action in EXTRAS}

    def test_valid_and_missing_required(self):
        for action, extra in EXTRAS.items():
            validator = self.validators[action]
            original = event(action)
            with self.subTest(action=action):
                self.assertEqual(list(validator.iter_errors(original)), [])
            for key in (*extra, "incident_id", "project_id", "occurred_at", "summary", "body", "source_refs"):
                changed = copy.deepcopy(original)
                del changed["data"][key]
                with self.subTest(action=action, missing=key):
                    self.assertTrue(list(validator.iter_errors(changed)))

    def test_replay_preserves_exact_wire_bytes(self):
        loader = importlib.machinery.SourceFileLoader("bb_emit_incident", str(ROOT / "bin" / "bb-emit"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        envelope = event("opened")
        envelope.update(actor={"type": "service", "agent_id": "incident"},
                        ordering_key=f"incident:{ID}", subject="bloodbank.evt.system.incident.opened")
        raw = json.dumps(envelope, indent=2).encode() + b"\n"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "event.json"
            path.write_bytes(raw)
            with patch.object(sys, "argv", ["bb-emit", "--replay-envelope", str(path), "--ack", "--strict"]), \
                    patch.object(module, "_nats_publish_acked", return_value={"stream": "BLOODBANK_EVENTS", "seq": 1}) as publish:
                self.assertEqual(module.main(), 0)
                self.assertEqual(publish.call_args.args[1], raw)
                self.assertEqual(publish.call_args.args[4], ID)

    def test_replay_check_is_read_only_and_limits_json(self):
        loader = importlib.machinery.SourceFileLoader("bb_emit_incident_check", str(ROOT / "bin" / "bb-emit"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        envelope = event("opened")
        envelope.update(actor={"type": "service", "agent_id": "incident"},
                        ordering_key=f"incident:{ID}", subject="bloodbank.evt.system.incident.opened")
        valid = json.dumps(envelope).encode()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "event.json"
            for raw, expected in [(valid, 0), (valid.decode().encode('utf-16'), 1),
                                  (valid.decode().encode('utf-32'), 1), (b" " * 65537, 1),
                                  (valid.replace(b'"data":', b'"bad":NaN,"data":'), 1),
                                  (valid.replace(b'"data":', b'"extra":1,"extra":2,"data":'), 1)]:
                path.write_bytes(raw)
                with patch.object(sys, "argv", ["bb-emit", "--replay-envelope", str(path), "--ack", "--strict", "--check"]), \
                        patch.object(module, "_nats_publish_acked") as publish:
                    self.assertEqual(module.main(), expected)
                    publish.assert_not_called()

    def test_investigation_predecessor_and_preserved_source(self):
        changed = event("recorded")
        changed["data"].update(entry_kind="investigation_started", previous_state_event_id=ID)
        self.assertEqual(list(self.validators["recorded"].iter_errors(changed)), [])
        del changed["data"]["previous_state_event_id"]
        self.assertTrue(list(self.validators["recorded"].iter_errors(changed)))
        opened = event("opened")
        opened["data"]["source_prompt"].update(text="exact available prompt", text_sha256="a" * 64,
                                                 private_ref="artifact:opaque-source-revision", relation="reported_by")
        self.assertEqual(list(self.validators["opened"].iter_errors(opened)), [])

    def test_canonical_source_digest_and_private_locator(self):
        import hashlib
        sys.path.insert(0, str(ROOT / "services" / "agent-hooks"))
        from core.validate import validate_envelope, EnvelopeInvalid
        opened = event("opened")
        opened.update(actor={"type": "service", "agent_id": "incident"},
                      ordering_key=f"incident:{ID}", subject="bloodbank.evt.system.incident.opened")
        prompt = opened["data"]["source_prompt"]
        prompt.update(text="verified text", text_sha256=hashlib.sha256(b"verified text").hexdigest(),
                      private_ref="git:owner/repo@abcdef:Notes/source.json")
        validate_envelope(opened)
        prompt["text_sha256"] = "0" * 64
        with self.assertRaises(EnvelopeInvalid):
            validate_envelope(opened)
        prompt["text_sha256"] = hashlib.sha256(b"verified text").hexdigest()
        for bad in ["artifact:https://example.com/share/token", "git:/home/operator/private", "git:~/private"]:
            prompt["private_ref"] = bad
            with self.subTest(locator=bad), self.assertRaises(EnvelopeInvalid):
                validate_envelope(opened)

    def test_predecessors_restricted_and_digest_validated(self):
        for action in ("opened", "recorded", "corrected", "report_linked"):
            changed = event(action)
            changed["data"]["previous_state_event_id"] = ID
            self.assertTrue(list(self.validators[action].iter_errors(changed)))
        changed = event("report_linked")
        changed["data"]["manifest_sha256"] = "bad"
        self.assertTrue(list(self.validators["report_linked"].iter_errors(changed)))


if __name__ == "__main__":
    unittest.main()
