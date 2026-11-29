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

## Review and landing

This is an unpushed candidate for independent SPEC and QUALITY review before parent-managed integration. The shared primary worktree and every other worktree remain untouched. Parent owns ticket lifecycle and downstream owner adoption gate.
