"""Every CLI reports a hook under one shared name (CANDYS-64).

Claude Code published none at all, and the other CLIs spelled ten concepts 23 ways. The names are
`lifecycle.*.role` in hooks.master.json, repeated as a constant for the hot path and declared in each
event's schema: these tests hold the three together and run every binding that publishes.
"""
import json
import os
import unittest
from unittest.mock import patch
from pathlib import Path

from hook_runner import SERVICE_DIR, published

from core.event_map import HOOK_OF_TYPE

MASTER = json.loads((SERVICE_DIR / "hooks.master.json").read_text())
SCHEMAS = Path(SERVICE_DIR).parents[1] / "schemas"


class HookNames(unittest.TestCase):
    def test_the_constant_is_the_ssot(self):
        self.assertEqual(HOOK_OF_TYPE, {entry["type"]: entry["role"] for entry in MASTER["lifecycle"].values()})
        self.assertEqual(len(set(HOOK_OF_TYPE.values())), len(HOOK_OF_TYPE), "one name per concept")

    def test_each_schema_declares_the_name_its_event_carries(self):
        for ce_type, name in HOOK_OF_TYPE.items():
            with self.subTest(type=ce_type):
                platform, domain, rest = ce_type.split(".", 2)
                schema = json.loads((SCHEMAS / platform / domain / f"{rest}.json").read_text())
                fields = schema["properties"]["data"]["properties"]
                self.assertEqual(fields["hook"]["const"], name)
                self.assertIn("native_hook", fields)

    def test_every_binding_that_publishes_says_which_hook_it_was(self):
        checked = 0
        for cli, agent in MASTER["agents"].items():
            for binding in agent["bindings"]:
                if not binding.get("lifecycle") or not binding.get("arg"):
                    continue  # an alert never reaches the trail; a watcher is not run from here
                with self.subTest(cli=cli, hook=binding["native"]):
                    data = published(cli, binding["arg"], {"session_id": "s1", "tool_name": "Bash",
                                                           "hook_event_name": binding["native"]})["data"]
                    self.assertEqual(data["hook"], binding["role"])
                    self.assertEqual(data["native_hook"], binding["native"])
                    checked += 1
        self.assertGreater(checked, 50)

    def test_candybar_invocation_is_only_on_session_start_for_every_cli(self):
        valid = "12345678-1234-1234-1234-123456789abc"
        count = 0
        for cli, agent in MASTER["agents"].items():
            for binding in agent["bindings"]:
                if binding.get("role") != "session_start" or not binding.get("arg"):
                    continue
                for value in (valid, valid.upper(), "invalid", ""):
                    with self.subTest(cli=cli, value=value), patch.dict(os.environ, {"CANDYBAR_INVOCATION_ID": value}):
                        data = published(cli, binding["arg"], {"session_id": "s1", "hook_event_name": binding["native"]})["data"]
                        self.assertEqual(data.get("candybar_invocation_id"), valid if value == valid else None)
                count += 1
        self.assertGreater(count, 3)
        with patch.dict(os.environ, {"CANDYBAR_INVOCATION_ID": valid}):
            data = published("opencode", "tool.execute.before", {"session_id": "s1", "tool_name": "bash"})["data"]
            self.assertNotIn("candybar_invocation_id", data)

    def test_hermes_payload_invocation_takes_precedence_over_gateway_environment(self):
        valid = "12345678-1234-1234-1234-123456789abc"
        with patch.dict(os.environ, {"CANDYBAR_INVOCATION_ID": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}):
            data = published("hermes", "on_session_start", {"session_id": "s1", "extra": {"candybar_invocation_id": valid}})["data"]
        self.assertEqual(data["candybar_invocation_id"], valid)

    def test_a_cli_that_sends_no_event_name_is_still_named(self):
        data = published("opencode", "tool.execute.before", {"session_id": "s1", "tool_name": "bash"})["data"]
        self.assertEqual((data["hook"], data["native_hook"]), ("pre_tool", "tool.execute.before"))


if __name__ == "__main__":
    unittest.main()
