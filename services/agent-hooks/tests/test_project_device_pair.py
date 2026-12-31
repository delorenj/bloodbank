"""bloodbank.project.device.pair: pair a phone with the hub's adb, with the code kept off the bus (MOBI-82).

The command carries a one-time handle, never the six-digit code; the reply carries one of four outcomes.
Both have a schema of their own, and both gates must refuse whatever could smuggle the code in: the stdlib
contract (assert_contract, all a publisher without jsonschema has) and the JSON Schema (validate_envelope).
"""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "agent-hooks"))

from core.validate import (  # noqa: E402
    EPHEMERAL_REPLY_OUTCOMES,
    ContractViolation,
    assert_contract,
    ephemeral_reply_id,
    validate_envelope,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CODE = "482913"


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"project.device.pair.{name}.json").read_text())


def changed(name: str, change) -> dict:
    env = copy.deepcopy(load(name))
    change(env)
    return env


def answered(outcome: str) -> dict:
    env = load("reply.success")
    env["data"].update(outcome=outcome, retryable=outcome == "secret_unavailable")
    env["id"] = ephemeral_reply_id(env["type"], env["data"]["command_id"], outcome)
    return env


class DevicePairTests(unittest.TestCase):
    def both_refuse(self, env):
        with self.assertRaises(ContractViolation):
            assert_contract(env)
        self.schema_refuses(env)

    def schema_refuses(self, env):
        with self.assertRaises(Exception):
            validate_envelope(env)

    def test_the_command_and_every_answer_pass_both_gates(self):
        for env in (load("command"), *map(answered, sorted(EPHEMERAL_REPLY_OUTCOMES))):
            with self.subTest(env["kind"], outcome=env["data"].get("outcome")):
                assert_contract(env)
                validate_envelope(env)

    def test_neither_gate_takes_anything_beside_the_handle(self):
        for name in ("command", "reply.success"):
            for key in ("code", "pairing_code", "error", "message"):
                with self.subTest(name, key=key):
                    env = changed(name, lambda env: env["data"].update({key: CODE}))
                    self.both_refuse(env)
                    with self.assertRaises(ContractViolation) as refused:
                        assert_contract(env)
                    self.assertNotIn(CODE, str(refused.exception))

    def test_the_schema_closes_every_level_of_the_command(self):
        for where in (("scope",), ("scope", "parameters"), ("scope", "resource"), ("secret_ref",)):
            def add(env):
                inner = env["data"]
                for key in where:
                    inner = inner[key]
                inner["code"] = CODE
            with self.subTest(where):
                self.schema_refuses(changed("command", add))

    def test_the_scope_names_one_pairing_service_and_endpoint(self):
        def scope(env):
            return env["data"]["scope"]
        for label, change in {
            "another operation": lambda env: scope(env).update(operation="wireless_connect"),
            "another kind": lambda env: scope(env)["resource"].update(kind="android_device"),
            "not a pairing service": lambda env: scope(env)["resource"].update(id="FIXTURE0001"),
            "no address": lambda env: scope(env)["parameters"].pop("address"),
            "port as text": lambda env: scope(env)["parameters"].update(port="37123"),
            "port out of range": lambda env: scope(env)["parameters"].update(port=65536),
        }.items():
            with self.subTest(label):
                self.schema_refuses(changed("command", change))

    def test_an_answer_belongs_to_its_command(self):
        other = "00000000-0000-4000-8000-000000000001"
        for label, change in {
            "id": lambda env: env.update(id=other),
            "causation": lambda env: env.update(causationid=other),
            "command": lambda env: env["data"].update(command_id=other),
            "retryable": lambda env: env["data"].update(retryable=True),
            "outcome": lambda env: env["data"].update(outcome="paired"),
        }.items():
            with self.subTest(label), self.assertRaises(ContractViolation):
                assert_contract(changed("reply.success", change))

    def test_the_command_id_is_the_envelope_id(self):
        with self.assertRaises(ContractViolation):
            assert_contract(changed("command", lambda env: env.update(id="00000000-0000-4000-8000-000000000001")))

    def test_it_is_not_an_event(self):
        env = load("command")
        env.update(kind="event", subject="bloodbank.evt.project.device.pair")
        with self.assertRaises(ContractViolation):
            assert_contract(env)

    def test_the_stored_command_never_accepts_a_code_through_enroll(self):
        """The pairing journey did not open the enrollment command (MOBI-60): it still refuses all of it."""
        for key, value in {"pairing_code": CODE, "secret_ref": load("command")["data"]["secret_ref"]}.items():
            env = json.loads((FIXTURES / "project.device.enroll.command.android.json").read_text())
            env["data"][key] = value
            with self.subTest(key):
                self.both_refuse(env)

    def test_ordinary_bb_emit_input_cannot_carry_the_code(self):
        data = {"scope": load("command")["data"]["scope"], "code": CODE}
        ran = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "bb-emit"), "--check", "--kind", "command",
             "--type", "bloodbank.project.device.pair", "--data", json.dumps(data)],
            capture_output=True, text=True, timeout=60)
        self.assertNotEqual(ran.returncode, 0)


if __name__ == "__main__":
    unittest.main()
