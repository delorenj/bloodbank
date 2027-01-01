#!/usr/bin/env bash
#
# Schema ↔ validator consistency check.
#
# For every *.json under bloodbank/schemas/bloodbank/**, build a
# minimal envelope using the schema's declared (type, kind) and run it
# through core.validate.assert_contract. Any schema whose declared type
# is rejected by the stdlib contract surface (allowlist drift, banned-token
# slip, kind/action mismatch) flags as FAIL.
#
# This is the safety net against the "false confidence" drift the
# RECOMMENDATION.md fold-in was meant to eliminate: schemas live in this
# repo, the validator lives in this repo, and this smoke asserts they
# stay aligned without anyone having to remember to check.
#
# Stdlib-only. No Docker. No jsonschema required (only assert_contract).
#
# Exit codes:
#   0 — every schema's declared type passes the validator's contract checks
#   1 — at least one schema declares a type the validator rejects
#   2 — unexpected error (e.g. validator not importable)
#
# Usage:
#   bash ops/smoketest/smoketest-schema-contract-consistency.sh

set -euo pipefail

BLOODBANK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

cd "$BLOODBANK_ROOT"

PYTHONPATH="${BLOODBANK_ROOT}/services/agent-hooks${PYTHONPATH:+:$PYTHONPATH}" \
python3 - <<'PY'
import json
import sys
import uuid
from pathlib import Path

try:
    from core.validate import (
        ContractViolation,
        EVENT_ACTIONS,
        COMMAND_ACTIONS,
        assert_contract,
        subject_for,
    )
except Exception as exc:  # noqa: BLE001
    print(f"smoketest-schema-contract-consistency: cannot import validator: {exc!r}", file=sys.stderr)
    sys.exit(2)


ROOT = Path("schemas/bloodbank")
schemas = sorted(ROOT.rglob("*.json"))
if not schemas:
    print("smoketest-schema-contract-consistency: no schemas found", file=sys.stderr)
    sys.exit(2)


def minimal_envelope(ce_type: str, kind: str) -> dict:
    """Build the smallest envelope that should pass assert_contract for (type, kind)."""
    domain = ce_type.split(".")[1]
    subject = subject_for(ce_type, kind)
    env = {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        "source": "urn:33god:test:schema-consistency",
        "type": ce_type,
        "subject": subject,
        "time": "2026-01-01T00:00:00.000Z",
        "correlationid": str(uuid.uuid4()),
        "causationid": str(uuid.uuid4()),
        "producer": "schema-consistency-smoketest",
        "service": "schema-consistency-smoketest",
        "domain": domain,
        "kind": kind,
        "data": {},
        "actor": {"type": "service", "agent_id": "bloodbank.test.schema-consistency"},
    }
    if kind == "event":
        env["ordering_key"] = "test:1"
    elif kind == "command":
        env["command_id"] = str(uuid.uuid4())
        env["idempotency_key"] = "test:1"
        env["delivery"] = "single_consumer"
    if ce_type == "bloodbank.review.feedback.send":
        from core.review_feedback import build_command, feedback_digest
        row = {
            "submissionId": "d527db73-4ac3-44d8-a869-636389558b1c",
            "projectId": "greeninbetween", "revisionId": "a" * 64,
            "artifactId": "test-artifact", "author": "reviewer@example.com",
            "recipient": "green-in-between-pm", "note": "Saved note",
            "annotations": [{"id": "saved-1", "version": 1,
                             "author": "reviewer@example.com", "kind": "text",
                             "anchor": {}, "comment": "Saved comment",
                             "updatedAt": "2026-01-01T00:00:00Z"}],
            "correlationId": "45bdbbab-7fcb-431c-8481-e39ec0c21080",
            "createdAt": "2026-01-01T00:00:00Z",
        }
        row["digest"] = feedback_digest(row)
        return build_command(row)
    if ce_type == "bloodbank.project.app_launch.recorded":
        sys.path.insert(0, str(Path("services/agent-hooks/tests").resolve()))
        from tolt_contract_fixtures import envelope_for
        return envelope_for("launch")
    if ce_type == "bloodbank.project.artifact.create":
        # Command and reply share one type and one schema (AD-3); their payloads are the
        # contract fixtures (the project-contracts fixture file holds facts only).
        fixture = {"command": "command.inline", "reply": "reply.published"}[kind]
        return json.loads(Path(f"services/agent-hooks/tests/fixtures/project.artifact.create.{fixture}.json").read_text())
    if ce_type == "bloodbank.project.artifact.delete":
        # Command and reply share one type and one schema, as create's do.
        fixture = {"command": "command.projects", "reply": "reply.deleted"}[kind]
        return json.loads(Path(f"services/agent-hooks/tests/fixtures/project.artifact.delete.{fixture}.json").read_text())
    if ce_type == "bloodbank.project.device.enroll":
        # MOBI-60: command and reply share one type and one schema, as artifact.create's do.
        fixture = {"command": "command.android", "reply": "reply.confirmed"}[kind]
        return json.loads(Path(f"services/agent-hooks/tests/fixtures/project.device.enroll.{fixture}.json").read_text())
    if ce_type == "bloodbank.project.device.pair":
        # MOBI-82: a command with a one-time secret handle, and a reply in a schema file of its own.
        fixture = {"command": "command", "reply": "reply.success"}[kind]
        return json.loads(Path(f"services/agent-hooks/tests/fixtures/project.device.pair.{fixture}.json").read_text())
    if ce_type == "bloodbank.project.artifact.deleted":
        return json.loads(Path("services/agent-hooks/tests/fixtures/project.artifact.deleted.projects.json").read_text())
    if domain == "project":
        # data: {} cannot satisfy assert_project_invariants; use the internal
        # fixture and bind the two cross-field keys the validator checks.
        # Activity fixtures are keyed by audience; other project facts are one payload.
        fixtures = json.loads(Path("ops/fixtures/project-contracts.v1.json").read_text())
        entry = fixtures[ce_type]
        payload = entry["internal"] if "internal" in entry else entry
        env["data"] = payload
        # A device fact belongs to the hub's Registry, not to a project: its bucket is the device.
        env["ordering_key"] = (f"device:{payload['device_name']}" if ce_type.startswith("bloodbank.project.device.")
                               else f"project:{payload['project']['slug']}")
        if ce_type == "bloodbank.project.device.mismatch":
            # MOBI-60: a mismatch is caused by its enroll command and comes from the hub.
            env["causationid"] = payload["command_id"]
            env["producer"] = env["service"] = "mobile-deploy-hub"
        if "generator" in payload:
            env["correlationid"] = payload["generator"]["run_id"]
        if ce_type == "bloodbank.project.artifact.created":
            # An artifact fact is caused by the agent event whose bytes were
            # captured (assert_project_invariants); bind the envelope to the
            # fixture's source_event.id the way the sidecar producer does.
            env["causationid"] = payload["origin"]["source_event"]["id"]
        if ce_type == "bloodbank.project.artifact.published":
            # A publish fact carries uuid5 identity (location + manifest digest) so
            # an identical republish dedupes; it has no causation chain.
            from core.validate import project_artifact_published_ids
            env["id"] = project_artifact_published_ids(payload)[1]
            env["causationid"] = None
            env["producer"] = "artifacts-skill"
            env["service"] = "artifacts"
    if domain == "watch":
        # data: {} cannot satisfy assert_watch_invariants; bind the ordering
        # bucket to the target id and causationid to the event answered.
        parent = {
            "bloodbank.watch.target.detected": "source_event_id",
            "bloodbank.watch.target.routed": "detection_event_id",
        }[ce_type]
        env["data"] = {"watch_id": "test-target", parent: env["causationid"]}
        env["ordering_key"] = "watch:test-target"
    if domain == "game":
        sys.path.insert(0, str(Path("services/agent-hooks/tests").resolve()))
        from tolt_contract_fixtures import CASES, envelope_for
        case = next(name for name, (type_name, _, _) in CASES.items() if type_name == ce_type)
        env = envelope_for(case)
    if ce_type in {"bloodbank.cron.candybar.created", "bloodbank.cron.candybar.deleted"}:
        fixtures = json.loads(Path("ops/fixtures/cron-candybar-contracts.json").read_text())
        key = "created_v1" if ce_type.endswith(".created") else "deleted"
        env.update(fixtures[key])
    return env


pass_count = 0
fail_count = 0

print(f"smoketest-schema-contract-consistency: verifying {len(schemas)} schema(s)")

for sp in schemas:
    rel = sp.relative_to(Path("schemas")).as_posix()
    try:
        s = json.loads(sp.read_text())
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL {rel}: cannot parse JSON: {exc}")
        fail_count += 1
        continue

    type_prop = s.get("properties", {}).get("type", {})
    kind_prop = s.get("properties", {}).get("kind", {})
    domain_prop = s.get("properties", {}).get("domain", {})

    if "const" not in type_prop:
        print(f"FAIL {rel}: properties.type.const missing")
        fail_count += 1
        continue
    # kind is a const for single-kind schemas. A command's reply shares the
    # command's type and therefore its schema file (_schema_path_for maps
    # type -> file 1:1; event-naming.md §5: a reply mirrors the command it
    # answers), so a command schema may declare kind as enum [command, reply].
    # Any other enum (e.g. mixing event with command) is a naming defect.
    # A command on the ephemeral profile has its reply beside it instead, in
    # <entity>.<action>.reply.json.
    if "const" in kind_prop:
        kinds = [kind_prop["const"]]
    elif isinstance(kind_prop.get("enum"), list) and kind_prop["enum"]:
        kinds = list(kind_prop["enum"])
        if "command" not in kinds or not set(kinds) <= {"command", "reply"}:
            print(f"FAIL {rel}: properties.kind.enum {kinds!r} must be [command, reply] "
                  f"(only a command may share its schema, with its reply)")
            fail_count += 1
            continue
    else:
        print(f"FAIL {rel}: properties.kind.const (or a [command, reply] enum) missing")
        fail_count += 1
        continue
    if "const" not in domain_prop:
        print(f"FAIL {rel}: properties.domain.const missing")
        fail_count += 1
        continue

    ce_type = type_prop["const"]
    domain = domain_prop["const"]

    # type segment 2 must equal domain.const
    if ce_type.split(".")[1] != domain:
        print(f"FAIL {rel}: type segment 2 != domain.const ({ce_type.split('.')[1]!r} vs {domain!r})")
        fail_count += 1
        continue

    failed = False
    for kind in kinds:
        env = minimal_envelope(ce_type, kind)
        try:
            assert_contract(env)
        except ContractViolation as exc:
            action = ce_type.split(".")[-1]
            hint = ""
            if kind == "event" and action not in EVENT_ACTIONS:
                hint = f" (hint: action {action!r} missing from EVENT_ACTIONS allowlist in validate.py §8.1)"
            elif kind in ("command", "reply") and action not in COMMAND_ACTIONS:
                hint = f" (hint: action {action!r} missing from COMMAND_ACTIONS allowlist in validate.py §8.2)"
            label = f"{ce_type} [{kind}]" if len(kinds) > 1 else ce_type
            print(f"FAIL {label}: {exc}{hint}")
            failed = True
    if failed:
        fail_count += 1
        continue

    print(f"PASS {ce_type}" + (f" [{', '.join(kinds)}]" if len(kinds) > 1 else ""))
    pass_count += 1

print(f"smoketest-schema-contract-consistency: {pass_count} pass, {fail_count} fail")

if fail_count:
    print("smoketest-schema-contract-consistency: FAIL")
    sys.exit(1)

print("smoketest-schema-contract-consistency: PASS")
PY
