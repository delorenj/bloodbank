"""bin/bb-emit --check for bloodbank.project.artifact.create (I-16, story 1.1).

The operator's dry run must derive what the validator demands: the command id is the envelope id,
the idempotency_key is the AD-5 formula over the payload (not the generic uuid5 over the correlation),
and a 4-token type whose action only a command may carry is a command without repeating --kind.
Runs the real script as a subprocess, so what it prints is what a producer author sees.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
BB_EMIT = REPO / "bin" / "bb-emit"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
TYPE = "bloodbank.project.artifact.create"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"project.artifact.create.{name}.json").read_text())


def run(*args: str, data: dict | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    argv = [sys.executable, str(BB_EMIT), "--check", *args]
    # An inherited $BLOODBANK_CORRELATION_ID / $BLOODBANK_CAUSATION_ID (agent sessions export
    # them) would change the derived lineage, so each test states the environment it means.
    proc_env = {k: v for k, v in os.environ.items()
                if k not in ("BLOODBANK_CORRELATION_ID", "BLOODBANK_CAUSATION_ID")}
    proc_env.update(env or {})
    return subprocess.run(
        argv, input=json.dumps(data) if data is not None else "", capture_output=True, text=True,
        timeout=60, env=proc_env,
    )


def printed(out: str) -> dict:
    """The '  label   value' lines of the --check printout."""
    rows = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            rows[parts[0]] = parts[1]
    return rows


class CheckDerivesTheCommand(unittest.TestCase):
    def test_inline_command_passes_with_the_ad5_key(self):
        cmd = fixture("command.inline")
        proc = run("--type", TYPE, data=cmd["data"])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        rows = printed(proc.stdout)
        self.assertTrue(proc.stdout.startswith(f"PASS  {TYPE}"))
        self.assertEqual(rows["kind"], "command")
        self.assertEqual(rows["type"], TYPE)
        self.assertEqual(rows["subject"], "bloodbank.cmd.project.artifact.create")
        self.assertEqual(rows["schemaref"], "bloodbank.project.artifact.create.v1")
        self.assertEqual(rows["dataschema"], "apicurio://holyfields/bloodbank.project.artifact.create/versions/1")
        self.assertEqual(rows["idempotency_key"], cmd["idempotency_key"])
        self.assertEqual(rows["ordering_key"], "project:bloodbank")
        self.assertIn("yes", rows["schema"])
        uuid.UUID(rows["command_id"])

    def test_print_ids_shows_id_equal_to_command_id(self):
        cmd = fixture("command.inline")
        proc = run("--type", TYPE, "--print-ids", "--command-id", cmd["command_id"], data=cmd["data"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ids = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(ids["id"], cmd["command_id"])
        self.assertEqual(ids["command_id"], cmd["command_id"])
        self.assertEqual(ids["idempotency_key"], cmd["idempotency_key"])
        # AD-6: with no --correlation and no $BLOODBANK_CORRELATION_ID the command
        # roots its own correlation.
        self.assertEqual(ids["correlationid"], cmd["command_id"])

    def test_correlation_env_and_flag_win_over_command_id(self):
        cmd = fixture("command.inline")
        env_corr = "11111111-2222-4333-8444-555555555555"
        flag_corr = "66666666-7777-4888-9999-aaaaaaaaaaaa"
        proc = run("--type", TYPE, "--print-ids", "--command-id", cmd["command_id"],
                   data=cmd["data"], env={"BLOODBANK_CORRELATION_ID": env_corr})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout.strip().splitlines()[-1])["correlationid"], env_corr)
        proc = run("--type", TYPE, "--print-ids", "--command-id", cmd["command_id"],
                   "--correlation", flag_corr, data=cmd["data"],
                   env={"BLOODBANK_CORRELATION_ID": env_corr})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout.strip().splitlines()[-1])["correlationid"], flag_corr)

    def test_causation_env_fills_a_null_causationid(self):
        cmd = fixture("command.inline")
        cause = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
        proc = run("--type", TYPE, "--command-id", cmd["command_id"], data=cmd["data"],
                   env={"BLOODBANK_CAUSATION_ID": cause})
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(printed(proc.stdout).get("causationid"), cause)
        proc = run("--type", TYPE, "--command-id", cmd["command_id"], data=cmd["data"])
        self.assertEqual(printed(proc.stdout).get("causationid"), "None")

    def test_ref_and_share_payloads(self):
        for name in ("command.ref", "command.share"):
            with self.subTest(name):
                cmd = fixture(name)
                proc = run("--type", TYPE, data=cmd["data"])
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertEqual(printed(proc.stdout)["idempotency_key"], cmd["idempotency_key"])

    def test_video_and_gallery_payloads_print_the_video_key(self):
        """Story 3.1: the key covers source manifest + options (AD-5), so bb-emit must derive the
        same one the validator demands, not the page/file formula."""
        for name in ("command.video", "command.video-lang", "command.gallery"):
            with self.subTest(name):
                cmd = fixture(name)
                proc = run("--type", TYPE, data=cmd["data"])
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertTrue(proc.stdout.startswith(f"PASS  {TYPE}"))
                self.assertEqual(printed(proc.stdout)["idempotency_key"], cmd["idempotency_key"])

    def test_video_option_changes_the_printed_key_but_token_source_does_not(self):
        cmd = fixture("command.video")
        retitled = json.loads(json.dumps(cmd["data"]))
        retitled["artifact"]["video"]["title"] = "Another title"
        proc = run("--type", TYPE, data=retitled)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotEqual(printed(proc.stdout)["idempotency_key"], cmd["idempotency_key"])
        rerun = json.loads(json.dumps(cmd["data"]))
        rerun["artifact"]["video"]["token_source"] = "existing"
        proc = run("--type", TYPE, data=rerun)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(printed(proc.stdout)["idempotency_key"], cmd["idempotency_key"])

    def test_a_malformed_caption_language_fails_the_check(self):
        data = json.loads(json.dumps(fixture("command.video-lang")["data"]))
        data["artifact"]["video"]["captions"]["lang"] = "pt_BR"
        proc = run("--type", TYPE, data=data)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("captions.lang", proc.stderr + proc.stdout)

    def test_an_external_video_fails_the_check(self):
        data = fixture("command.video")["data"]
        data["artifact"].update(audience="external", share_token="0" * 32)
        proc = run("--type", TYPE, data=data)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("external video", proc.stderr)

    def test_subject_form_and_explicit_kind(self):
        cmd = fixture("command.inline")
        for extra in (("--type", "bloodbank.cmd.project.artifact.create"), ("--type", TYPE, "--kind", "command")):
            with self.subTest(extra=extra):
                proc = run(*extra, data=cmd["data"])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(printed(proc.stdout)["idempotency_key"], cmd["idempotency_key"])

    def test_share_token_changes_the_key(self):
        cmd = fixture("command.share")
        other = json.loads(json.dumps(cmd["data"]))
        other["artifact"]["share_token"] = "f" * 32
        proc = run("--type", TYPE, data=other)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotEqual(printed(proc.stdout)["idempotency_key"], cmd["idempotency_key"])

    def test_a_refused_payload_fails_the_check(self):
        data = fixture("command.inline")["data"]
        data["artifact"]["audience"] = "secret"
        proc = run("--type", TYPE, data=data)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("audience", proc.stderr)

    def test_a_private_command_checks_clean_and_derives_the_dateless_key(self):
        cmd = fixture("command.private")
        proc = run("--type", TYPE, data=cmd["data"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(printed(proc.stdout)["idempotency_key"], cmd["idempotency_key"])

    def test_a_path_escape_fails_the_check(self):
        data = fixture("command.inline")["data"]
        data["artifact"]["files"][0]["path"] = "../escape.html"
        proc = run("--type", TYPE, data=data)
        self.assertEqual(proc.returncode, 1)

    def test_empty_payload_is_the_name_question_only(self):
        proc = run("--type", TYPE)
        self.assertEqual(proc.returncode, 1)  # a command with no payload cannot satisfy the invariants
        self.assertIn("naming contract", proc.stderr + proc.stdout)

    def test_event_types_keep_their_default_kind(self):
        proc = run("--type", "bloodbank.repo.decision.recorded", "--data", "{}")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(printed(proc.stdout)["kind"], "event")
        self.assertNotIn("command_id", printed(proc.stdout))


if __name__ == "__main__":
    unittest.main()
