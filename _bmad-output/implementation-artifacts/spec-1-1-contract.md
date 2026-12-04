---
title: 'Story 1.1: artifact.create command/reply contract and the artifact_service fact'
type: 'feature'
created: '2026-12-04'
status: 'done'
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
  - summary: >-
      test_sync_coexistence.py (sync.py vs project-notebook hook coexistence) runs in no CI job and no mise task, so it only executes when invoked by hand.
    evidence: |-
      Pre-existing: .github/workflows/ci.yml and mise validate:agent-hooks select test_attention*.py, test_asm.py, test_statekit.py and test_hotreload.py only. Wiring it in needs a skillex checkout (or SKILLEX_ALL_SKILLS) on the self-hosted runner.
    location: >-
      .github/workflows/ci.yml; mise.toml validate:agent-hooks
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

### 2026-12-04 — Review pass
Scope: the verification-repair diff since d772a70 (`services/agent-hooks/tests/test_sync_coexistence.py`). Deterministic verify failed at collection: the test located skillex at `parents[3]/skillex`, which is `~/code/skillex` only for the canonical checkout depth (`~/code/33GOD/bloodbank`), not this clone (`~/code/bloodbank-loop` → `~/skillex`). Story 1.1 code is unchanged since the previous pass.
- verdicts: 17 findings — high 0, medium 3, low 8, false 6, maybe-false 0
- findings:
  - `[low]` `[reject]` blind: import-time resolution affects the whole module — the module holds one test, and the resolver now raises instead of skipping, so nothing is silently skipped; a lazy fixture adds structure for no reachable harm.
  - `[medium]` `[patch]` blind: missing skillex now reads as a pass (SkipTest) — patched: the resolver raises `FileNotFoundError` naming every path tried; a missing master fails loudly as before.
  - `[low]` `[patch]` blind: wrong `SKILLEX_ALL_SKILLS` silently falls through to other candidates — patched: when set, the override is the only candidate (probed: `SKILLEX_ALL_SKILLS=/nope` → FileNotFoundError naming `/nope/...`).
  - `[low]` `[reject]` blind: fallback order untested, new env var undocumented — a test of a test helper; the docstring and error message name the variable.
  - `[low]` `[reject]` edge: `parents[3]` IndexError for a checkout under `/app` — no such checkout exists here; an IndexError is still a loud failure, and the fix is a new guard.
  - `[low]` `[patch]` edge: wrong override falls through — same group as the blind override finding; patched there.
  - `[low]` `[reject]` edge: partial skillex checkout passes the probe — the later read raises FileNotFoundError, which is loud and correct.
  - `[false]` `[reject]` edge: malformed master aborts collection — a loud failure on a corrupt input is correct behaviour, not a defect.
  - `[low]` `[reject]` edge: `Path.home()` RuntimeError without HOME — not met in any runner here; a loud error, and the fix is a new guard.
  - `[false]` `[reject]` edge: import-time SkipTest surfaces as an import error in some runners — the resolver no longer raises SkipTest; unittest's loader also converts it to a skip.
  - `[medium]` `[patch]` edge: green suite vacuous when skillex is missing — same group as the blind silent-skip finding; patched there.
  - `[medium]` `[patch]` verification-gap: coexistence test can silently skip and runs in no CI/mise path — skip half patched with the silent-skip group; the CI/mise wiring half is pre-existing (CI selects `test_attention*` etc. only) and recorded in `deferred`.
  - `[low]` `[reject]` verification-gap other: module-level skip is easy to overlook — moot after the patch (no skip path remains).
  - `[false]` `[reject]` intent: other Verification commands not evidenced — all four ran green after the patch (see Auto Run Result).
  - `[false]` `[reject]` intent: fail→skip behaviour change — the patch restored fail-loud; no skip remains.
  - `[false]` `[reject]` intent: hidden coupling to `~/code/skillex` — the spec's own Verification section names `~/code/skillex/all-skills/artifacts/scripts`; the override covers other layouts.
  - `[false]` `[reject]` intent: unrelated working-tree changes — the spec status/result edits are this workflow's bookkeeping and sprint-status.yaml is orchestrator-owned; neither touches `<intent-contract>`.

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

**Summary.** Story 1.1 itself (the `bloodbank.project.artifact.create` command/reply contract, the `artifact_service` basis on `project.artifact.published`, the shared AD-5 id formula with the share-token term, bb-emit derivation, fixtures, tests, docs and skillex `bus.py` lockstep) landed in 7f17350, 8dd4a0e and 1e0ca3d and is unchanged by this pass. This resume repaired deterministic verification: `tests/test_sync_coexistence.py` failed collection because it located skillex at `parents[3]/skillex`, which only resolves to `~/code/skillex` at the canonical checkout depth. In this clone it pointed at the nonexistent `~/skillex`. The intent contract is untouched.

**Files changed (this pass):**
- `services/agent-hooks/tests/test_sync_coexistence.py`: the project-notebook master is now resolved by `_resolve_project_notebook_master()`. `SKILLEX_ALL_SKILLS` wins when set and is the only candidate; otherwise it tries `parents[3]/skillex/all-skills`, then `~/code/skillex/all-skills`. A missing master raises `FileNotFoundError` naming every path tried, so it never becomes a silent skip. This works for every clone, worktree and the canonical checkout, not just this one.
- `_bmad-output/implementation-artifacts/spec-1-1-contract.md`: status, a review triage entry, one deferred item and this result.

**Review findings (this pass).** 17 findings: 0 high, 3 medium, 8 low, 6 false, 0 maybe-false.
- **Patched (2 entries):** silent skip on a missing skillex checkout (medium; 3 members), and a wrong `SKILLEX_ALL_SKILLS` falling through to other candidates (low; 2 members).
- **Deferred (1):** `test_sync_coexistence.py` runs in no CI job or mise task (pre-existing, medium).
- **Rejected (12):** every reason is in the Review Triage Log. The 6 false findings were disproved by the patch (no skip path remains), by the green runs of all four Verification commands, and by the spec's own `~/code/skillex` verification path. The 6 rejected low findings were new guards for layouts that don't occur here, or tests of a test helper.

**Follow-up review recommended: false.** This pass patched 1 medium entry and 1 low entry, with no high. The earlier pass's named risk still stands for the 2.x story, independent of this pass: when `publish.py` moves to the command path, its folder walk must not emit `./`-prefixed or trailing-`/` paths. That review should run its folder fixtures through `assert_contract`.

**Verification (after the patch, on this clone at d772a70 + working tree):**
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider --deselect tests/test_hub_migration.py::test_cli_discovery_works_with_user_service_path`: 469 passed, 1 deselected, 460 subtests passed. This is the command that failed before.
- `mise run smoketest:schemas`: exit 0, ending with agent-hooks-ssot PASS (76 bindings).
- `cd ~/code/skillex/all-skills/artifacts/scripts && BLOODBANK_REPO=<this clone> python3 -m pytest -q -p no:cacheprovider .`: 25 passed.
- `jq .data services/agent-hooks/tests/fixtures/project.artifact.create.command.inline.json | python3 cli/bb.py emit --check --type bloodbank.project.artifact.create`: PASS, `schema yes (core.validate.validate_envelope)`.
- Negative probe: `SKILLEX_ALL_SKILLS=/nope pytest tests/test_sync_coexistence.py` fails with `FileNotFoundError ... (tried: /nope/project-notebook/hooks/hooks.master.json)`.

**Residual risks:**
- The coexistence test still runs in no automated gate (deferred).
- The two medium deferrals from the first pass are unchanged: share-id migration for facts that are already published, and fact-to-command lineage tests.
