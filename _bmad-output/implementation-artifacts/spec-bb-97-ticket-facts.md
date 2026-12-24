---
title: 'BB-97 ticket facts allocation'
type: 'feature'
created: '2026-12-24'
status: 'in-review'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: 'eab6a326176bcbdbd32ac3b142ed42dcc6f2e512'
context: []
---

<frozen-after-approval reason="accepted live scope">

## Intent

Register the six r3 ticket facts as one canonical wire contract for all I-19 producers and consumers. Do not create another authority or publisher.

## Boundaries & Constraints

Always preserve the r3 §4 field map, native activity actor identity, explicit parent presence, root-vector sides, binding intervals, CloudEvents base, BB-33 ownership and `crank.binding`. Never invent an estimate field, implement transactions, deploy, publish or release downstream holds. BB-101 owns both observation producers; BB-33 owns certified session identity, incarnation, turn sequence and submitted time.

## I/O & Edge-Case Matrix

| Scenario | Input | Expected |
| --- | --- | --- |
| Six facts | qualified and complete r3 data | pass schema and naming |
| Missing fields | remove a required property | fail schema |
| Native parent | absent assertion, removed parent, set parent | three distinct valid states; inconsistent states fail |
| Cut | V02 two-root vector or V26 subtree cut | complete, ordered, explicit sides; malformed vector fails |
| Binding | V15, V17, V18 intervals | preserve bounded/open interval and explicit nulls; invalid interval fails |
| Invalid identity | alias or malformed workspace/session identity | fail |
| Old name | session.ticket.bound | rejected, maps to ticket.binding.recorded |

</frozen-after-approval>

## Code Map

- `docs/event-naming.md` §6–7 and §11.1: vocabulary and routing; NATS subject is transport identity.
- `services/agent-hooks/core/validate.py`: `assert_type_shape` owns pair/action registration; `validate_envelope` uses local Draft 2020-12 registry. JSON Schema cannot compare dynamic sibling fields; schema validation supplements local cross-field checks.
- `schemas/_common/cloudevent_base.v1.json`: existing envelope. Reuse via allOf without changing base. `schemas/_common/types.v1.json` defines uuid and timestamp.
- `schemas/bloodbank/ticket/`: six new schemas; common ticket types may live in `_common`.
- `_bmad-output/planning-artifacts/i19-events-intake/contract-answer-r3.md`: field map, known estimate gap and producer ownership.

## Tasks & Acceptance

- [x] Add ticket domain and six exact entity/action pairs without invalidating crank binding.
- [x] Define six schemas with required fields, metadata and qualified identities.
- [x] Validate cross-field identity, ordering, root vectors and half-open binding intervals without claiming authority state.
- [x] Run focused positive/negative tests and `mise run smoketest:schemas`.
- [ ] Parent independently reviews exact repaired candidate.

**Acceptance Criteria:** Given a valid r3 fact, schema validation passes; given missing/malformed fields or contradictory local relationships, it fails. Given a coherent root vector or explicit parent presence, the schema preserves it without inferring provider evidence or state.

## Implementation Notes

Scope and acceptance are operator-directed; the worker does not launch a second reviewer. The caller handles review and landing.

## Spec Change Log

## Review Triage Log

## Verification

Run the focused tests and schema smoke gate, reporting exact exits and limitations. Independent spec and quality review and source landing remain pending.

### Worker evidence

- `mise run bmad:preflight-strict-clean -- --repo "$PWD"`: exit 0 at baseline; branch and origin/main both `eab6a326176bcbdbd32ac3b142ed42dcc6f2e512`.
- `env -u PYTHONPATH mise run smoketest:ticket-i19-contracts`: exit 0, six test methods.
- `mise run smoketest:schemas`: exit 124 after 600s: inherited PYTHONPATH makes `python3 -S` import jsonschema and the existing BB-87 missing-dependency probe recurses.
- `env -u PYTHONPATH mise run smoketest:schemas`: exit 1 after passing schema validation (248 schemas, eight guard tests), ticket tests, naming and other gates through project contracts. Existing artifact-sidecar `RendererTests.test_interpreter_without_nats_fails_loudly` fails: it assumes `/usr/bin/python3` cannot import nats, but this host's interpreter imports nats from its user site. 475/476 artifact tests passed. No test was skipped or modified.
- `env -u PYTHONPATH mise run smoketest:llm-contracts && env -u PYTHONPATH mise run smoketest:watch-contracts && env -u PYTHONPATH mise run smoketest:plane-binding && env -u PYTHONPATH mise run smoketest:agent-hooks-ssot`: exit 0; remaining stages after the failure were run explicitly.
- Candidate is for independent spec/quality review, not a claim that the full required gate or runtime integration passed. Estimate payload remains unspecified in r3; no field invented. Maintain BB-44/PX-30/PX-36/CANDYS-76 and BB-33 prerequisites. Parent must release BB-101..107 only after landing and only from this prerequisite.

### Review repair and isolated verification

- Reproduced the review's bad late-repair and inherited-parent acceptance, text-actor rejection, duplicate sequence acceptance and colon-ID rejection at the real CLI. Restrict V17 to `[1,2)`, validate parent identity syntax, preserve colon-bearing native IDs, reject duplicate cut sequences and full-string-invalid qualified IDs, and scope optional cross-family checks to the owning entity.
- Krebs `lineage/mutate.mjs` actually emits `history.actor` as principal text, and omits row workspace in its outbox payload because the cut carries it. Accept text and structured actor, and validate row workspace if present; this does not certify the source. V26 tests include a reparent and two descendant root moves.
- Isolated test environment: scratch `bb97-test-venv`, Python 3.14.4, `jsonschema[format]`, `nats-py`, and `PyYAML`. Under `PYTHONNOUSERSITE=1`, `/usr/bin/python3` has no `nats`; `MISE_PYTHON_VERSION=system` and venv-first PATH make mise use venv Python (confirmed via `mise exec`). No global package was changed.
- `env -u PYTHONPATH PYTHONNOUSERSITE=1 MISE_PYTHON_VERSION=system PATH="$VENV/bin:$PATH" mise run smoketest:ticket-i19-contracts`: exit 0 (11 tests), where `VENV=/home/delorenj/.hermes/profiles/bloodbank-pm/cache/scratch/bb97-test-venv`.
- Same environment, `mise run smoketest:schemas`: first exit 1 at `plane-binding` because PyYAML was missing, after 476 artifact tests passed. Installed PyYAML in that venv and reran the full unmodified chain: exit 0, including 248 schemas, 12 focused tests, 237 consistency checks, 73 naming checks, 476 artifact tests, and 76 hook bindings.
- Parent independent re-review and landing remain pending. Tests are wire fixtures, not proof of authority state, certification, native fencing or live delivery.

### Incarnation end-guard review repair

- Independent quality re-review of `37042e316992c98ee72dea78365c51fea7a4570f` found the `$`-anchored session incarnation accepted a final newline. The real CLI regression initially exited 1 with both `uncertified\n` and `12:start\n` incorrectly accepted; valid controls passed. Replace the anchor with the same true-end assertion used for qualified identities.
- Audited BB-97's other introduced patterns: ticket/workspace identities already use true-end assertions; inherited parent binding uses `re.fullmatch`; ordering-key patterns deliberately check prefixes and local relationship validation compares complete keys. The shared nonblank text pattern is not intended as a full identity regex; global common types are unchanged.
- In the same isolated venv/environment recorded above, `mise run smoketest:ticket-i19-contracts`: exit 0, 13 tests. `mise run smoketest:schemas`: exit 0, 248 schemas, 13 focused tests, 237 consistency checks, 73 naming checks, 476 artifact tests and 76 hook bindings. Parent independent re-review remains pending.
