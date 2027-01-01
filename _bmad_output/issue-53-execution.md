# BB-53 — finite emitter source contracts

Issue: https://plane.delo.sh/33god/browse/BB-53/

## Candidate scope and acceptance

- **AC1:** 29 explicit canonical four-token types and five-token subjects, with 28 events and one audio start command. `sdk/bb53/inventory.json` records observed/requested spellings, meaning, kind, schema revision/hash and Python/TypeScript export; `docs/event-naming.md` and `core/validate.py` register them. Existing audio exhaustion, artifact creation and multiplexer failure are not aliases. `ops/fixtures/bb53-envelopes.json` and `bb53-invalid.json` cover all 29 (116 negative envelopes); independent schema and naming checks exercise them. `docs/contracts/bb-53-emitters.md` explains each source-family mapping.
- **AC2:** **Pending downstream adoption and observation, not an offline pass.** No active-producer observation window, deployed owner revisions or `waybill audit` invocation/output exist in this source-only turn. Owner gate in `docs/contracts/bb-53-emitters.md` requires actual source activity, deduplicated observations, legacy-name drift and archive/transport evidence per producer. An idle/unadopted owner remains pending. No event publication or deployment was performed.
- **AC3:** The service failure schema and `core/service_observation.py` require evidence-scoped result/exit/NRestarts fields, explicit unknowns, declared failed-execution versus terminal-notification basis, 1–100 distinct source observations, positive half-open windows <=300 seconds, disjoint immediate/summary membership and <=5 redacted context lines (<=200 chars). Fixture A/B/C plus replayed A counts three, not four.
- **AC4:** The OOM schema distinguishes confirmed kernel victim kills from confirmed oomd cgroup actions; unknown unit/cgroup/PID/RSS remain unknown. Pressure or attempt alone is excluded; journal prose and multiple victims/log lines do not inflate a cgroup kill.
- **AC5:** Deterministic source-observation/batch IDs, saved immutable retry bytes, durable cursor/membership obligations, host-boot partitioning, late records and explicit gaps are specified and fixture-tested. Horizon 86400s, dedup retention 604800s. Source-only fixtures do not claim a running durable publisher.
- **AC6:** Offline SQLite audit consumer `sdk/bb53/examples/audit_consumer.py` imports generated models and exact constants, persists batch/observation membership, and tests OOM + OnFailure as separate rows (1 each) and one incident only with shared source evidence. Timestamp-only association is rejected. TypeScript audit consumer is statically checked.
- **AC7:** `tools/contracts/generate_bb53.py` uses pinned datamodel-code-generator 0.35.0 and json-schema-to-typescript 15.0.4 from canonical schemas; no Holyfields generator or package publication. A drift check and one-to-one inventory/schema/export/fixture checks run offline; `mise run contracts:bb53-check` and the `bb53-contracts` CI job cover import/fixture/type checks. Existing schema regressions were run unchanged.

## Repairs for independent re-review

Candidate `58456b72edafda88ff55b8bb4f377a7542ebdf81` received REQUEST_CHANGES from both independent gates; this revision does not imply either gate is now approved.

- **AC1/7:** ASM `from_state` admits the real `none` cold-start sentinel, never as a destination. Actual Lua edges and self/no-op cases are exercised without changing the arbiter or BB-51. All 12 audio schemas now reflect read-only Wax call sites: attempt/pass fields, registration versus item-state file events, capture fields and machine status; no invented hashes/session/task IDs. Per-row schema-derived adoption metadata explicitly requires sanitized producer/envelope changes, especially removal of argv plus coordinated local pass resolution for the command consumer.
- **AC3/4:** Failure scope stays user-manager-only; OOM permits system/user/null with honest nullable UID/attribution. Field-aware unit checks preserve template and escaped names.
- **AC5:** Every open monitoring string is checked by field, blocking embedded private paths before SQLite persistence; the sole slash exception is restricted cgroup attribution. UUID/UID identity equivalents normalize before hashing, while noncanonical wire encodings are rejected. Monitoring time precision is normative at microseconds, not silently truncated.
- **AC6:** SQLite preserves the source partition and groups evidence only within host/boot/manager/UID. Same-partition positive association, different-host/boot/UID/manager collisions, replay and injected transaction failure are tested.
- **AC2 remains pending:** owner adoption, live source activity, deployed revisions, observation window and actual waybill/archive results are still absent; no overall ticket pass or closure is asserted.

## Verification evidence

Run from isolated `feat/bb53-emitter-contracts` worktree after `mise run validate:schemas`, without modifying the shared primary checkout. Original candidate verification remains in `/home/delorenj/.hermes/profiles/bloodbank-pm/cache/scratch/bb53-delivery/verification.json`. Repair verification (2026-11-29 02:04 UTC): **20/20 commands exited 0**; exact commands, timestamps, exit codes and logs are in `bb53-delivery/repair-verification-20261129T020418Z/verification.json` under that same active-profile scratch root.

- Required unchanged gates: 266 schema files/IDs; schema-contract consistency **259 pass / 0 fail**; naming **73/73**.
- BB-53: **27/27 tests** on host Python 3.14 and scratch Python 3.12 (Pydantic 2.14.1 / jsonschema 4.26.0). Includes all 29 exports, 116 invalid envelopes, 13 source-shaped Wax variants, actual Lua cold-start/normal/no-op edges, canonical identity/restarted audit, private-path rejection, template-unit attribution, incident partition collisions and transactional rollback.
- Pinned Python/TS SDK regeneration and byte-for-byte drift checks, Python compilation/import fixtures, strict TypeScript and `mise run contracts:bb53-check` exited 0. Config parses; remote CI has **not** run for this candidate. CI now provisions the disposable Redis executable prerequisite.
- Existing memo/invocation validator **18 tests**, maintenance/reporting **16**, multiplexer **13**, project **22**, and read-only CLI **3** passed. Byte comparisons against base `31acb6f3395018aa04eede0ee94fb85e1cede324` prove **all 237 pre-existing schemas unchanged**, including shared bases. The sanitized audio rule is limited to the 12 new contracts; existing `audio.file.received` keeps its path-bearing payload.
- The first repair verification caught an incorrect test expectation: `gone` deletes the arbiter row, so repeating it is another `none -> gone` observation, not a self-edge. Corrected the test to repeat `prompt` while working; no arbiter source changed. The failed logs remain in `bb53-delivery/repair-verification/`; the dated run above is the successful rerun.

No broker, registry upload, package publication, existing service restart, live waybill run or board write was done. Only disposable private UNIX-socket Redis children (TCP disabled) and scratch SQLite databases were exercised.

## Compound credential repair (2026-11-29, final)

Independent QUALITY re-review of `5c4444aa5562de430b2b048b6f53b8dfc62d3b1f` (`bb53-delivery/quality-review-final/report.md`) confirmed all four prior repairs but returned REQUEST_CHANGES on one remaining P1: `_CREDENTIAL` relied on `\b`, and because `_` is a word character, compound assignments such as `access_token=...`, `refresh_token=...`, `client_secret=...` and `AWS_SECRET_ACCESS_KEY=...` passed canonical validation and persisted in restarted SQLite audit storage.

Narrow fix, two owned files only:

- `services/agent-hooks/core/service_observation.py`: `_CREDENTIAL` now uses an identifier-boundary lookbehind `(?<![A-Za-z0-9])` plus an optional compound suffix `(?:[_-][A-Za-z0-9_-]*)?` before the `=`/`:` delimiter, and `api[_-]*key` admits hyphenated/concatenated forms. No classifier broadening; this is still the fixed assignment-key detector. Wax `audio.*` projections consume the same shared `assert_safe_token`, so one change covers both call sites.
- `ops/smoketest/smoketest-bb53-contracts.py`: +4 tests (~97 lines). Component/position matrix of synthetic compound keys (`token`/`secret`/`password`/`passwd`/`apikey`/`api_key`/`api-key`, `_`/`-` separators, prefix/suffix positions, both `=` and `:`) must fail `assert_safe_token`; schema-valid compound markers in monitoring cursor/result fields and Wax `reason_code`/`cause_code` must fail real `validate_envelope`/`AuditFixture.accept` with zero persisted batches after close/restart; legitimate tokens (`access_token`, `client_secret`, `refresh-token` bare, `tokenizer=done`, `secretary=ready`, `passwordless=enabled`, `api_keyboard=ready`, journal cursor, template/escaped units including `app@access_token.service`) must still validate, persist and dedup after restart. All values are invented synthetic strings.

Verification (scratch `bb53-delivery/final-credential-repair/`, exit codes + logs; venv Python 3.12.10, Pydantic 2.14.1, jsonschema 4.26.0, `PYTHONPATH` cleared, bytecode disabled):

- `ops/smoketest/smoketest-bb53-contracts.py`: **31/31 pass** (includes real Lua ASM edges on a disposable UNIX-socket Redis; no skips).
- Unchanged required gates: `mise run validate:schemas` exit 0, `smoketest:schema-contract-consistency` exit 0, `smoketest:bloodbank-naming` exit 0.
- `tools/contracts/generate_bb53.py --check` exit 0 (29 contracts, drift pass); strict offline `tsc --noEmit --strict` on `sdk/bb53/{types,index,examples/audit-consumer}.ts` exit 0 (Node 26.5.0).
- Regressions: validator `test_validate*` 18, maintenance-reporting, system-multiplexer, project suites all exit 0. `git diff --check` clean; worktree contains only the two owned source edits plus this artifact. No schema bytes changed.

## Review and landing

This is an unpushed candidate for independent SPEC and QUALITY review before parent-managed integration. The shared primary worktree and every other worktree remain untouched. Parent owns ticket lifecycle and downstream owner adoption gate.

## Landing (2027-01-01)

Merged into `main` after two months of other work, with these changes to the reviewed candidate:

- `project.artifact.published` left the inventory (29 to 28). Artifact-service landed its own contract for that type and emits it; that contract stays.
- `attention` and `state` are also registered for `lifecycle` and `ticket`, which `main` added in the meantime.
- `system.event.dead_lettered`: `original_event_id` and `original_type` may be null, and `original_producer`, `original_subject` and `error` were added, because Candystore (CANDYS-79) dead-letters messages that have no id or type.
- AC2 (a live audit after the producers adopt the contracts) belongs to the downstream I-10.2 gate. Wax and the memory analyzer already emit 12 of these types in their older, looser shape and do not match these schemas yet. Nothing refuses them: both publish without the validator.
