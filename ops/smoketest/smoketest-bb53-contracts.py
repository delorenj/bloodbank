#!/usr/bin/env python3
"""Offline BB-53 contracts, generated bindings, and durable replay fixtures."""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services/agent-hooks"))
from core.validate import ContractViolation, EnvelopeInvalid, assert_contract, validate_envelope, _build_registry
from jsonschema import Draft202012Validator
from core.service_observation import batch_id, observation_id
from sdk.bb53.examples.audit_consumer import AuditFixture

FIXTURES = json.loads((ROOT / "ops/fixtures/bb53-envelopes.json").read_text())
INVALID = json.loads((ROOT / "ops/fixtures/bb53-invalid.json").read_text())
MONITORING = json.loads((ROOT / "ops/fixtures/bb53-monitoring.json").read_text())
INVENTORY = json.loads((ROOT / "sdk/bb53/inventory.json").read_text())
MODELS = importlib.import_module("sdk.bb53.models")
FAILED = "bloodbank.system.service.failed"
OOM = "bloodbank.system.service.oom_killed"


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
        self.assertEqual(self.audit.evidenced_incidents(), ["incident-1"])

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
