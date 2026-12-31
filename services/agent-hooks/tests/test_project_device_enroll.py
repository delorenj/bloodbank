"""bloodbank.project.device.enroll: the one door for enrolling a test device in mobile-deploy-hub (MOBI-60).

Command and reply share one type and one schema file, as artifact.create does. Every envelope must pass
both gates: the stdlib contract (core.validate.assert_contract, which owns the cross-field invariants) and
the JSON Schema (validate_envelope). Positive fixtures live in fixtures/project.device.enroll.*.json; the
negatives mutate them one field at a time. Scope is authorized-only: no pairing material ever validates.
"""
from __future__ import annotations

import copy
import json
import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jsonschema import Draft202012Validator

from core.validate import (  # noqa: E402
    _build_registry,
    _draft202012_format_checker,
    load_schema_for,
    ContractViolation,
    assert_contract,
    project_device_enroll_idempotency_key,
    project_device_enroll_reply_id,
    validate_envelope,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
COMMANDS = ("command.android", "command.ios")
REPLIES = ("reply.pending", "reply.confirmed", "reply.failed", "reply.unavailable")
FAILURES = (ContractViolation, Exception)


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"project.device.enroll.{name}.json").read_text())


def both(env: dict) -> None:
    assert_contract(env)
    validate_envelope(env)


def refused(test: unittest.TestCase, env: dict, msg: str = "") -> None:
    """The stdlib contract OR the schema refuses it; a valid envelope fails the test."""
    try:
        both(env)
    except Exception:  # noqa: BLE001 - ContractViolation, EnvelopeInvalid, jsonschema errors alike
        return
    test.fail(f"accepted an invalid device.enroll envelope {msg}".strip())


def rekey(env: dict) -> dict:
    env["idempotency_key"] = project_device_enroll_idempotency_key(env["data"])
    return env


def reid(env: dict) -> dict:
    env["id"] = project_device_enroll_reply_id(env["data"]["command_id"], env["data"]["state"])
    return env


class DeviceEnrollCommandTests(unittest.TestCase):
    def test_fixtures_pass_both_gates(self):
        for name in COMMANDS + REPLIES:
            with self.subTest(name):
                both(load(name))

    def test_idempotency_key_is_the_device_identity(self):
        env = load("command.android")
        same = copy.deepcopy(env["data"])
        same["model"] = "Pixel 8 Pro"
        same["display_name"] = "another label"
        same["why"] = "a different reason"
        self.assertEqual(project_device_enroll_idempotency_key(same), env["idempotency_key"])
        other = copy.deepcopy(env["data"])
        other["serial"] = "PIXELLAB02"
        self.assertNotEqual(project_device_enroll_idempotency_key(other), env["idempotency_key"])
        expected = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                  "bloodbank.project.device.enroll|android|pixel-lab|PIXELLAB01|"))
        self.assertEqual(env["idempotency_key"], expected)

    def test_command_identity_rules(self):
        env = load("command.android")
        env["idempotency_key"] = str(uuid.uuid4())
        with self.assertRaises(ContractViolation):
            assert_contract(env)
        env = load("command.android")
        env["id"] = str(uuid.uuid4())
        with self.assertRaises(ContractViolation):
            assert_contract(env)
        env = load("command.android")
        env["ordering_key"] = "device:other"
        with self.assertRaises(ContractViolation):
            assert_contract(env)
        env = load("command.android")
        env["ordering_key"] = "project:mobile-deploy-hub"
        refused(self, env, "with a project bucket")

    def test_no_pairing_material_or_unknown_field_validates(self):
        for field, value in (("pairing_code", "123456"), ("pairing_handle", "h-1"), ("secret_ref", "op://x/y/z"),
                             ("password", "hunter2"), ("project", {"slug": "x"})):
            env = load("command.android")
            env["data"][field] = value
            with self.subTest(field):
                refused(self, env, f"carrying {field}")

    def test_the_stdlib_publish_path_refuses_pairing_material_too(self):
        # bb-emit publishes through assert_contract alone (the schema runs only under --check).
        for name in ("command.android", "reply.confirmed"):
            env = load(name)
            env["data"]["pairing_code"] = "123456"
            with self.subTest(name), self.assertRaises(ContractViolation):
                assert_contract(env)
        env = load("reply.failed")
        env["data"]["error"]["pairing_code"] = "123456"
        with self.assertRaises(ContractViolation):
            assert_contract(env)

    def test_android_needs_serial_and_model_and_no_udid(self):
        for field in ("serial", "model"):
            env = load("command.android")
            env["data"].pop(field)
            with self.subTest(field):
                refused(self, rekey(env), f"without {field}")
        env = load("command.android")
        env["data"]["udid"] = "00008110-001A2B3C4D5E"
        refused(self, rekey(env), "android with a udid")

    def test_ios_shape_is_valid_without_serial_and_refuses_one(self):
        both(load("command.ios"))
        env = load("command.ios")
        env["data"]["serial"] = "ABC"
        refused(self, rekey(env), "ios with a serial")

    def test_bad_names_paths_and_control_characters(self):
        cases = (("device_name", "has space"), ("device_name", "x" * 65), ("host", "/home/someone"),
                 ("why", "line\nbreak"), ("display_name", "x" * 81), ("platform", "windows"),
                 ("requested_by", ""))
        for field, value in cases:
            env = load("command.android")
            env["data"][field] = value
            if field == "device_name":
                env["ordering_key"] = f"device:{value}"
            with self.subTest(field=field, value=value[:20]):
                refused(self, rekey(env) if field in ("device_name", "platform") else env, f"{field}={value!r}")

    def test_command_requires_command_fields(self):
        for field in ("command_id", "idempotency_key", "delivery"):
            env = load("command.android")
            env.pop(field)
            with self.subTest(field):
                refused(self, env, f"without {field}")


class DeviceEnrollReplyTests(unittest.TestCase):
    def test_reply_is_caused_by_its_command_and_comes_from_the_hub(self):
        env = load("reply.confirmed")
        env["causationid"] = str(uuid.uuid4())
        with self.assertRaises(ContractViolation):
            assert_contract(env)
        for field in ("producer", "service"):
            env = load("reply.confirmed")
            env[field] = "holocene"
            with self.subTest(field), self.assertRaises(ContractViolation):
                assert_contract(env)

    def test_reply_id_is_one_per_command_and_state(self):
        env = load("reply.confirmed")
        env["id"] = str(uuid.uuid4())
        with self.assertRaises(ContractViolation):
            assert_contract(env)
        self.assertNotEqual(project_device_enroll_reply_id(env["data"]["command_id"], "pending"),
                            project_device_enroll_reply_id(env["data"]["command_id"], "confirmed"))

    def test_state_rules(self):
        env = load("reply.confirmed")
        env["data"].pop("device_id")
        refused(self, env, "confirmed without device_id")
        env = load("reply.confirmed")
        env["data"]["error"] = {"code": "internal", "message": "x", "retryable": True}
        refused(self, env, "confirmed with an error")
        env = reid(load("reply.failed"))
        env["data"].pop("error")
        refused(self, env, "failed without an error")
        env = load("reply.failed")
        env["data"]["device_id"] = "res-pixel-lab"
        refused(self, env, "failed with a device_id")
        env = load("reply.unavailable")
        env["data"]["error"]["code"] = "identity_mismatch"
        refused(self, env, "unavailable with a non-availability code")
        env = load("reply.pending")
        env["data"]["event_ids"] = [str(uuid.uuid4())]
        refused(self, env, "pending with event_ids")
        env = load("reply.pending")
        env["data"]["state"] = "done"
        env["id"] = project_device_enroll_reply_id(env["data"]["command_id"], "done")
        refused(self, env, "an unknown state")

    def test_reply_is_closed(self):
        env = load("reply.confirmed")
        env["data"]["pairing_code"] = "123456"
        refused(self, env, "reply carrying a pairing code")
        env = load("reply.failed")
        env["data"]["error"]["stderr"] = "adb: error"
        refused(self, env, "error with extra fields")


class DeviceEnrollKindParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = Draft202012Validator(
            load_schema_for("bloodbank.project.device.enroll"),
            registry=_build_registry(), format_checker=_draft202012_format_checker(Draft202012Validator),
        )

    def check_gates(self, env, accepted):
        errors = list(self.schema.iter_errors(env))
        self.assertEqual(not errors, accepted, [error.message for error in errors])
        if accepted:
            assert_contract(env)
        else:
            with self.assertRaises(ContractViolation):
                assert_contract(env)

    def test_command_kind_and_identity(self):
        for fixture in COMMANDS:
            original = load(fixture)
            self.check_gates(original, True)
            for value in ("phone", "tablet", "watch", "", None, True, 1, [], {}):
                env = copy.deepcopy(original)
                env["data"]["kind"] = value
                with self.subTest(fixture=fixture, kind=value):
                    self.check_gates(env, value in ("phone", "tablet"))
                    self.assertEqual(project_device_enroll_idempotency_key(env["data"]), original["idempotency_key"])

    def test_conflict_reply_envelope_and_payload_shape(self):
        valid = load("reply.failed")
        valid["data"]["error"].update(code="kind_conflict", stored_kind="phone", requested_kind="tablet")
        self.check_gates(valid, True)
        for field, value in (("device_id", "registry-id"), ("already_enrolled", False),
                             ("host", ""), ("host", 42), ("host", "bad host"),
                             ("event_ids", []), ("event_ids", ["not-a-uuid"])):
            env = copy.deepcopy(valid)
            env["data"][field] = value
            with self.subTest(field=field, value=value):
                self.check_gates(env, False)
        env = copy.deepcopy(valid)
        env["data"]["event_ids"] = [str(uuid.uuid4())]
        self.check_gates(env, True)
        for field in ("command_id", "idempotency_key", "device_name", "state", "error", "timestamp"):
            env = copy.deepcopy(valid)
            del env["data"][field]
            with self.subTest(missing_data=field):
                self.check_gates(env, False)
        for value in (None, "yesterday", "2026-02-31T12:00:00Z", 123):
            env = copy.deepcopy(valid)
            env["data"]["timestamp"] = value
            with self.subTest(timestamp=value):
                self.check_gates(env, False)
        for field in ("specversion", "id", "source", "type", "subject", "time", "datacontenttype",
                      "dataschema", "correlationid", "causationid", "producer", "service", "kind",
                      "domain", "schemaref", "actor", "ordering_key", "data"):
            env = copy.deepcopy(valid)
            del env[field]
            with self.subTest(missing_envelope=field):
                self.check_gates(env, False)
        for field, value in (("specversion", "2.0"), ("source", ""), ("time", "yesterday"),
                             ("datacontenttype", "text/plain"), ("dataschema", "wrong"),
                             ("schemaref", "wrong"), ("correlationid", "wrong")):
            env = copy.deepcopy(valid)
            env[field] = value
            with self.subTest(envelope=field):
                self.check_gates(env, False)
        for field, value in (("type", 1), ("agent_id", True), ("cli", [])):
            env = copy.deepcopy(valid)
            env["actor"][field] = value
            with self.subTest(actor=field):
                self.check_gates(env, False)

    def test_conflict_shapes_and_closed_error(self):
        original = load("reply.failed")
        self.check_gates(original, True)
        for stored in ("phone", "tablet"):
            for requested in ("phone", "tablet"):
                env = copy.deepcopy(original)
                env["data"]["error"].update(code="kind_conflict", stored_kind=stored, requested_kind=requested)
                with self.subTest(stored=stored, requested=requested):
                    self.check_gates(env, True)
        valid = copy.deepcopy(original)
        valid["data"]["error"].update(code="kind_conflict", stored_kind="phone", requested_kind="tablet")
        for field in ("stored_kind", "requested_kind"):
            for value in (None, "watch", "", True, 1, [], {}):
                env = copy.deepcopy(valid)
                env["data"]["error"][field] = value
                with self.subTest(field=field, value=value):
                    self.check_gates(env, False)
            env = copy.deepcopy(valid)
            del env["data"]["error"][field]
            self.check_gates(env, False)
            env = copy.deepcopy(original)
            env["data"]["error"][field] = "phone"
            self.check_gates(env, False)
        for field, bad_values in (("message", (None, "", 1, "bad\x01text", "x" * 501)),
                                  ("retryable", (None, "yes", 1))):
            for value in bad_values:
                env = copy.deepcopy(valid)
                env["data"]["error"][field] = value
                with self.subTest(field=field, value=repr(value)[:40]):
                    self.check_gates(env, False)
            env = copy.deepcopy(valid)
            del env["data"]["error"][field]
            self.check_gates(env, False)
        env = copy.deepcopy(valid)
        env["data"]["error"]["pairing_code"] = "123456"
        self.check_gates(env, False)
        env = copy.deepcopy(valid)
        env["data"]["state"] = "unavailable"
        reid(env)
        self.check_gates(env, False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
