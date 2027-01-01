"""BB-64 private disposable child-boundary and exact journal readback tests.

Typed-category fixtures prove the consumer contract. Set CANDYSTORE_CLI_SOURCE to a
CandyStore checkout to run its real CLI against an owned HTTP endpoint as well.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pytest

HUB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HUB))
import concerns
from child_evidence import child_evidence
from hub import Handler, Server, decode_result, run_handler
from core.validate import validate_envelope
from receipts import ReceiptStore, now_iso

PRIVATE = "private-test-prompt-context-command-url-env-credential-canary"
PRIVATE_VALUES = (PRIVATE, "https://bb64.invalid/private?value=fixture-only",
                  "fixture-shell-command --private-argument", "fixture-environment-value",
                  "fixture-credential-not-a-real-secret", "fixture-exception-message")


@pytest.fixture
def sandbox():
    with tempfile.TemporaryDirectory(prefix="b64-") as directory:
        root = Path(directory)
        root.chmod(0o700)
        yield root


def environment(root, cli="claude", native="SessionStart"):
    # Never pass live application credentials, config, broker or agent state.
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root),
            "TMPDIR": str(root), "XDG_STATE_HOME": str(root / "state"), "PYTHONDONTWRITEBYTECODE": "1",
            "BB_HOOK_CLI": cli, "BB_HOOK_NATIVE": native, "CANDYSTORE_CONTEXT": "1",
            "CANDYSTORE_URL": "http://127.0.0.1:1", "PRIVATE_TEST_VALUE": PRIVATE}


def binary(root, source):
    path = root / ".local/bin/candystore"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n" + source)
    path.chmod(0o700)
    return path


def adapter(root, cli, native, *, first=True):
    return subprocess.run(
        [sys.executable, str(HUB / "concerns.py"), "candystore-context"],
        input=json.dumps({"cwd": str(root), "session_id": "fixture-native-session",
                          "prompt": PRIVATE, "tool_input": {"command": PRIVATE},
                          "extra": {"is_first_turn": first}}),
        env=environment(root, cli, native), cwd=root, capture_output=True, text=True,
        timeout=7, check=False,
    )


def readback(root, result, cli, native):
    store = ReceiptStore(root / "receipts.sqlite3")
    iid = f"fixture-{cli}-{native}"
    store.claim({"invocation_id": iid, "cli": cli, "native": native,
                 "role": "session_start", "event_type": None, "session_id": "fixture-native-session",
                 "identity_kind": "provided", "received_at": now_iso()})
    store.select(iid, "candystore-context", "sync")
    # Exercise Server.execute's actual metadata -> journal seam, not a copied
    # test mapping. No daemon, outbox publisher, socket or production facts.
    server = Server.__new__(Server)
    server.store = store
    server.inflight, server.spooled_keys = {}, set()
    server.accountability = {"journal_failures": 0}
    async def journal(method, *args, _native=False, **kwargs):
        return getattr(store, method)(*args, **kwargs)
    server.journal = journal
    handler = mock.Mock(id="candystore-context", mode="sync")
    with mock.patch("hub.run_handler", new=mock.AsyncMock(return_value=result)):
        asyncio.run(server.execute(handler, {"invocation_id": iid}, "session_start", b"{}", 5))
    return settled_readback(root, store, iid)


def settled_readback(root, store, iid):
    restarted = ReceiptStore(store.path)
    detail = restarted.detail(iid)
    assert detail is not None
    execution = detail["executions"][0]
    [pending] = restarted.pending_observations()
    frozen = pending["envelope"]
    fact = json.loads(frozen)
    validate_envelope(fact)
    observed = fact["data"]["invocation"]
    assert fact["type"] == "bloodbank.agent.hook.updated"
    assert observed["invocation_id"] == detail["invocation_id"] == iid
    assert observed["session_id"] == detail["session_id"]
    assert observed["executions"][0] == execution
    assert execution["handler_id"] == "candystore-context"
    with sqlite3.connect(store.path) as db:
        [frozen_bytes] = db.execute(
            "SELECT CAST(envelope AS BLOB) FROM observation_outbox WHERE sequence=?",
            (pending["sequence"],),
        ).fetchone()
    # Reopen/failure/retry must not rewrite committed immutable event bytes.
    restarted.observation_failed(pending["sequence"], "ConnectionError")
    assert ReceiptStore(store.path).pending_observations()[0]["envelope"] == frozen
    with sqlite3.connect(store.path) as db:
        assert db.execute(
            "SELECT CAST(envelope AS BLOB) FROM observation_outbox WHERE sequence=?",
            (pending["sequence"],),
        ).fetchone()[0] == frozen_bytes
    assert all(value not in json.dumps(detail) + frozen for value in PRIVATE_VALUES)
    for path in root.glob("receipts.sqlite3*"):
        assert all(value.encode() not in path.read_bytes() for value in PRIVATE_VALUES)
    return execution


@pytest.mark.parametrize("cli,native", [("claude", "SessionStart"), ("hermes", "pre_llm_call")])
@pytest.mark.parametrize("category", ["connection", "timeout", "server", "malformed_response", "validation", "unknown"])
def test_typed_child_failure_consumer_contract_and_readback(sandbox, cli, native, category):
    binary(sandbox, "import json,sys\n"
           f"print(json.dumps({{'status':'failed','failure_category':{category!r}}}))\n"
           f"sys.stderr.write({PRIVATE!r})\nsys.exit(23)\n")
    process = adapter(sandbox, cli, native)
    assert process.returncode == 0 and process.stderr == ""
    output = json.loads(process.stdout)
    assert output["stdout"] == "" and PRIVATE not in process.stdout
    result = decode_result(process.stdout.encode(), process.stderr.encode(), process.returncode)
    execution = readback(sandbox, result, cli, native)
    assert execution["status"] == "failed"
    assert execution["failure_category"] == category
    assert execution["exit_code"] == 0
    assert execution["child_exit_code"] == 23
    assert execution["child_state"] == "exited"


@pytest.mark.parametrize("cli,native", [("claude", "SessionStart"), ("hermes", "pre_llm_call")])
@pytest.mark.parametrize("outcome", [
    {"status": "skipped", "reason": "no_project"},
    {"status": "skipped", "reason": "no_history"},
    {"status": "succeeded", "context": "disposable prior work"},
])
def test_success_and_expected_skips_keep_child_zero(sandbox, cli, native, outcome):
    binary(sandbox, f"import json\nprint(json.dumps({outcome!r}))\n")
    process = adapter(sandbox, cli, native)
    assert process.returncode == 0
    result = decode_result(process.stdout.encode(), b"", process.returncode)
    execution = readback(sandbox, result, cli, native)
    assert execution["status"] == outcome["status"]
    assert execution["child_exit_code"] == execution["exit_code"] == 0
    assert execution["failure_category"] is None
    if outcome["status"] == "succeeded":
        injected = json.loads(result.stdout)
        if cli == "claude":
            assert injected["hookSpecificOutput"] == {"hookEventName": native, "additionalContext": outcome["context"]}
        else:
            assert injected == {"context": outcome["context"]}
    else:
        assert result.stdout == ""


def test_hermes_not_first_turn_has_explicit_no_child(sandbox):
    binary(sandbox, "raise RuntimeError('must not run')\n")
    process = adapter(sandbox, "hermes", "pre_llm_call", first=False)
    result = decode_result(process.stdout.encode(), b"", process.returncode)
    execution = readback(sandbox, result, "hermes", "pre_llm_call")
    assert execution["status"] == "skipped" and execution["reason"] == "not_first_turn"
    assert execution["child_state"] == "not_started" and execution["child_exit_code"] is None


@pytest.mark.parametrize("child_code", [1, 2, 37])
@pytest.mark.parametrize("out", [PRIVATE,
    json.dumps({"status": "failed", "failure_category": PRIVATE}),
    json.dumps({"status": "failed", "failure_category": "server", "exception": PRIVATE}),
    json.dumps({"status": "skipped", "reason": "no_project"}),
    json.dumps({"status": "succeeded", "context": PRIVATE}),
    json.dumps({"_hook_hub": {"status": "succeeded", "exit_code": 2, "reason": PRIVATE}, "stdout": PRIVATE}),
])
def test_untrusted_stdout_and_stderr_never_classify_or_inject(sandbox, child_code, out):
    binary(sandbox, f"import sys\nprint({out!r})\n"
           f"sys.stderr.write({json.dumps({'status':'failed','failure_category':'connection','message':PRIVATE})!r})\n"
           f"sys.exit({child_code})\n")
    process = adapter(sandbox, "claude", "SessionStart")
    assert process.returncode == 0 and process.stderr == ""
    result = decode_result(process.stdout.encode(), b"", 0)
    assert result.stdout == "" and result.exit_code == 0
    execution = readback(sandbox, result, "claude", "SessionStart")
    assert execution["child_exit_code"] == child_code
    assert execution["failure_category"] == "unknown" and execution["status"] == "failed"


@pytest.mark.parametrize("cli,native", [("claude", "SessionStart"), ("hermes", "pre_llm_call")])
def test_private_diagnostic_sources_never_escape(sandbox, cli, native):
    binary(sandbox, "import json,sys\n"
           f"print(json.dumps({{'status':'failed','failure_category':'validation','context':{PRIVATE_VALUES!r}}}))\n"
           f"sys.stderr.write({str(PRIVATE_VALUES)!r})\nsys.exit(1)\n")
    process = adapter(sandbox, cli, native)
    assert process.returncode == 0
    assert all(value not in process.stdout + process.stderr for value in PRIVATE_VALUES)
    result = decode_result(process.stdout.encode(), b"", 0)
    assert result.stdout == ""
    execution = readback(sandbox, result, cli, native)
    assert execution["failure_category"] == "unknown"


def test_malformed_success_is_failure_not_partial_context(sandbox):
    binary(sandbox, f"print({PRIVATE!r})\n")
    process = adapter(sandbox, "claude", "SessionStart")
    result = decode_result(process.stdout.encode(), b"", 0)
    assert result.stdout == ""
    execution = readback(sandbox, result, "claude", "SessionStart")
    assert execution["failure_category"] == "malformed_response"
    assert execution["child_exit_code"] == execution["exit_code"] == 0
    assert execution["status"] == "failed"


@pytest.mark.parametrize("cli,native", [("claude", "SessionStart"), ("hermes", "pre_llm_call")])
@pytest.mark.parametrize("mode", ["deadline", "spawn", "signal", "missing"])
def test_process_boundary_distinctions(sandbox, cli, native, mode):
    path = binary(sandbox, "import time\ntime.sleep(8)\n" if mode == "deadline" else
                  "import os,signal\nos.kill(os.getpid(),signal.SIGTERM)\n")
    if mode == "spawn":
        path.write_text("#!/nonexistent-bb64-interpreter\n")
    if mode == "missing":
        path.unlink()
    process = adapter(sandbox, cli, native)
    assert process.returncode == 0 and process.stderr == ""
    result = decode_result(process.stdout.encode(), b"", process.returncode)
    execution = readback(sandbox, result, cli, native)
    assert execution["exit_code"] == 0 and result.stdout == ""
    assert execution["child_state"] == {"deadline":"wrapper_deadline", "spawn":"spawn_failed",
                                        "signal":"terminated", "missing":"not_started"}[mode]
    assert execution["child_exit_code"] == (-signal.SIGTERM if mode == "signal" else None)
    assert execution["failure_category"] == (None if mode == "missing" else "unknown")


def test_arbitrary_exception_text_is_not_returned(sandbox):
    with mock.patch.object(sys, "argv", ["concerns.py", "candystore-context"]), \
         mock.patch.object(sys, "stdin", mock.Mock(read=lambda: "{}")), \
         mock.patch.object(concerns, "dispatch", side_effect=RuntimeError(PRIVATE)), \
         mock.patch("builtins.print") as printed:
        assert concerns.main() == 0
    wire = printed.call_args.args[0]
    assert PRIVATE not in wire
    result = decode_result(wire.encode(), b"", 0)
    execution = readback(sandbox, result, "claude", "SessionStart")
    assert execution["child_state"] == "unknown" and execution["child_exit_code"] is None
    assert execution["failure_category"] == "unknown"


@pytest.mark.parametrize("cli,native", [("claude", "SessionStart"), ("hermes", "pre_llm_call")])
def test_actual_hub_runner_preserves_fail_open_child_failure(sandbox, cli, native):
    binary(sandbox, "import json,sys\nprint(json.dumps({'status':'failed','failure_category':'server'}))\nsys.exit(2)\n")
    handler = Handler({"id":"candystore-context", "mode":"sync", "on_native":[native],
                       "command":[sys.executable,str(HUB / "concerns.py"),"candystore-context"],
                       "timeout_ms":6000})
    req = {"cli":cli,"native":native,"cwd":str(sandbox),"env":{},"invocation_id":"fixture-runner"}
    payload = json.dumps({"cwd":str(sandbox),"extra":{"is_first_turn":True},"prompt":PRIVATE}).encode()
    with mock.patch.dict(os.environ, environment(sandbox, cli, native), clear=True):
        result = asyncio.run(run_handler(handler, req, "session_start", payload, 6))
    assert result.stdout == "" and result.exit_code == 0
    execution = readback(sandbox, result, cli, native)
    assert execution["status"] == "failed" and execution["child_exit_code"] == 2
    assert execution["failure_category"] == "server"


@pytest.mark.parametrize("bad", [PRIVATE, {}, [], True, 3.0, 10000])
def test_new_diagnostic_fields_are_allowlisted_at_intake_and_persistence(sandbox, bad):
    fields = {"child_state": bad, "child_exit_code": bad, "failure_category": bad}
    result = decode_result(json.dumps({"_hook_hub": {"status":"failed", **fields}}).encode(), b"", 0)
    assert child_evidence(fields) == {"child_state": None, "child_exit_code": None, "failure_category": None}
    execution = readback(sandbox, result, "claude", "SessionStart")
    assert all(execution[key] is None for key in fields)


@pytest.mark.parametrize("body", [b"\xff\xfe", json.dumps({"status":"skipped","reason":[]}).encode(),
                                  json.dumps({"status":"failed","failure_category":"server"}).encode()])
def test_malformed_zero_exit_protocol_preserves_measured_zero(sandbox, body):
    binary(sandbox, f"import sys\nsys.stdout.buffer.write({body!r})\n")
    process = adapter(sandbox, "claude", "SessionStart")
    result = decode_result(process.stdout.encode(), b"", 0)
    execution = readback(sandbox, result, "claude", "SessionStart")
    assert execution["status"] == "failed" and result.stdout == ""
    assert execution["child_exit_code"] == 0 and execution["failure_category"] == "malformed_response"


@pytest.mark.parametrize("cli,native", [("claude", "SessionStart"), ("hermes", "pre_llm_call")])
@pytest.mark.parametrize("child_code", [0, 23])
@pytest.mark.parametrize("body", [
    b'{"status":"succeeded","context":"' + PRIVATE.encode() + b'-\xff"}',
    b'{"status":"failed","failure_category":"validation","failure_category":"connection"}',
    b'{"status":"failed","failure_category":"connection","failure_category":"validation"}',
    b'{"status":"failed","context":"' + PRIVATE.encode() + b'","status":"succeeded"}',
    b'{"status":"skipped","reason":"no_project","reason":"no_history"}',
    b"[" * 20000 + b"]" * 20000,
    b'{"status":"succeeded","context":"' + PRIVATE.encode() + b'-\\ud800"}',
    b'{"status":"succeeded","context":"' + PRIVATE.encode() + b'-\\udfff"}',
    b" " * (1 << 20) + b'{"status":"failed","failure_category":"server"}',
], ids=["embedded-invalid-utf8", "duplicate-category-forward", "duplicate-category-reverse",
        "duplicate-status", "duplicate-skip", "deep-20000", "high-surrogate", "low-surrogate",
        "oversize-protocol"])
def test_strict_protocol_actual_adapters_and_exact_readback(sandbox, cli, native, child_code, body):
    binary(sandbox, f"import sys\nsys.stdout.buffer.write({body!r})\n"
           f"sys.stderr.buffer.write({str(PRIVATE_VALUES).encode()!r})\nsys.exit({child_code})\n")
    # Check the process boundary itself, including serialization, then execute
    # the real hub runner/journal path (no mocked child or result mapping).
    process = adapter(sandbox, cli, native)
    assert process.returncode == 0 and process.stderr == ""
    direct = json.loads(process.stdout)
    category = "unknown" if child_code else "malformed_response"
    assert direct["stdout"] == ""
    assert direct["_hook_hub"]["child_exit_code"] == child_code
    assert direct["_hook_hub"]["child_state"] == "exited"
    assert direct["_hook_hub"]["status"] == "failed"
    assert direct["_hook_hub"]["failure_category"] == category
    assert all(value not in process.stdout for value in PRIVATE_VALUES)
    store = ReceiptStore(sandbox / "receipts.sqlite3")
    iid = f"fixture-strict-{cli}"
    store.claim({"invocation_id": iid, "cli": cli, "native": native, "role": "session_start",
                 "event_type": None, "session_id": "fixture-native-session",
                 "identity_kind": "provided", "received_at": now_iso()})
    store.select(iid, "candystore-context", "sync")
    server = Server.__new__(Server)
    server.store = store
    server.inflight, server.spooled_keys = {}, set()
    server.accountability = {"journal_failures": 0}
    async def journal(method, *args, _native=False, **kwargs):
        return getattr(store, method)(*args, **kwargs)
    server.journal = journal
    handler = Handler({"id": "candystore-context", "mode": "sync", "on_native": [native],
                       "command": [sys.executable, str(HUB / "concerns.py"), "candystore-context"],
                       "timeout_ms": 6000})
    req = {"cli": cli, "native": native, "cwd": str(sandbox), "env": {}, "invocation_id": iid}
    payload = json.dumps({"cwd": str(sandbox), "session_id": "fixture-native-session",
                          "extra": {"is_first_turn": True}, "prompt": PRIVATE,
                          "tool_input": {"command": PRIVATE}}).encode()
    with mock.patch.dict(os.environ, environment(sandbox, cli, native), clear=True):
        result = asyncio.run(server.execute(handler, req, "session_start", payload, 6))
    assert result.stdout == result.stderr == "" and result.exit_code == 0
    execution = settled_readback(sandbox, store, iid)
    assert execution["status"] == "failed" and execution["exit_code"] == 0
    assert execution["child_state"] == "exited" and execution["child_exit_code"] == child_code
    assert execution["failure_category"] == category
    assert execution["reason"] == ("handler_exit_nonzero" if child_code else "handler_invalid_outcome")


@pytest.mark.parametrize("cli,native", [("claude", "SessionStart"), ("hermes", "pre_llm_call")])
@pytest.mark.parametrize("context", [
    "valid U+FFFD \ufffd",
    'brackets [] {} and escaped quotes " \\ stay within context',
    "valid astral scalar \U0001f600",
])
def test_strict_protocol_accepts_valid_unicode_and_quoted_brackets(sandbox, cli, native, context):
    body = json.dumps({"status": "succeeded", "context": context},
                      ensure_ascii=context.startswith("valid astral")).encode()
    binary(sandbox, f"import sys\nsys.stdout.buffer.write({body!r})\n")
    process = adapter(sandbox, cli, native)
    assert process.returncode == 0 and process.stderr == ""
    result = decode_result(process.stdout.encode(), b"", 0)
    execution = readback(sandbox, result, cli, native)
    assert execution["status"] == "succeeded" and execution["child_exit_code"] == 0
    assert execution["failure_category"] is None
    injected = json.loads(result.stdout)
    assert (injected["hookSpecificOutput"]["additionalContext"] if cli == "claude" else injected["context"]) == context


@pytest.mark.parametrize("child_code", [0, 23])
def test_parser_recursion_failure_is_local_and_retains_measured_exit(sandbox, child_code):
    output = concerns.result("failed" if child_code else "succeeded", "handler_exit_nonzero" if child_code else "handler_completed", "{}")
    output["_hook_hub"].update(child_exit_code=child_code, child_state="exited", failure_category=None)
    with mock.patch.object(concerns.json, "loads", side_effect=RecursionError(PRIVATE)):
        response = concerns.candystore_outcome(output, "claude", "SessionStart")
    assert response["stdout"] == "" and PRIVATE not in json.dumps(response)
    execution = readback(sandbox, decode_result(json.dumps(response).encode(), b"", 0), "claude", "SessionStart")
    assert execution["child_exit_code"] == child_code and execution["child_state"] == "exited"
    assert execution["status"] == "failed" and execution["exit_code"] == 0
    assert execution["failure_category"] == ("unknown" if child_code else "malformed_response")


def test_strict_protocol_parse_limit_is_inclusive():
    body = b'{"status":"failed","failure_category":"server"}'
    limit = concerns.CANDYSTORE_OUTCOME_MAX_BYTES
    exact = b" " * (limit - len(body)) + body
    assert concerns.decode_candystore_outcome(exact) == {"status": "failed", "failure_category": "server"}
    with pytest.raises(ValueError):
        concerns.decode_candystore_outcome(b" " + exact)


def test_unrelated_invoke_keeps_legacy_text_decoding(sandbox):
    path = binary(sandbox, "import sys\nsys.stdout.buffer.write(b'legacy-\\xff')\n")
    response = concerns.invoke([str(path)], {}, context=True, environment=environment(sandbox))
    assert response["stdout"] == "legacy-\ufffd" and response["_hook_hub"]["status"] == "succeeded"
    assert "child_exit_code" not in response["_hook_hub"]


def test_journal_and_fact_boundaries_independently_filter_values(sandbox):
    from facts import envelope
    store = ReceiptStore(sandbox / "receipts.sqlite3")
    iid = "fixture-direct-write"
    store.claim({"invocation_id":iid,"cli":"claude","native":"SessionStart","role":None,
                 "event_type":None,"session_id":"fixture-session","identity_kind":"provided","received_at":now_iso()})
    store.select(iid, "candystore-context", "sync")
    store.update(iid, "candystore-context", "failed", reason="handler_exit_nonzero", exit_code=0,
                 child_state=PRIVATE, child_exit_code=True, failure_category=PRIVATE)
    detail = store.detail(iid)
    assert detail is not None
    assert PRIVATE not in json.dumps(detail)
    assert all(detail["executions"][0][key] is None for key in ("child_state","child_exit_code","failure_category"))
    # A direct fact call also cannot bypass the diagnostic value allowlist.
    [pending] = store.pending_observations()
    invocation = json.loads(pending["envelope"])["data"]["invocation"]
    invocation["executions"][0].update(child_state=PRIVATE, child_exit_code=10000, failure_category=PRIVATE)
    fact = envelope(store.hub_id, 50, "bloodbank.agent.hook.updated", {"invocation": invocation}, now_iso())
    validate_envelope(fact)
    assert PRIVATE not in json.dumps(fact)
    bad = json.loads(json.dumps(fact))
    bad["data"]["invocation"]["executions"][0]["failure_category"] = PRIVATE
    with pytest.raises(Exception):
        validate_envelope(bad)


def test_legacy_migration_preserves_historical_outbox_bytes(sandbox):
    path = sandbox / "receipts.sqlite3"
    store = ReceiptStore(path)
    iid = "historical-unknown"
    store.claim({"invocation_id":iid,"cli":"hermes","native":"pre_llm_call","role":None,
                 "event_type":None,"session_id":"old-session","identity_kind":"provided","received_at":now_iso()})
    store.select(iid, "candystore-context", "sync")
    store.update(iid, "candystore-context", "failed", reason="handler_exit_nonzero", exit_code=0)
    with sqlite3.connect(path) as db:
        for key in ("child_exit_code", "child_state", "failure_category"):
            db.execute(f"ALTER TABLE executions DROP COLUMN {key}")
        row = db.execute("SELECT sequence,envelope FROM observation_outbox").fetchone()
        old = json.loads(row[1])
        for execution in old["data"]["invocation"]["executions"]:
            for key in ("child_exit_code", "child_state", "failure_category"):
                execution.pop(key)
        historical = json.dumps(old)
        db.execute("UPDATE observation_outbox SET envelope=? WHERE sequence=?", (historical,row[0]))
        db.execute("PRAGMA user_version=3")
    upgraded = ReceiptStore(path)
    execution = upgraded.detail(iid)["executions"][0]
    assert execution["status"] == "failed" and execution["exit_code"] == 0
    assert execution["child_exit_code"] is None and execution["failure_category"] is None
    assert upgraded.pending_observations()[0]["envelope"] == historical
    validate_envelope(json.loads(historical))


@contextlib.contextmanager
def api(body, status=200, delay=0):
    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/events/"):
                self.send_response(404)
                self.end_headers()
                return
            time.sleep(delay)
            try:
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())
            except (BrokenPipeError, ConnectionResetError):
                pass
        def log_message(self, format, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@pytest.mark.skipif(not os.environ.get("CANDYSTORE_CLI_SOURCE"), reason="external CLI boundary source must be explicitly supplied read-only")
@pytest.mark.parametrize("cli,native", [("claude", "SessionStart"), ("hermes", "pre_llm_call")])
@pytest.mark.parametrize("body,status,delay", [(b"broken-json", 200,0), ({"error": PRIVATE},503,0),
                                        ({"error": PRIVATE},400,0), ({},200,4.2), (None,0,0),
                                        ({"error":"working directory is not a registered project; specify --project"},400,0),
                                        ({"schema_version":1,"project":"fixture","since":"2026-11-01",
                                          "as_of":"2026-11-02","sessions":[],"decisions":[]},200,0),
                                        ({"schema_version":1,"project":"fixture","since":"2026-11-01",
                                          "as_of":"2026-11-02","sessions":[],
                                          "decisions":[{"text":"disposable decision","event_id":"fixture-decision"}]},200,0)])
def test_real_cli_failures_carry_their_typed_cause(sandbox, cli, native, body, status, delay):
    source = Path(os.environ["CANDYSTORE_CLI_SOURCE"]).resolve()
    binary(sandbox, f"import sys\nsys.path.insert(0,{str(source)!r})\nfrom candystore.cli import main\nraise SystemExit(main())\n")
    # Bind without listening to prove connection refusal against an owned port.
    with socket.socket() as closed, (api(body, status, delay) if status else contextlib.nullcontext(None)) as endpoint:
        closed.bind(("127.0.0.1",0))
        url = endpoint or f"http://127.0.0.1:{closed.getsockname()[1]}"
        env = environment(sandbox, cli, native)
        env["CANDYSTORE_URL"] = url
        process = subprocess.run([sys.executable, str(HUB / "concerns.py"), "candystore-context"],
                                 input=json.dumps({"cwd":str(sandbox),"extra":{"is_first_turn":True}}),
                                 cwd=sandbox, env=env, capture_output=True, text=True, timeout=7)
    assert process.returncode == 0 and process.stderr == ""
    result = decode_result(process.stdout.encode(), b"", 0)
    execution = readback(sandbox, result, cli, native)
    if status == 400 and isinstance(body,dict) and "not a registered project" in body.get("error", ""):
        assert execution["status"] == "skipped" and execution["reason"] == "no_project"
    elif status == 200 and isinstance(body,dict) and body.get("schema_version") == 1:
        assert execution["status"] == ("succeeded" if body["decisions"] else "skipped")
        assert execution["child_exit_code"] == 0
        assert execution["failure_category"] is None
    else:
        category = {503: "server", 400: "validation", 0: "connection"}.get(
            status, "timeout" if delay else "malformed_response")
        assert execution["status"] == "failed" and execution["child_exit_code"] == 1
        assert execution["failure_category"] == category and result.stdout == ""
