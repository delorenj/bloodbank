#!/usr/bin/env python3
"""Offline BB-53 contracts, generated bindings, and durable replay fixtures."""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services/agent-hooks"))
from core.validate import ContractViolation, EnvelopeInvalid, assert_contract, validate_envelope, _build_registry
from jsonschema import Draft202012Validator
from core.service_observation import assert_safe_token, batch_id, observation_id, source_partition
from sdk.bb53.examples.audit_consumer import AuditFixture

FIXTURES = json.loads((ROOT / "ops/fixtures/bb53-envelopes.json").read_text())
INVALID = json.loads((ROOT / "ops/fixtures/bb53-invalid.json").read_text())
MONITORING = json.loads((ROOT / "ops/fixtures/bb53-monitoring.json").read_text())
INVENTORY = json.loads((ROOT / "sdk/bb53/inventory.json").read_text())
MODELS = importlib.import_module("sdk.bb53.models")
FAILED = "bloodbank.system.service.failed"
OOM = "bloodbank.system.service.oom_killed"


def credential_markers():
    # Synthetic component/position matrix, not a list of known provider keys.
    keys = {"access_token", "refresh_token", "client_secret", "AWS_SECRET_ACCESS_KEY"}
    for component in ("token", "secret", "password", "passwd", "apikey", "api_key", "api-key"):
        for separator in ("_", "-"):
            for parts in ((component,), ("client", component), (component, "value"),
                          ("env", component, "value")):
                keys.add(separator.join(parts).swapcase())
    return sorted(f"{key}{assignment}synthetic-review-value" for key in keys for assignment in ("=", ":"))


class ContractTests(unittest.TestCase):
    def test_one_to_one_schema_inventory_sdk_exports(self):
        selected = {}
        for path in (ROOT / "schemas/bloodbank").rglob("*.json"):
            schema = json.loads(path.read_text())
            if "x-bb53-requested" in schema:
                ce = schema["properties"]["type"]["const"]
                self.assertNotIn(ce, selected)
                selected[ce] = (path, schema)
        constants = json.loads((ROOT / "sdk/bb53/type-constants.json").read_text())
        self.assertEqual(len(constants), len(set(constants)))
        self.assertEqual(len(constants), 29)
        self.assertEqual(set(constants), set(selected))
        self.assertEqual(set(FIXTURES), set(selected))
        self.assertEqual(set(INVALID), set(selected))
        self.assertEqual([r["type"] for r in INVENTORY], constants)
        ts = (ROOT / "sdk/bb53/types.ts").read_text()
        py_exports = importlib.import_module("sdk.bb53")
        for row in INVENTORY:
            with self.subTest(ce=row["type"]):
                path, schema = selected[row["type"]]
                self.assertEqual(row["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
                self.assertEqual(row["schema"], str(path.relative_to(ROOT)))
                self.assertEqual(row["requested"], schema["x-bb53-requested"])
                self.assertNotIn("*", row["requested"])
                self.assertEqual(row["schema_revision"], 1)
                for field in ("type", "kind", "subject"):
                    self.assertEqual(row[field], schema["properties"][field]["const"])
                model = getattr(MODELS, row["python_export"])
                self.assertIs(getattr(py_exports, row["python_export"]), model)
                self.assertEqual(model.model_fields["type"].annotation.__args__, (row["type"],))
                self.assertRegex(ts, rf"export (?:type|interface) {row['typescript_export']}\b")
                self.assertIn(f'type: "{row["type"]}"', ts)
                model.model_validate(FIXTURES[row["type"]])
                validate_envelope(FIXTURES[row["type"]])
                bad = copy.deepcopy(FIXTURES[row["type"]]); bad["data"] = {}
                with self.assertRaises(ValueError):
                    model.model_validate(bad)

    def test_schema_independently_rejects_address_and_payload_mismatches(self):
        registry = _build_registry()
        for row in INVENTORY:
            schema = json.loads((ROOT / row["schema"]).read_text())
            validator = Draft202012Validator(schema, registry=registry, format_checker=Draft202012Validator.FORMAT_CHECKER)
            self.assertTrue(validator.is_valid(FIXTURES[row["type"]]))
            for label, env in INVALID[row["type"]].items():
                with self.subTest(ce=row["type"], label=label):
                    self.assertFalse(validator.is_valid(env))
            bad = copy.deepcopy(FIXTURES[row["type"]])
            bad["type"] = "bloodbank.audio.task.started" if row["type"] != "bloodbank.audio.task.started" else "bloodbank.audio.task.completed"
            with self.assertRaises(ContractViolation):
                assert_contract(bad)
            self.assertFalse(validator.is_valid(bad))

    def test_all_explicit_invalid_examples(self):
        for ce, cases in INVALID.items():
            for name, env in cases.items():
                with self.subTest(ce=ce, example=name):
                    with self.assertRaises((ContractViolation, EnvelopeInvalid)):
                        validate_envelope(env)
                    if name in {"wrong_kind", "wrong_type", "wrong_subject"}:
                        with self.assertRaises(ContractViolation):
                            assert_contract(env)

    def test_discoverability_cli_prints_every_canonical_binding_without_publication(self):
        proc = subprocess.run([sys.executable, str(ROOT / "cli/bb.py"), "contract", "--json"],
                              capture_output=True, text=True, check=True, timeout=20)
        vocabulary = json.loads(proc.stdout)
        for row in INVENTORY:
            ce = row["type"]
            _, domain, entity, action = ce.split(".")
            self.assertIn(domain, vocabulary["domains"])
            self.assertIn(entity, vocabulary["entities"])
            self.assertIn(action, vocabulary["command_actions" if row["kind"] == "command" else "event_actions"])
            # bb emit generates a fresh ID; service batches require ID bound to membership.
            # Their full envelopes are checked above, not through the name-only CLI.
            if ce.startswith("bloodbank.system.service."):
                continue
            proc = subprocess.run([sys.executable, str(ROOT / "cli/bb.py"), "emit", "--check",
                                   "--type", row["subject"], "--data", json.dumps(FIXTURES[ce]["data"])],
                                  capture_output=True, text=True, timeout=20)
            with self.subTest(ce=ce):
                self.assertEqual(proc.returncode, 0, proc.stderr)
                for expected in (ce, row["subject"], ce + ".v1"):
                    self.assertIn(expected, proc.stdout)

    def test_legacy_names_and_unregistered_memory_pairs_are_not_aliases(self):
        for ce in ("audio.task.started", "bloodbank.memory.record.completed", "bloodbank.memory.task.started",
                   "bloodbank.repo.service.failed", "bloodbank.agent.state.updated",
                   "bloodbank.memory.hindsight.retained", "bloodbank.system.service.failed.v1"):
            env = copy.deepcopy(FIXTURES[FAILED]); env["type"] = ce
            with self.subTest(ce=ce), self.assertRaises(ContractViolation):
                assert_contract(env)

    def test_required_payload_and_envelope_fields(self):
        for ce, env in FIXTURES.items():
            row = next(r for r in INVENTORY if r["type"] == ce)
            schema = json.loads((ROOT / row["schema"]).read_text())
            for field in schema["properties"]["data"]["required"]:
                bad = copy.deepcopy(env); del bad["data"][field]
                with self.subTest(ce=ce, missing=field), self.assertRaises((ContractViolation, EnvelopeInvalid)):
                    validate_envelope(bad)
            for field in ("causationid", "subject", "dataschema", "schemaref"):
                bad = copy.deepcopy(env); del bad[field]
                with self.subTest(ce=ce, missing=field), self.assertRaises((ContractViolation, EnvelopeInvalid)):
                    validate_envelope(bad)

    def test_asm_rejects_self_edge(self):
        env = copy.deepcopy(FIXTURES["bloodbank.agent.state.transitioned"])
        env["data"]["to_state"] = env["data"]["from_state"]
        with self.assertRaises(EnvelopeInvalid):
            validate_envelope(env)


    def test_preexisting_audio_file_received_keeps_its_raw_path_contract(self):
        env = copy.deepcopy(FIXTURES["bloodbank.audio.file.recorded"])
        ce = "bloodbank.audio.file.received"
        env.update(type=ce, subject="bloodbank.evt.audio.file.received", schemaref=ce + ".v1",
                   dataschema=f"apicurio://holyfields/{ce}/versions/1",
                   data={"file_path": "/synthetic/inbox/example.opus"})
        validate_envelope(env)  # The new sanitized projection must not touch legacy schemas.

    def test_wax_source_shapes_require_only_documented_sanitization(self):
        captured = json.loads((ROOT / "ops/fixtures/bb53-wax-source.json").read_text())
        expected = {row["type"] for row in INVENTORY if row["type"].startswith("bloodbank.audio.")}
        self.assertEqual({r["canonical_type"] for r in captured.values()}, expected)
        for label, row in captured.items():
            with self.subTest(label=label):
                ce = row["canonical_type"]
                inventory = next(r for r in INVENTORY if r["type"] == ce)
                self.assertEqual(inventory["adoption"]["compatibility"], "requires_sanitized_producer_transformation")
                env = copy.deepcopy(FIXTURES[ce]); env["data"] = row["transformed"]
                validate_envelope(env)
                getattr(MODELS, inventory["python_export"]).model_validate(env)
                # Every retained fact existed at the real call site. Only version is added.
                for key, value in row["transformed"].items():
                    if key != "schema_version":
                        self.assertEqual(row["input"][key], value)
                raw = copy.deepcopy(env); raw["data"] = {"schema_version": 1, **row["input"]}
                if row["removed_fields"]:
                    with self.assertRaises(EnvelopeInvalid):
                        validate_envelope(raw)
        self.assertEqual(set(captured["task.start"]["transformed"]),
                         {"schema_version", "project", "item_id", "ep_slug", "attempt"})
        self.assertNotIn("sha256", captured["file.closed"]["transformed"])
        self.assertEqual(captured["file.closed"]["transformed"]["to_state"], "complete")
        self.assertEqual(captured["file.sent"]["transformed"]["to_state"], "archived")

    def test_compound_credential_components_and_nonsensitive_tokens(self):
        for marker in credential_markers():
            with self.subTest(marker=marker), self.assertRaises(ValueError):
                assert_safe_token(marker)
        for token in ("access_token", "client_secret", "AWS_SECRET_ACCESS_KEY", "refresh-token",
                      "tokenizer=done", "secretary=ready", "passwordless=enabled", "api_keyboard=ready",
                      "client_tokenized=ok", "s=synthetic;i=1;b=synthetic;m=2;t=3;x=4"):
            with self.subTest(token=token):
                assert_safe_token(token)

    def test_wax_rejects_compound_credential_assignments_via_shared_helper(self):
        registry = _build_registry()
        for ce, field in (("bloodbank.audio.task.failed", "reason_code"),
                          ("bloodbank.audio.file.closed", "cause_code")):
            inventory = next(row for row in INVENTORY if row["type"] == ce)
            schema = json.loads((ROOT / inventory["schema"]).read_text())
            validator = Draft202012Validator(schema, registry=registry,
                                            format_checker=Draft202012Validator.FORMAT_CHECKER)
            model = getattr(MODELS, inventory["python_export"])
            for marker in credential_markers():
                env = copy.deepcopy(FIXTURES[ce]); env["data"][field] = marker
                with self.subTest(ce=ce, marker=marker):
                    self.assertTrue(validator.is_valid(env))
                    model.model_validate(env)
                    with self.assertRaisesRegex(EnvelopeInvalid, "Wax sanitized payload invariant"):
                        validate_envelope(env)
            for value in ("client_secret", "tokenizer=done", "api_keyboard=ready"):
                env = copy.deepcopy(FIXTURES[ce]); env["data"][field] = value
                validate_envelope(env)
                model.model_validate(env)

    def test_asm_real_cold_start_and_normal_edges_on_private_unix_redis(self):
        from core import asm
        from core.resp import Connection

        class UnixConnection(Connection):
            def __init__(self, path):
                self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self._sock.settimeout(2)
                self._sock.connect(str(path))
                self._buf = b""

        # Linux UNIX paths have a short limit: put the random socket directly in
        # the private TMPDIR, not under a long test subdirectory. No TCP listener.
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="bb53-r-") as tmp:
            directory = Path(tmp)
            sock = directory / "s"
            self.assertLess(len(str(sock).encode()), 108)
            with (directory / "redis.log").open("w+") as log:
                process = subprocess.Popen(["redis-server", "--port", "0", "--unixsocket", str(sock),
                    "--unixsocketperm", "700", "--save", "", "--appendonly", "no", "--daemonize", "no",
                    "--dir", str(directory)], stdout=log, stderr=subprocess.STDOUT)
                try:
                    deadline = time.monotonic() + 5
                    while not sock.exists() and process.poll() is None and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue(sock.exists(), "private disposable Redis failed to start")
                    # Any attempt at default TCP Redis fails the test immediately.
                    with mock.patch("socket.create_connection", side_effect=AssertionError("TCP Redis forbidden")):
                        with UnixConnection(sock) as conn, mock.patch.object(asm, "_SCRIPT", wraps=asm._SCRIPT) as script:
                            self.assertEqual(conn.command("PING"), "PONG")
                            edges = []
                            for signal in ("start", "prompt", "stale", "gone"):
                                edge = asm.fire(conn, "synthetic:p:1.1", signal, {"cli": "synthetic"}, prefix="bb53-test:")
                                self.assertIsNotNone(edge)
                                edges.append((edge["from"], edge["to"]))
                                env = copy.deepcopy(FIXTURES["bloodbank.agent.state.transitioned"])
                                env["data"].update(from_state=edge["from"], to_state=edge["to"], signal=edge["reason"],
                                    scope=edge["scope"], transition_id=f"arbiter:{edge['seq']}:{edge['at_ms']}",
                                    observed_at=datetime.fromtimestamp(edge["at_ms"] / 1000, timezone.utc).isoformat())
                                validate_envelope(env)
                                MODELS.AgentStateTransitioned.model_validate(env)
                                bad = copy.deepcopy(env); bad["data"]["from_state"] = bad["data"]["to_state"]
                                with self.assertRaises(EnvelopeInvalid):
                                    validate_envelope(bad)
                                if signal == "prompt":
                                    self.assertIsNone(asm.fire(conn, "synthetic:p:1.1", "prompt", {"cli": "synthetic"}, prefix="bb53-test:"))
                            self.assertEqual(edges, [("none", "starting"), ("starting", "working"),
                                                     ("working", "stale"), ("stale", "gone")])
                            self.assertGreaterEqual(script.call_count, 5)
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill(); process.wait(timeout=5)
            self.assertIsNotNone(process.returncode)


class MonitoringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="bb53-audit-")
        self.path = Path(self.tmp.name) / "audit.sqlite"
        self.audit = AuditFixture(self.path)

    def tearDown(self):
        self.audit.close()
        self.tmp.cleanup()

    def reject(self, env):
        with self.assertRaises((ContractViolation, EnvelopeInvalid, ValueError)):
            self.audit.accept(env)

    def test_failure_ABC_duplicateA_totals_three_across_restart(self):
        self.assertTrue(self.audit.accept(MONITORING["failure_A"]))
        self.audit.close(); self.audit = AuditFixture(self.path)
        self.assertFalse(self.audit.accept(MONITORING["duplicate_A"]))
        self.assertTrue(self.audit.accept(MONITORING["failure_BC"]))
        self.assertFalse(self.audit.accept(MONITORING["failure_BC"]))
        self.assertEqual(self.audit.totals(), {FAILED: 3})
        self.reject(MONITORING["overlapping_AB"])
        self.assertEqual(self.audit.totals(), {FAILED: 3})

    def test_oom_onfailure_separate_rows_one_evidenced_incident_after_replay(self):
        for key in ("oom", "onfailure", "oom", "onfailure"):
            self.audit.accept(MONITORING[key])
        self.audit.close(); self.audit = AuditFixture(self.path)
        for key in ("onfailure", "oom"):
            self.assertFalse(self.audit.accept(MONITORING[key]))
        self.assertEqual(self.audit.totals(), {FAILED: 1, OOM: 1})
        self.assertEqual([r["incident_id"] for r in self.audit.evidenced_incidents()], ["incident-1"])
        self.assertEqual(self.audit.evidenced_incidents()[0]["source_partition"],
                         list(source_partition(MONITORING["oom"]["data"]["source"])))

    def test_timing_cannot_infer_incident(self):
        for key in ("oom", "onfailure"):
            env = copy.deepcopy(MONITORING[key])
            env["data"]["observations"][0].update(incident_id=None, incident_evidence=None)
            self.audit.accept(env)
        self.assertEqual(self.audit.evidenced_incidents(), [])
        self.assertEqual(self.audit.totals(), {FAILED: 1, OOM: 1})

    def test_boot_identity_late_records_and_gaps_are_explicit(self):
        self.audit.accept(MONITORING["failure_A"])
        self.audit.accept(MONITORING["new_boot_A"])
        self.audit.accept(MONITORING["late_gap"])
        self.assertEqual(self.audit.totals(), {FAILED: 3})
        stored = self.audit.db.execute("SELECT body FROM batches WHERE id=?", (MONITORING["late_gap"]["id"],)).fetchone()[0]
        self.assertTrue(json.loads(stored)["data"]["coverage"]["journal_gap"])
        bad = copy.deepcopy(MONITORING["late_gap"]); bad["data"]["coverage"]["gap_reason"] = None
        self.reject(bad)

    def test_cursor_and_disjoint_windows_survive_restart(self):
        self.audit.accept(MONITORING["failure_A"])
        after = copy.deepcopy(MONITORING["failure_A"])
        data = after["data"]
        data["window"] = {"start": "2026-11-28T12:05:00Z", "end": "2026-11-28T12:10:00Z"}
        row = data["observations"][0]
        row.update(source_record_id="journal:NEXT", cursor="cursor:NEXT", occurred_at="2026-11-28T12:05:00Z")
        row["observation_id"] = observation_id(FAILED, data["source"], row["source_record_id"])
        after["id"] = data["batch_id"] = batch_id(FAILED, [row["observation_id"]])
        data["coverage"].update(cursor_before="cursor:A", cursor_after="cursor:NEXT")
        self.audit.accept(after)
        self.audit.close(); self.audit = AuditFixture(self.path)
        self.assertFalse(self.audit.accept(after))
        persisted = json.loads(self.audit.db.execute("SELECT body FROM batches WHERE id=?", (after["id"],)).fetchone()[0])
        self.assertEqual(persisted["data"]["coverage"]["cursor_before"], "cursor:A")
        self.assertEqual(persisted["data"]["coverage"]["cursor_after"], "cursor:NEXT")
        self.assertEqual(self.audit.totals(), {FAILED: 2})
        for field, value in (("replay_horizon_seconds", 604801), ("dedup_retention_seconds", 1)):
            bad = copy.deepcopy(after); bad["data"]["coverage"][field] = value
            self.reject(bad)

    def test_exact_retry_rejects_mutation_even_with_same_membership(self):
        self.audit.accept(MONITORING["failure_A"])
        for field, value in (("time", "2026-11-28T12:10:00Z"), ("ordering_key", "service:other")):
            bad = copy.deepcopy(MONITORING["failure_A"]); bad[field] = value
            self.reject(bad)
        self.assertEqual(self.audit.totals(), {FAILED: 1})

    def test_numeric_context_batch_and_window_bounds(self):
        env = copy.deepcopy(MONITORING["failure_A"])
        for value in (0, -1, 2, 101, True):
            bad = copy.deepcopy(env); bad["data"]["count"] = value
            self.reject(bad)
        for start, end in (("2026-11-28T12:00:00Z", "2026-11-28T12:00:00Z"),
                           ("2026-11-28T12:05:00Z", "2026-11-28T12:00:00Z"),
                           ("2026-11-28T12:00:00Z", "2026-11-28T12:05:01Z")):
            bad = copy.deepcopy(env); bad["data"]["window"] = {"start": start, "end": end}
            self.reject(bad)
        # End is excluded, start is included; publication time is not source time.
        bad = copy.deepcopy(env); bad["data"]["observations"][0]["occurred_at"] = bad["data"]["window"]["end"]
        self.reject(bad)
        good = copy.deepcopy(env); good["data"]["observations"][0]["occurred_at"] = good["data"]["window"]["start"]
        validate_envelope(good)
        for size, length in ((6, 20), (1, 201)):
            bad = copy.deepcopy(env)
            bad["data"]["context"] = [{"code": "unit_failed", "summary": "x" * length, "redacted": True}] * size
            self.reject(bad)
        bad = copy.deepcopy(env); bad["data"]["observations"] *= 2; bad["data"]["count"] = 2
        self.reject(bad)
        bad = copy.deepcopy(env); bad["data"]["observations"] *= 101
        self.reject(bad)
        bad = copy.deepcopy(MONITORING["failure_BC"]); bad["data"]["mode"] = "initial"
        self.reject(bad)

    def test_count_is_not_nrestarts_or_journal_context(self):
        env = copy.deepcopy(MONITORING["failure_A"])
        env["data"]["observations"][0]["nrestarts"] = 33637
        env["data"]["context"] = [{"code": "unit_failed", "summary": "Unit failure observed; context withheld.", "redacted": True}] * 5
        self.audit.accept(env)
        self.assertEqual(self.audit.totals(), {FAILED: 1})
        for value in ("failed_executions", "terminal_failed_state_notifications"):
            good = copy.deepcopy(env); good["data"]["coverage"]["basis"] = value
            validate_envelope(good)
        bad = copy.deepcopy(env); bad["data"]["coverage"]["basis"] = "confirmed_kill_actions"
        self.reject(bad)

    def test_kernel_vs_oomd_and_unknown_evidence(self):
        self.audit.accept(MONITORING["oomd"])
        self.audit.accept(MONITORING["oom"])
        self.assertEqual(self.audit.totals(), {OOM: 2})
        for field, value in (("pid", 0), ("confirmed", False), ("killer", "pressure"), ("kill_unit", "oomd_cgroup")):
            bad = copy.deepcopy(MONITORING["oom"]); bad["data"]["observations"][0][field] = value
            self.reject(bad)
        for field, value in (("pid", 123), ("rss_bytes", 1024)):
            bad = copy.deepcopy(MONITORING["oomd"]); bad["data"]["observations"][0][field] = value
            self.reject(bad)
        bad = copy.deepcopy(MONITORING["failure_A"])
        bad["data"]["observations"][0].update(exit_code="killed", exit_status=1, signal="SIGKILL")
        self.reject(bad)

    def test_review_identity_equivalence_through_helper_validator_and_restart(self):
        # The helper normalizes equivalent inputs, while the wire boundary rejects
        # noncanonical representations rather than rewriting immutable retry bytes.
        for family in (FAILED, OOM, "bloodbank.system.service.restarted"):
            env = copy.deepcopy(FIXTURES[family])
            env["data"]["source"].update(boot_id="abcdefab-abcd-4abc-8abc-abcdefabcdef", manager_uid=1000)
            row = env["data"]["observations"][0]
            row["observation_id"] = observation_id(family, env["data"]["source"], row["source_record_id"])
            env["id"] = env["data"]["batch_id"] = batch_id(family, [row["observation_id"]])
            validate_envelope(env)
            self.assertTrue(self.audit.accept(env))
            self.audit.close(); self.audit = AuditFixture(self.path)
            self.assertFalse(self.audit.accept(env))
            for field, value in (("boot_id", env["data"]["source"]["boot_id"].upper()), ("manager_uid", 1000.0)):
                variant = copy.deepcopy(env); variant["data"]["source"][field] = value
                self.assertEqual(observation_id(family, variant["data"]["source"], row["source_record_id"]), row["observation_id"])
                with self.assertRaises(EnvelopeInvalid):
                    validate_envelope(variant)
                self.reject(variant)
            self.assertEqual(self.audit.totals()[family], 1)
        for uid in (True, -1, 1000.5, "1000"):
            source = copy.deepcopy(env["data"]["source"]); source["manager_uid"] = uid
            with self.assertRaises(ValueError):
                observation_id(family, source, "journal:A")

    def test_review_oom_system_user_unknown_scope_is_honest(self):
        for manager in ("system", None, "user"):
            env = copy.deepcopy(MONITORING["oom"])
            source = env["data"]["source"]
            source.update(manager=manager, manager_uid=None)
            row = env["data"]["observations"][0]
            row.update(unit="wayout-desktop.service" if manager == "system" else None,
                       cgroup="/system.slice/wayout-desktop.service" if manager == "system" else None)
            row["observation_id"] = observation_id(OOM, source, row["source_record_id"])
            env["id"] = env["data"]["batch_id"] = batch_id(OOM, [row["observation_id"]])
            validate_envelope(env)
            self.assertTrue(self.audit.accept(env))
            if manager != "user":
                bad = copy.deepcopy(env); bad["data"]["source"]["manager_uid"] = 1000
                self.reject(bad)
            bad = copy.deepcopy(MONITORING["failure_A"]); bad["data"]["source"]["manager"] = manager
            if manager != "user":
                self.reject(bad)  # MONI-3 remains user-manager scoped.
        self.assertEqual(self.audit.totals(), {OOM: 3})

    def test_review_field_aware_privacy_cannot_persist_embedded_paths(self):
        values = ("record=/home/person/private", "error:/home/person/private", r"C:\Users\person\private",
                  "https://user:pass@example.invalid", "person@example.invalid", "token=synthetic", "Bearer synthetic")
        for family in (FAILED, OOM, "bloodbank.system.service.restarted"):
            base = copy.deepcopy(FIXTURES[family])
            # Exercise every open string field, not only result; contextual prose is
            # fixed and the sole slash exception is the observed cgroup attribution.
            paths = [("source", "host"), ("coverage", "gap_reason"), ("coverage", "cursor_before"),
                     ("coverage", "cursor_after")]
            paths += [("observations", 0, field) for field in
                      ("source_record_id", "cursor", "unit", "cgroup", "incident_id", "incident_evidence")]
            if family == FAILED:
                paths += [("observations", 0, "result"), ("observations", 0, "signal")]
            if family.endswith(".restarted"):
                paths += [("observations", 0, "invocation_id")]
            for path in paths:
                for value in values:
                    bad = copy.deepcopy(base); parent = bad["data"]
                    for key in path[:-1]:
                        parent = parent[key]
                    parent[path[-1]] = value
                    with self.subTest(family=family, path=path, value=value):
                        self.reject(bad)
        self.assertEqual(self.audit.db.execute("SELECT count(*) FROM batches").fetchone()[0], 0)
        self.assertEqual(self.audit.totals(), {})

    def test_compound_credentials_rejected_before_persistence_across_restart(self):
        registry = _build_registry()
        for family in (FAILED, OOM, "bloodbank.system.service.restarted"):
            inventory = next(row for row in INVENTORY if row["type"] == family)
            schema = json.loads((ROOT / inventory["schema"]).read_text())
            validator = Draft202012Validator(schema, registry=registry,
                                            format_checker=Draft202012Validator.FORMAT_CHECKER)
            model = getattr(MODELS, inventory["python_export"])
            paths = [("coverage", "cursor_before"), ("observations", 0, "cursor")]
            if family == FAILED:
                paths.append(("observations", 0, "result"))
            for path in paths:
                for marker in credential_markers():
                    env = copy.deepcopy(FIXTURES[family]); parent = env["data"]
                    for key in path[:-1]:
                        parent = parent[key]
                    parent[path[-1]] = marker
                    with self.subTest(family=family, path=path, marker=marker):
                        self.assertTrue(validator.is_valid(env))
                        model.model_validate(env)
                        with self.assertRaisesRegex(EnvelopeInvalid, "sanitized opaque token"):
                            validate_envelope(env)
                        with self.assertRaisesRegex(EnvelopeInvalid, "sanitized opaque token"):
                            self.audit.accept(env)
                        self.audit.close(); self.audit = AuditFixture(self.path)
                        self.assertEqual(self.audit.db.execute("SELECT count(*) FROM batches").fetchone()[0], 0)
                        self.assertEqual(self.audit.totals(), {})

    def test_credential_guard_preserves_nonsensitive_units_cursors_after_restart(self):
        units = ("app@access_token.service", "refresh-token@worker.service",
                 "passwordless@foo.service", r"app@foo\x20bar.service", "api_key.service")
        cursor = "s=synthetic;i=1;b=synthetic;m=2;t=3;x=4"
        saved = []
        for family in (FAILED, OOM, "bloodbank.system.service.restarted"):
            for i, unit in enumerate(units):
                env = copy.deepcopy(FIXTURES[family]); data = env["data"]; row = data["observations"][0]
                row.update(unit=unit, cgroup="/user.slice/app.slice/" + unit, cursor=cursor,
                           source_record_id=f"journal:credential-control-{i}")
                data["coverage"].update(cursor_before=cursor, cursor_after=cursor)
                if family == FAILED:
                    row["result"] = "tokenizer=done"
                row["observation_id"] = observation_id(family, data["source"], row["source_record_id"])
                env["id"] = data["batch_id"] = batch_id(family, [row["observation_id"]])
                validate_envelope(env)
                self.assertTrue(self.audit.accept(env))
                saved.append(env)
        self.audit.close(); self.audit = AuditFixture(self.path)
        self.assertEqual(self.audit.totals(), {FAILED: 5, OOM: 5, "bloodbank.system.service.restarted": 5})
        for env in saved:
            body = self.audit.db.execute("SELECT body FROM batches WHERE id=?", (env["id"],)).fetchone()[0]
            self.assertEqual(json.loads(body), env)
            self.assertFalse(self.audit.accept(env))

    def test_review_template_and_escaped_units_persist_without_erasing_identity(self):
        for i, unit in enumerate(("app@foo.service", r"app@foo\x20bar.service", r"app@foo\x2fbar.service")):
            for family in (FAILED, OOM, "bloodbank.system.service.restarted"):
                env = copy.deepcopy(FIXTURES[family]); row = env["data"]["observations"][0]
                row.update(unit=unit, cgroup="/user.slice/app.slice/" + unit, source_record_id=f"journal:template-{i}")
                row["observation_id"] = observation_id(family, env["data"]["source"], row["source_record_id"])
                env["id"] = env["data"]["batch_id"] = batch_id(family, [row["observation_id"]])
                validate_envelope(env)
                self.assertTrue(self.audit.accept(env))
                stored = self.audit.db.execute("SELECT body FROM batches WHERE id=?", (env["id"],)).fetchone()[0]
                self.assertEqual(json.loads(stored)["data"]["observations"][0]["unit"], unit)
        self.audit.close(); self.audit = AuditFixture(self.path)
        self.assertEqual(sum(self.audit.totals().values()), 9)

    def test_review_incident_labels_do_not_cross_source_partitions(self):
        for field, value in (("host", "different-host"), ("boot_id", "22222222-2222-4222-8222-222222222222"),
                             ("manager_uid", 1000)):
            with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="bb53-incident-") as tmp:
                audit = AuditFixture(Path(tmp) / "audit.sqlite")
                try:
                    audit.accept(MONITORING["oom"])
                    failed = copy.deepcopy(MONITORING["onfailure"])
                    source = failed["data"]["source"]; source[field] = value
                    row = failed["data"]["observations"][0]
                    row["observation_id"] = observation_id(FAILED, source, row["source_record_id"])
                    failed["id"] = failed["data"]["batch_id"] = batch_id(FAILED, [row["observation_id"]])
                    audit.accept(failed)
                    self.assertEqual(audit.totals(), {FAILED: 1, OOM: 1})
                    self.assertEqual(audit.evidenced_incidents(), [])
                finally:
                    audit.close()
        # A system-manager OOM cannot join a user-manager OnFailure either.
        oom = copy.deepcopy(MONITORING["oom"]); oom["data"]["source"].update(manager="system", manager_uid=None)
        row = oom["data"]["observations"][0]
        row["observation_id"] = observation_id(OOM, oom["data"]["source"], row["source_record_id"])
        oom["id"] = oom["data"]["batch_id"] = batch_id(OOM, [row["observation_id"]])
        self.audit.accept(oom); self.audit.accept(MONITORING["onfailure"])
        self.assertEqual(self.audit.evidenced_incidents(), [])

    def test_review_timestamp_precision_is_microseconds_not_silent_truncation(self):
        env = copy.deepcopy(MONITORING["failure_A"])
        for value in ("2026-11-28T12:00:00.0000009Z", "2026-11-28T12:05:00.0000009Z"):
            bad = copy.deepcopy(env); bad["data"]["window"]["end"] = value
            self.reject(bad)
        env["data"]["window"]["end"] = "2026-11-28T12:00:00.000001Z"
        env["data"]["observations"][0]["occurred_at"] = "2026-11-28T12:00:00Z"
        self.assertTrue(self.audit.accept(env))

    def test_review_transaction_failure_leaves_no_partial_batch(self):
        target = MONITORING["failure_BC"]["data"]["observations"][1]["observation_id"]
        self.audit.db.execute("CREATE TRIGGER inject_failure BEFORE INSERT ON observations WHEN NEW.id='" + target +
                              "' BEGIN SELECT RAISE(ABORT, 'synthetic insert failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.audit.accept(MONITORING["failure_BC"])
        self.audit.close(); self.audit = AuditFixture(self.path)
        self.assertEqual(self.audit.db.execute("SELECT count(*) FROM batches").fetchone()[0], 0)
        self.assertEqual(self.audit.totals(), {})

    def test_privacy_and_identity_guards(self):
        for text in ("Bearer abc", "password=abc", "https://user:pass@example.invalid", "/home/person/private", "person@example.invalid", "raw journal prose"):
            bad = copy.deepcopy(MONITORING["failure_A"])
            bad["data"]["context"] = [{"code": "unit_failed", "summary": text, "redacted": True}]
            self.reject(bad)
        for field, value in (("result", "token=abc"), ("source_record_id", "https://bad.invalid"),
                             ("cgroup", "/home/person/private"), ("incident_id", "guess-from-timing")):
            bad = copy.deepcopy(MONITORING["failure_A"]); bad["data"]["observations"][0][field] = value
            self.reject(bad)
        bad = copy.deepcopy(MONITORING["failure_A"]); bad["data"]["source"]["boot_id"] = "22222222-2222-4222-8222-222222222222"
        self.reject(bad)


if __name__ == "__main__":
    unittest.main(verbosity=2)
