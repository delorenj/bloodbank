---
title: 'Story 1.1: artifact.create command/reply contract and the artifact_service fact'
type: 'feature'
created: '2026-12-04'
status: 'in-progress'
baseline_revision: 'be0f5309f0603a5aeb3cc981bd200303770a42c0'
baseline_revision_skillex_all_skills: 'a7364001a818034de5ccae2d255e3f1163ddb4ce'
baseline_revision_33god: 'f1188eabb1e70edf79b0b998d9d0c0917586f0cf'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md'
  - '{project-root}/_bmad-output/implementation-artifacts/epic-1-context.md'
  - '{project-root}/docs/event-naming.md'
warnings: ['oversized']
deferred: []
---

<intent-contract>

## Intent

**Problem:** I-16 needs one validated command (`bloodbank.project.artifact.create`), its reply and the service-basis `project.artifact.published` fact before any producer or the service moves. Today no schema, validator rule, `bb-emit` derivation, fixture or doc exists for the command/reply, and the fact refuses `producer: artifact-service` and computes share ids that dedupe a new share token onto the old one.

**Approach:** Add one schema file holding `$defs.command_data` and `$defs.reply_data` selected by `kind` (AD-3), extend the fact schema additively (AD-6), enforce the cross-field rules (AD-4/5/6/7/8, AD-19) in `core/validate.py` with a stdlib mirror of the schema shape, derive the AD-5 key in `bin/bb-emit`, prove it with fixtures + tests chained into both smoketests, document it in `docs/event-naming.md`, and keep the legacy share-id producer (skillex `bus.py`) on the same formula. Level above the asker: every producer and destination gets the same contract; the legacy share publisher is kept in lockstep so it never fails the new id rule.

## Boundaries & Constraints

**Always:** `additionalProperties: false` at every level of command/reply data; host is derived (internal → `minio-projects`, external → `minio-share`), never sent; one id formula shared by validator, `bb-emit` and `bus.py`; non-share ids for every existing fixture unchanged; `mise run smoketest:schemas` green; stdlib-only `assert_contract` refuses what the schema refuses for the new shapes.

**Never:** change `_schema_path_for`; accept `audience: private`, kinds `video`/`gallery`, or `video`/`items`/`url_changed` fields before their stories (5.1 / 3.1); add a contract version token; put a share URL, share token or absolute path in a reply or fact; write `sprint-status.yaml`.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Inline command | fixture `project.artifact.create.command.inline.json` | both gates pass; `id == command_id`; key = AD-5 | none |
| Ref command | fixture `...command.ref.json` (`ref == "sha256:"+sha256`) | passes | none |
| Share command | fixture `...command.share.json` (external, `share_token`, no `url_date`) | passes; key includes `share_token_sha256` | none |
| Reply, each state | fixtures `...reply.<state>.json` ×6 | passes; `causationid == data.command_id` | none |
| Service fact | fixture `project.artifact.published.service.json` | passes | none |
| Unsafe path | abs path, `..`, newline/control char, >512 chars | refused | ContractViolation + schema error |
| Both inline and ref / neither | one file | refused | both gates |
| Oversize | serialized command > 524288 bytes | refused | ContractViolation |
| Host mismatch | `artifact.host` sent; internal+`share_token`; external+`url_date`; reply share host with `entry_url` | refused | both gates |
| Share leak | share URL in reply/fact string; `share_token` key in reply/fact | refused | both gates |
| Private / video | `audience: private`; `kind: video`; `artifact.video` | refused, message names the shipping story | both gates |
| Key mismatch | wrong `idempotency_key`; `command_id != id` | refused | ContractViolation |
| Basis mismatch | basis `artifact_service` with producer `artifacts-skill`; or with null causationid; producer `artifact-service` with `skill_publish` | refused | both gates |

</intent-contract>

## Code Map

- `schemas/bloodbank/project/artifact.published.json` -- fact schema; `producer`/`service` consts (lines ~37-42), `origin.basis`/`origin.tool` enums. Extend additively.
- `schemas/bloodbank/lifecycle/task.invoke.json` -- precedent for one file with command/reply `if kind` branches.
- `schemas/_common/cloudevent_base.v1.json` -- base envelope; `causationid` uuid|null; `command_id` uuid.
- `services/agent-hooks/core/validate.py` -- `ALLOWED_ENTITIES` already has `artifact` (~109), `COMMAND_ACTIONS` already has `create` (~179); `project_artifact_published_ids` (~516) gains the share term; `_assert_project_artifact_published` (~589) + `_shape` (~763) gain basis/producer rules; `assert_project_invariants` (~875) dispatches the new type; `assert_contract` (~1229).
- `services/agent-hooks/tests/test_project_artifact_published.py` -- existing fact tests; `rebind()` recomputes ids (share tests keep passing via rebind).
- `services/agent-hooks/tests/fixtures/project.artifact.published.sample.json` -- must stay byte-identical and valid.
- `bin/bb-emit` -- envelope build (~470-520); published-id special case (~505); command fields (~512-519); `--check` printout (~560-590); kind default `event` (~290).
- `ops/smoketest/smoketest-project-artifact-contracts.py` -- currently runs only `services/artifact-sidecar/test_sidecar.py`; chain the agent-hooks artifact tests in.
- `docs/event-naming.md` §11.4 (~811-853) -- published section; add the command/reply subsection after it.
- `~/code/skillex/all-skills/artifacts/scripts/bus.py` `derive_ids` (~153), `build_envelope` (~288); `backfill_events.py` `location_artifact_id` (~195) -- legacy share ids must follow AD-5. `test_bus.py` gates envelopes through bloodbank's `assert_contract` and is a `[verify]` command.
- `~/code/skillex/all-skills/artifact-service/SKILL.md` -- exists, registered (`skillex skill show artifact-service` ok); verify rules, update construction status.
- `~/code/33GOD/_bmad-output/planning-artifacts/initiatives.md` I-16 (~1127) -- add spine and epics links.

## Tasks & Acceptance

**Execution:**
- `schemas/bloodbank/project/artifact.create.json` -- new: base `$ref`, type/domain/schemaref/dataschema consts, `kind` enum command|reply, `ordering_key` pattern, command branch (subject cmd, `command_id`/`idempotency_key`/`delivery`, `data` → `$defs.command_data`), reply branch (subject rpy, producer/service `artifact-service`, `data` → `$defs.reply_data` with state-conditional `artifact`/`event_ids`/`error`).
- `schemas/bloodbank/project/artifact.published.json` -- producer/service enum + pairing, basis `artifact_service`, tool `artifact-sidecar`, causationid uuid when basis `artifact_service`.
- `services/agent-hooks/core/validate.py` -- `PROJECT_ARTIFACT_CREATE_TYPE`, shared location/key helper (`project_artifact_create_idempotency_key`), share term in `project_artifact_published_ids`, command/reply invariants + stdlib shape mirror + 512 KiB size check, fact basis rules; export new names.
- `bin/bb-emit` -- AD-5 key + `id = command_id` for `artifact.create` commands; infer `kind=command` for a 4-token type whose action is command-only; print `command_id`/`idempotency_key` on `--check` for commands.
- `services/agent-hooks/tests/fixtures/project.artifact.create.*.json`, `project.artifact.published.service.json` -- fixtures (3 commands, 6 replies, 1 fact).
- `services/agent-hooks/tests/test_project_artifact_create.py` -- positive fixtures + every matrix negative; `test_project_artifact_published.py` -- service basis, sidecar tool, share-term ids, legacy ids unchanged.
- `services/agent-hooks/tests/test_bb_emit_artifact_create.py` -- subprocess `bin/bb-emit --check` derives the key and prints type/subject/schemaref/dataschema.
- `ops/smoketest/smoketest-project-artifact-contracts.py` -- also run the two agent-hooks artifact test modules.
- `docs/event-naming.md` -- command, reply, state machine, AD-5 key + head rule, `Bb-Resend` header; fact basis/share-id update.
- skillex `bus.py`, `backfill_events.py`, `test_bus.py` -- share term in ids; skillex `artifact-service/SKILL.md` -- status row for 1.1; 33GOD `initiatives.md` -- link spine + epics.

**Acceptance Criteria:**
- Given the fixtures, when `mise run smoketest:schemas` and `mise run smoketest:project-artifact-contracts` run, then every positive passes and every matrix negative is refused.
- Given `bb emit --check --type bloodbank.project.artifact.create` with the inline fixture's data piped in, when it runs, then it prints PASS with kind command, subject `bloodbank.cmd.project.artifact.create`, schemaref `bloodbank.project.artifact.create.v1`, dataschema `apicurio://holyfields/bloodbank.project.artifact.create/versions/1` and the AD-5 `idempotency_key`.
- Given the existing published sample fixture, when ids are recomputed, then they are unchanged; given a share artifact, then ids include `share_token_sha256` in both validator and `bus.py`.
- Given the agent-hooks suite and skillex `test_bus.py`, when run, then green.
- Given `docs/event-naming.md`, the skill and I-16, then they document/link the contract as AC6/AC7 require.

## Spec Change Log

## Review Triage Log

## Design Notes

- Kinds `video`/`gallery` are refused in epic 1: their host (`r2-video`) needs `artifact.video.token`, which AD-4a adds in 3.1. Story 3.1 relaxes the enum.
- `accepted` is valid in the reply schema with no lane check; only the service decides when to send it (heavy lane, epic 3).
- Reply `artifact` is required for accepted/published/duplicate/superseded, optional for rejected/failed (a contract-rejected command may not yield one); `event_ids` only for published/duplicate; `error` only for rejected/failed, and `rejected` has `retryable: false`.
- When a reply carries `artifact`, the validator recomputes `artifact_id` (location) and `idempotency_key` (location + manifest) with the same helper as the fact.
- Inline bytes are not re-hashed by the validator: the service does it (AD-8/AD-10, `digest_mismatch`).
- Size = UTF-8 length of the compact JSON envelope (`separators=(",", ":")`, `ensure_ascii=False`).

## Verification

**Commands:**
- `mise run smoketest:schemas` -- expected: exit 0.
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider --deselect tests/test_hub_migration.py::test_cli_discovery_works_with_user_service_path` -- expected: all pass.
- `cd ~/code/skillex/all-skills/artifacts/scripts && python3 -m pytest -q -p no:cacheprovider .` -- expected: all pass.
- `jq .data services/agent-hooks/tests/fixtures/project.artifact.create.command.inline.json | python3 cli/bb.py emit --check --type bloodbank.project.artifact.create` -- expected: PASS, schema yes.
