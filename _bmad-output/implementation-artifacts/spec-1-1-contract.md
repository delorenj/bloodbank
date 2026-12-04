---
title: 'Story 1.1: artifact.create command/reply contract and the artifact_service fact'
type: 'feature'
created: '2026-12-04'
status: 'done'
baseline_revision: 'be0f5309f0603a5aeb3cc981bd200303770a42c0'
baseline_revision_skillex_all_skills: 'a7364001a818034de5ccae2d255e3f1163ddb4ce'
baseline_revision_33god: 'f1188eabb1e70edf79b0b998d9d0c0917586f0cf'
review_loop_iteration: 0
followup_review_recommended: true
context:
  - '{project-root}/_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md'
  - '{project-root}/_bmad-output/implementation-artifacts/epic-1-context.md'
  - '{project-root}/docs/event-naming.md'
warnings: ['oversized']
deferred:
  - summary: >-
      Existing minio-share facts were emitted under the old id formula (no share_token_sha256 term) and now fail assert_contract on replay or re-backfill.
    evidence: |-
      maybe-false: test_old_share_id_formula_is_refused pins the refusal, and backfill_events.py now re-derives different ids. Settle by counting bloodbank.project.artifact.published facts with data.artifact.host minio-share in Candystore; if any exist, add a legacy-id replay path or re-derive them once.
    location: >-
      services/agent-hooks/core/validate.py project_artifact_location; skillex artifacts/scripts/backfill_events.py
    severity: medium (unverified)
  - summary: >-
      The artifact_service fact's lineage to its command (correlationid, origin.tool/machine/agent, actor.agent_id) is documented in 11.4 but asserted by no test or validator rule.
    evidence: |-
      A single envelope cannot see its command; editing the service fact fixture's correlationid, origin.machine or actor.agent_id still passes both gates. Land a cross-fixture test with the story that builds the service emitter (epic 2).
    location: >-
      services/agent-hooks/tests/test_project_artifact_published.py; docs/event-naming.md 11.4
    severity: medium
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

### 2026-12-04 — Review pass
- verdicts: 32 findings — high 0, medium 6, low 14, false 9, maybe-false 3
- findings:
  - `[false]` `[reject]` blind: command allows 2000 files but the fact caps at 255 — spine Deferred/known-limits line 369 accepts it ("for those folders the key and the fact id differ"); doc now says so.
  - `[medium]` `[patch]` blind: entry never checked against files[].path — patched: validator refuses an entry that is not one of files[].path (`test_entry_must_name_a_file`); the kind-vs-file-count sub-claim has no spine rule and stays service policy.
  - `[medium]` `[patch]` blind: path hygiene accepts `a//b`, `./a`, trailing `/`, backslash — patched: schema `safe_path` pattern and `_create_safe_path` refuse empty/`.` segments, trailing slash and backslash; cases added to `test_unsafe_paths_refused`, `.well-known/a..b.css` stays legal.
  - `[low]` `[reject]` blind: inline base64/sha256/bytes not checked — AD-8/AD-10 assign the digest check to the service (`rejected` digest_mismatch); the fix is a new decode+hash guard.
  - `[low]` `[reject]` blind: head_meta_sha256 serialization underspecified — no code in this story computes it; the service story (epic 2) defines it.
  - `[false]` `[reject]` blind: reply ids not deterministic, event_ids not tied to key — clients match replies by causationid (AD-6); key != fact id for folders over 255 files (spine), so equality would be wrong.
  - `[low]` `[reject]` blind: accepted/failed replies may carry entry_url — spine reply shape has `entry_url?` on every state, only share forbids it (enforced); the URL is derived from the location.
  - `[false]` `[reject]` blind: error.code has no closed vocabulary — spine AD-17/line 287 defines codes as snake_case and stable with an open `...` list.
  - `[false]` `[reject]` blind: share token floor of 16 hex is low — spine AD-4 fixes `share_token hex16-64`; schema, validator and doc match it.
  - `[maybe-false]` `[defer]` blind: existing share ids change with no migration — deferred (medium unverified); settle by counting minio-share facts in Candystore.
  - `[low]` `[reject]` blind: id formula in three places, parity test guarded by `VALIDATE is not None` — the bloodbank checkout is always present here (25 skillex tests ran the parity branch); bus.py's copy retires in phase 5.
  - `[false]` `[reject]` blind: schema and stdlib not at parity on hygiene — the contract requires the stdlib gate to refuse what the schema refuses, not the converse; the validator is stricter by design.
  - `[false]` `[reject]` blind: kind other than command treated as reply — probed: `kind: event` is refused first by the generic check ("event action 'create' not in past-tense allowlist"), an unknown kind by "unknown kind".
  - `[low]` `[reject]` blind: bb-emit inference silent on import failure, applies to every command-only action — an import failure already disables assert_contract for every type; inference only turns a type that must fail as an event into a command.
  - `[low]` `[reject]` blind: no share reply fixture, Bb-Resend untested, no AsyncAPI/EventCatalog entry — share replies are built and tested in-module; Bb-Resend is client/service behaviour (epics 2-3); AsyncAPI is not a 1.1 acceptance criterion.
  - `[medium]` `[patch]` edge: entry not one of files — same group as the blind entry finding; patched there.
  - `[medium]` `[patch]` edge: empty/`.` segments, trailing slash, backslash — same group as the blind path finding; patched there.
  - `[low]` `[reject]` edge: `a` and `a/b`, or case-only differences, in one command — uncommon in generated manifests; the fix is a new prefix/casefold guard.
  - `[low]` `[reject]` edge: inline base64 validity and length — same reasoning as the blind inline finding (service-owned digest check).
  - `[low]` `[reject]` edge: reply entry_url may name another location — the service is the only reply producer and derives it; the fix is a URL-parsing guard.
  - `[false]` `[reject]` edge: reply counts/kind can contradict the command — one envelope cannot see its command; the claim needs the service, not the validator.
  - `[low]` `[reject]` edge: share token value echoed in other string fields — replies and facts never hold the token value to compare against; a hex-run scan would hit every sha256.
  - `[low]` `[reject]` edge: schema `$` patterns and trailing newline — ECMA-262 `$` is end-of-input; the stdlib mirror uses fullmatch, so any laxity is on the schema side, which the contract tolerates.
  - `[medium]` `[patch]` edge: bb-emit ignores BLOODBANK_CAUSATION_ID that 11.4.1 documents — patched: artifact.create takes `--causation`, else `$BLOODBANK_CAUSATION_ID`, else null (`test_causation_env_fills_a_null_causationid`); correlationid already followed `$BLOODBANK_CORRELATION_ID`/command_id.
  - `[maybe-false]` `[defer]` edge: historical share facts refused on replay — same group as the blind share-id finding; deferred.
  - `[low]` `[reject]` edge: bb-emit import failure defaults artifact.create to an event — same reasoning as the blind inference finding.
  - `[medium]` `[defer]` verification-gap: fact-to-command lineage (correlationid, origin, actor.agent_id) untested — deferred to the service emitter story, as the layer filed.
  - `[low]` `[reject]` verification-gap: command-only inference tested only for `create` — inference changes only types that would fail as events; other domains' fixtures are out of proportion.
  - `[maybe-false]` `[defer]` verification-gap: share ids change for already-published facts — same group as the blind share-id finding; deferred.
  - `[low]` `[reject]` intent: no `bb emit --check` transcript in the spec — the fix is an edit to this build's spec; the transcript is recorded under Auto Run Result.
  - `[false]` `[reject]` intent: live proof on the shared checkout not evidenced — run on `~/code/33GOD/bloodbank` at 1e0ca3d after pull: PASS (transcript below).
  - `[false]` `[reject]` intent: three-repo delivery not visible — bloodbank 1e0ca3d, skillex all-skills and 33GOD are pushed (`main...origin/main` in each).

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

## Auto Run Result

**Status: done.** No acceptance criterion needs a human, so there are no operator_actions.

**Summary.** `bloodbank.project.artifact.create` now has one validated contract for both the command and its reply. The `project.artifact.published` fact gained the `artifact_service` basis. Every producer and destination uses one AD-5 id formula, and that formula now includes the share-token term. The legacy share publisher, skillex `bus.py`, follows the same formula.

**Files changed:**
- `schemas/bloodbank/project/artifact.create.json`: new schema with `command_data` and `reply_data`, closed at every level.
- `schemas/bloodbank/project/artifact.published.json`:
  - adds the `artifact-service` producer and service pairing, basis `artifact_service`, and tool `artifact-sidecar`;
  - requires a uuid `causationid` on the service basis.
- `services/agent-hooks/core/validate.py`:
  - adds the create type constant and the location and key helpers;
  - adds the share term to the published ids;
  - adds the command and reply invariants, a stdlib mirror of the schema shape, the 512 KiB limit, and the deferred-story refusals;
  - adds the entry-membership and path-segment rules;
  - adds the fact basis rules.
- `bin/bb-emit` (the `--check` printout covers both id fields):
  - derives the AD-5 key, sets `id = command_id` and infers `kind=command`;
  - roots `correlationid` and `causationid` per AD-6.
- `services/agent-hooks/tests/fixtures/project.artifact.create.*.json` and `project.artifact.published.service.json`: 3 command fixtures, 6 reply fixtures and 1 fact fixture.
- `services/agent-hooks/tests/test_project_artifact_create.py`, `test_bb_emit_artifact_create.py`, `test_project_artifact_published.py`: the positives and every matrix negative.
- `ops/smoketest/smoketest-project-artifact-contracts.py` and `smoketest-schema-contract-consistency.sh`: both now chain the new modules and fixtures.
- `docs/event-naming.md`:
  - updates 11.4 and adds 11.4.1, covering the command, reply, state machine, AD-5 key and head rule, and `Bb-Resend`;
  - covers the path rules, the over-255-file folder exception, and the bb-emit lineage defaults.
- skillex `artifacts/scripts/bus.py`, `backfill_events.py`, `test_bus.py`: the share term in ids, with tests; `artifact-service/SKILL.md`: a status row for 1.1.
- 33GOD `_bmad-output/planning-artifacts/initiatives.md`: I-16 now links the spine, the epics and the spec.

**Review findings.** 32 findings: 0 high, 6 medium, 14 low, 9 false, 3 maybe-false.
- **Patched (3 entries, all medium):**
  - an entry must name a file;
  - paths may not have empty or `.` segments, a trailing slash or a backslash;
  - bb-emit honours `BLOODBANK_CAUSATION_ID`.
- **Deferred (2):** share-id migration for facts already published (medium, unverified), and the fact-to-command lineage tests (medium).
- **Rejected (21):** each rejection and its reason is in the Review Triage Log above. The 9 false findings were refuted by the spine (AD-4, AD-5, and AD-17 for the 255 cap, token floor and error codes), by a probe of the kind dispatch, and by the live proof and push state. The 12 low findings were either service-owned (digest, head meta, entry_url), new guards for rare input, or a spec edit.

**Follow-up review recommended: true.** This first pass patched 3 medium entries, 0 high. The unverified risk is the tightened path rule: no producer sends `artifact.create` yet. The `publish.py` folder walk could emit a path with a `./` prefix or a trailing `/` and be refused once 2.x switches it to the command path. That 2.x review should run its folder fixtures through `assert_contract`.

**Verification:**
- `mise run smoketest:schemas`: exit 0. The artifact contracts ran 331 tests OK, and schema-contract-consistency, bloodbank-naming and agent-hooks-ssot all passed.
- The agent-hooks suite, with `test_sync_coexistence.py` ignored in the clone because its `parents[3]/skillex` path is pre-existing and clone-only: 468 passed and 1 deselected. The shared checkout ran the full suite before the patches: 465 passed.
- skillex `artifacts/scripts` with `BLOODBANK_REPO` set to the clone: 25 passed.
- Live proof on the shared checkout `~/code/33GOD/bloodbank` at 1e0ca3d after the pull:
  ```
  $ jq .data services/agent-hooks/tests/fixtures/project.artifact.create.command.inline.json | \
      python3 cli/bb.py emit --check --type bloodbank.project.artifact.create \
      --producer artifacts-skill --service artifacts --command-id 7d1c2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f
  PASS  bloodbank.project.artifact.create
    kind        command
    subject     bloodbank.cmd.project.artifact.create
    schemaref   bloodbank.project.artifact.create.v1
    dataschema  apicurio://holyfields/bloodbank.project.artifact.create/versions/1
    ordering_key  project:bloodbank
    correlationid 7d1c2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f
    causationid   None
    command_id    7d1c2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f
    idempotency_key ebdc392b-1f24-5b65-be26-4d9f7bf25305
    validated   yes (core.validate.assert_contract)
    schema      yes (core.validate.validate_envelope)
  ```
  The share fixture also passes, with key `0a959c86-0be9-586b-a3cf-f29eb1e099f4`.

**Residual risks:**
- The share-id formula change could invalidate facts already in Candystore (deferred).
- The lineage rules are documented but unenforced until the service exists (deferred).
- The tightened path rule is not yet exercised by any real producer.

