"""BB-70 offline CLI fixtures: real validated gateway facts; no broker connection."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services/agent-hooks"))
sys.path.insert(0, str(ROOT / "services/hermes-gateway"))
from core.review_feedback import build_command, evidence_state, feedback_digest
from bloodbank_hermes_gateway.contract import (
    Invocation, final_answer_event, queued_event, started_events, terminal_events,
)

CLI = ROOT / "bin/bb-emit"
ARGS = [sys.executable, str(CLI), "--type", "bloodbank.review.feedback.send", "--feedback-evidence"]


def row():
    value = {
        "submissionId": str(uuid.uuid4()), "projectId": "greeninbetween",
        "revisionId": "b" * 64, "artifactId": "artifact-1",
        "author": "reviewer@example.com", "recipient": "green-in-between-pm",
        "note": "Review this scene.",
        "annotations": [{"id": "saved-1", "version": 2, "author": "reviewer@example.com",
                         "kind": "text", "anchor": {"quote": "scene"}, "comment": "Spacing",
                         "updatedAt": "2026-11-27T12:00:00Z"}],
        "correlationId": str(uuid.uuid4()), "createdAt": "2026-11-27T12:00:00Z",
    }
    value["digest"] = feedback_digest(value)
    return value


def facts(value):
    command = build_command(value)
    invocation = Invocation.from_envelope(command, value["recipient"], "feedback")
    return command, {
        "queued": queued_event(invocation),
        "running": started_events(invocation)[1],
        "answered": final_answer_event(invocation, role="assistant", final_answer=True,
            text="Native review answer", native_session_id="observed-session", native_turn_id="observed-turn"),
        "failed": terminal_events(invocation, outcome="failure")[0],
        "uncertain": terminal_events(invocation, outcome="failure", failure_code="feedback_execution_uncertain")[0],
        "completed": terminal_events(invocation, outcome="success")[0],
    }


@pytest.fixture
def offline(tmp_path):
    # sitecustomize runs inside the CLI process before bb-emit imports anything.
    # A socket attempt writes a marker even if the CLI masks the exception.
    (tmp_path / "sitecustomize.py").write_text(
        "import socket,sys,pathlib\n"
        f"marker=pathlib.Path({str(tmp_path / 'socket-called')!r})\n"
        "def forbidden(*a,**kw): marker.write_text('socket attempted'); raise AssertionError('socket forbidden')\n"
        "socket.create_connection=forbidden\n"
        "socket.socket.connect=forbidden\n"
        "socket.socket.send=forbidden\n"
        "sys.addaudithook(lambda name,args: forbidden() if name in ('socket.connect','socket.sendto') else None)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "BLOODBANK_SCHEMAS_DIR": str(ROOT / "schemas")}

    def run(payload, *flags, raw=False, env_override=None):
        result = subprocess.run(ARGS + list(flags), input=payload if raw else json.dumps(payload),
                                text=True, capture_output=True, timeout=15, env=env_override or env)
        assert not (tmp_path / "socket-called").exists(), "evidence CLI attempted socket I/O"
        return result
    return run


@pytest.mark.parametrize("phase,expected", [
    ("queued", "queued"), ("running", "running"), ("answered", "answered"),
    ("failed", "failed"), ("uncertain", "uncertain"), ("completed", None),
])
def test_real_gateway_facts(offline, phase, expected):
    saved = row()
    command, events = facts(saved)
    event = events[phase]
    original = copy.deepcopy(event)
    result = offline({"row": saved, "event": event, "profile": saved["recipient"]})
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout.count("\n") == 1
    assert json.loads(result.stdout) == {"state": expected, "fact_id": event["id"],
                                         "error_code": event["data"].get("error_code")}
    assert event == original
    assert evidence_state(command, event, profile=saved["recipient"]) == expected


@pytest.mark.parametrize("mutation", [
    "profile", "recipient", "submission", "revision", "lineage", "digest",
    "fact_id", "causation", "lane", "command_digest", "native_session",
    "native_turn", "missing_native_session", "empty", "silent", "interim",
    "command_event_id", "issuer", "context",
])
def test_spoofed_or_nonfinal_facts_remain_null(offline, mutation):
    saved = row()
    command, events = facts(saved)
    event = copy.deepcopy(events["answered"])
    profile = saved["recipient"]
    if mutation == "profile": profile = "bloodbank-pm"
    elif mutation == "recipient": event["data"]["profile_name"] = "bloodbank-pm"
    elif mutation == "submission": saved = row()
    elif mutation == "revision": saved["revisionId"] = "c" * 64
    elif mutation == "lineage": event["data"]["command_id"] = str(uuid.uuid4())
    elif mutation in ("digest", "command_digest"): event["data"]["command_digest"] = "0" * 64
    elif mutation == "fact_id": event["id"] = str(uuid.uuid4())
    elif mutation == "causation": event["causationid"] = str(uuid.uuid4())
    elif mutation == "lane": event["data"]["lane"] = "batch"
    elif mutation == "command_event_id": event["data"]["command_event_id"] = str(uuid.uuid4())
    elif mutation == "issuer": event["data"]["issuer"] = {"type": "operator", "agent_id": "other"}
    elif mutation == "context": event["data"]["context"]["review_feedback"]["revisionId"] = "c" * 64
    elif mutation == "native_session": event["data"]["native_session_id"] = " "
    elif mutation == "native_turn": event["data"]["native_turn_id"] = " "
    elif mutation == "missing_native_session": event["data"].pop("native_session_id")
    elif mutation == "empty": event["data"]["text"] = " "
    elif mutation == "silent": event["data"]["text"] = "[SILENT]"
    elif mutation == "interim": event["data"]["final_answer"] = False
    result = offline({"row": saved, "event": event, "profile": profile})
    if mutation == "empty":
        assert result.returncode != 0 and not result.stdout
        assert result.stderr.strip() == "bb-emit: feedback evidence unavailable"
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"state": None, "fact_id": event["id"], "error_code": None}


@pytest.mark.parametrize("payload", [
    {}, {"row": {}, "event": {}, "profile": "green-in-between-pm"},
    {"row": "not a row", "event": {}, "profile": "green-in-between-pm"},
    {"row": None, "event": {}, "profile": "green-in-between-pm"},
])
def test_unavailable_input_is_safe_and_nonzero(offline, payload):
    result = offline(payload)
    assert result.returncode != 0 and result.stdout == ""
    assert result.stderr.strip() == "bb-emit: feedback evidence unavailable"


def test_invalid_json_schema_and_guarded_flags(offline):
    saved = row()
    _, events = facts(saved)
    payload = {"row": saved, "event": events["queued"], "profile": saved["recipient"]}
    invalid = copy.deepcopy(payload)
    invalid["event"].pop("id")
    for input_value, flags, raw in [
        ("{PRIVATE_REVIEW_MARKER", (), True), (payload, ("--feedback-submission",), False),
        (payload, ("--check",), False), (payload, ("--type", "bloodbank.agent.invocation.started"), False),
        (invalid, (), False),
    ]:
        result = offline(input_value, *flags, raw=raw)
        assert result.returncode != 0 and not result.stdout
        assert result.stderr.strip() == "bb-emit: feedback evidence unavailable"
        assert "PRIVATE_REVIEW_MARKER" not in result.stderr


def test_missing_schema_or_helper_cannot_evaluate(offline, tmp_path):
    saved = row()
    _, events = facts(saved)
    payload = {"row": saved, "event": events["queued"], "profile": saved["recipient"]}
    env = {**os.environ, "BLOODBANK_SCHEMAS_DIR": str(tmp_path / "no-schemas")}
    result = offline(payload, env_override=env)
    assert result.returncode != 0 and result.stdout == ""
    assert result.stderr.strip() == "bb-emit: feedback evidence unavailable"
    # An isolated lifted-out script cannot load the helper or schema but must not emit.
    lifted = tmp_path / "bb-emit"
    lifted.write_bytes(CLI.read_bytes())
    result = subprocess.run([sys.executable, str(lifted), "--type", "bloodbank.review.feedback.send",
                             "--feedback-evidence"], input=json.dumps(payload), text=True,
                            capture_output=True, env={**os.environ, "PYTHONPATH": str(tmp_path)}, timeout=15)
    assert result.returncode != 0 and result.stdout == ""
    assert result.stderr.strip() == "bb-emit: feedback evidence unavailable"


def test_existing_feedback_and_generic_dry_run_contracts(offline):
    saved = row()
    check = subprocess.run([sys.executable, str(CLI), "--type", "bloodbank.review.feedback.send",
                            "--feedback-submission", "--check"], input=json.dumps(saved), text=True,
                           capture_output=True, timeout=15)
    assert check.returncode == 0, check.stderr
    assert json.loads(check.stdout)["command_id"] == build_command(saved)["command_id"]
    generic = subprocess.run([sys.executable, str(CLI), "--type", "bloodbank.audio.transcription.completed",
                              "--check"], input="", text=True, capture_output=True, timeout=15)
    assert generic.returncode == 0, generic.stderr
    assert "PASS  bloodbank.audio.transcription.completed" in generic.stdout
    refused = subprocess.run([sys.executable, str(CLI), "--type", "bloodbank.review.feedback.send",
                              "--check"], input=json.dumps(saved), text=True, capture_output=True, timeout=15)
    assert refused.returncode != 0 and refused.stdout == ""


@pytest.mark.parametrize("flags", [
    ("--schema-version", "PRIVATE_ARG"),
    ("--kind", "PRIVATE_ARG"),
    ("--port", "PRIVATE_ARG"),
    ("--unknown", "PRIVATE_ARG"),
    ("--actor", ""),
    ("--command-id", ""),
])
def test_parser_and_conflict_errors_never_echo_arguments(offline, flags):
    saved = row()
    _, events = facts(saved)
    result = offline({"row": saved, "event": events["queued"],
                      "profile": saved["recipient"]}, *flags)
    assert result.returncode != 0 and not result.stdout
    assert result.stderr.strip() == "bb-emit: feedback evidence unavailable"
    assert "PRIVATE_ARG" not in result.stderr


def test_evidence_missing_type_is_sanitized(offline):
    result = offline({}, "--schema-version", "PRIVATE_ARG")
    assert result.returncode != 0 and not result.stdout
    assert result.stderr.strip() == "bb-emit: feedback evidence unavailable"


def test_missing_required_type_without_duplicate_flags(offline):
    result = subprocess.run([sys.executable, str(CLI), "--feedback-evidence"],
                            input="{}", text=True, capture_output=True, timeout=15)
    assert result.returncode != 0 and result.stdout == ""
    assert result.stderr.strip() == "bb-emit: feedback evidence unavailable"


@pytest.mark.parametrize("raw", [
    '{"x":' + '9' * 5000 + '}',
    '[' * 20000 + '0' + ']' * 20000,
    '{"x":NaN}',
    '{"x":Infinity}',
])
def test_decoder_limit_and_nonfinite_inputs_fail_safely(offline, raw):
    result = offline(raw, raw=True)
    assert result.returncode != 0 and result.stdout == ""
    assert result.stderr.strip() == "bb-emit: feedback evidence unavailable"


def test_strict_utf8_input_fails_safely(offline, tmp_path):
    env = {**os.environ, "PYTHONPATH": str(tmp_path),
           "PYTHONIOENCODING": "utf-8:strict"}
    result = subprocess.run(ARGS, input=b"\xffPRIVATE_RAW_MARKER", capture_output=True,
                            timeout=15, env=env)
    assert result.returncode != 0 and result.stdout == b""
    assert result.stderr == b"bb-emit: feedback evidence unavailable\n"
    assert not (tmp_path / "socket-called").exists()


@pytest.mark.parametrize("code", [
    {"token": "PRIVATE_ERROR_SECRET", "body": "PRIVATE_REVIEW_BODY"},
    "PRIVATE_ERROR_SECRET\nPRIVATE_REVIEW_BODY",
    ["PRIVATE_ERROR_SECRET"],
])
def test_serializable_candidate_error_code_is_passed_through(offline, code):
    saved = row()
    _, events = facts(saved)
    event = events["queued"]
    event["data"]["error_code"] = code
    result = offline({"row": saved, "event": event, "profile": "bloodbank-pm"})
    assert result.returncode == 0, result.stderr
    assert result.stderr == "" and result.stdout.count("\n") == 1
    assert json.loads(result.stdout) == {"state": None, "fact_id": event["id"],
                                         "error_code": code}


@pytest.mark.parametrize("flag", [
    "--feedback-e", "--feedback-ev", "--feedback-evi", "--feedback-evid",
    "--feedback-evide", "--feedback-eviden", "--feedback-evidenc",
    "--feedback-evidence",
])
@pytest.mark.parametrize("with_value", [False, True])
def test_argparse_recognized_evidence_spellings_have_private_errors(offline, tmp_path, flag, with_value):
    saved = row()
    _, events = facts(saved)
    payload = {"row": saved, "event": events["queued"], "profile": saved["recipient"]}
    token = flag + '=PRIVATE_ARG_SECRET' if with_value else flag
    # Bypass the canonical ARGS so this probe tests the alternate spelling.
    env = {**os.environ, "PYTHONPATH": str(tmp_path),
           "BLOODBANK_SCHEMAS_DIR": str(ROOT / "schemas")}
    result = subprocess.run(
        [sys.executable, str(CLI), "--type", "bloodbank.review.feedback.send",
         token, "--kind", "PRIVATE_ARG_SECRET"],
        input=json.dumps(payload), text=True, capture_output=True, timeout=15,
        env=env,
    )
    assert not (tmp_path / "socket-called").exists()
    assert result.returncode != 0 and result.stdout == ""
    assert result.stderr == "bb-emit: feedback evidence unavailable\n"


def test_unambiguous_evidence_abbreviation_still_evaluates(offline, tmp_path):
    saved = row()
    _, events = facts(saved)
    result = subprocess.run(
        [sys.executable, str(CLI), "--type", "bloodbank.review.feedback.send", "--feedback-evid"],
        input=json.dumps({"row": saved, "event": events["queued"], "profile": saved["recipient"]}),
        text=True, capture_output=True, timeout=15,
        env={**os.environ, "PYTHONPATH": str(tmp_path), "BLOODBANK_SCHEMAS_DIR": str(ROOT / "schemas")},
    )
    assert not (tmp_path / "socket-called").exists()
    assert result.returncode == 0 and result.stderr == ""
    assert json.loads(result.stdout) == {"state": "queued", "fact_id": events["queued"]["id"], "error_code": None}


@pytest.mark.parametrize("code", ["\ud800", 1e9999])
def test_unserializable_error_code_is_unavailable_without_partial_output(offline, code):
    saved = row()
    _, events = facts(saved)
    event = events["queued"]
    event["data"]["error_code"] = code
    result = offline({"row": saved, "event": event, "profile": saved["recipient"]})
    assert result.returncode != 0 and result.stdout == ""
    assert result.stderr.strip() == "bb-emit: feedback evidence unavailable"
