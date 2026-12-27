---
title: 'BB-114 Candybar lifecycle origin project'
type: 'feature'
created: '2026-12-27'
status: 'done'
route: 'dispatch'
baseline_commit: 'b5900493ce42fafcdafaa4280a71079e89782a92'
review_loop_iteration: 0
context: ['docs/event-naming.md']
---

<frozen-after-approval reason="requested scope; unattended implementation authorized">

## Intent

Fix origin attribution for project-bound Candybar jobs; cover all three invocation lifecycle facts, the immediately neighbouring level (belsky-doctrine). Add the optional canonical PJangler project ID to their existing closed payload schemas without activating a producer.

## Boundaries & Constraints

**Always:** Preserve existing envelope and payload requirements, type, subject, version-1 handles and closed payloads. The field is a nonempty string, optional and never null. Omission means unknown or legacy, not explicit global. Candybar must validate exactly one explicit registered `project:<id>` tag against PJangler and durably snapshot known or unknown once per invocation before emission; string shape alone does not prove membership. Coordinate Candybar typed models and schema copies before emission.

**Never:** Infer origin from target, cwd, job name, steward, or alias; mutate Candybar, scheduler, registration, ticks, runtime, historical rows or unrelated contracts. No activation or I-19 dependency.

## I/O & Edge-Case Matrix

| Scenario | Input | Expected |
|---|---|---|
| Legacy | Full valid old envelope without project | Accepted unchanged |
| Known | Full envelope with canonical ID | Accepted |
| Invalid | null, empty, boolean, number, list, object | Rejected for each type |
| Closed | Unrelated extra property | Rejected for each type |
| Required | Remove any required data field | Rejected for each type |

</frozen-after-approval>

## Code Map

- `schemas/bloodbank/cron/candybar.{invoked,completed,failed}.json`: full CloudEvents schemas; each has closed data and revision-1 constants. Extend only their data properties.
- `schemas/_common/cloudevent_base.v1.json`, `schemas/_common/types.v1.json`: existing envelope and reference targets, unchanged.
- `services/agent-hooks/core/validate.py`: real schema validator and subject helper, unchanged.
- `docs/event-naming.md` §§3.1, 12–13: stable address, additive schema policy and separate revision axis.
- Candybar pinned plan `f525182` specifies exactly one registered tag, no fallback and producer-owned durable snapshot.

## Tasks & Acceptance

**Execution:**
- [x] `schemas/bloodbank/cron/candybar.{invoked,completed,failed}.json` -- add optional nonempty project description and preserve other schema fields.
- [x] `services/agent-hooks/tests/test_candybar_origin_project.py` -- test real full envelopes and every matrix case across all three schemas, plus stable constants and required fields.
- [x] `docs/event-naming.md` -- state precise provenance and producer handoff without implying activation.
- [x] Run focused compatibility tests and `mise run smoketest:schemas`; record actual outcomes here.

**Acceptance Criteria:**
- Given an existing v1 envelope, when validated without `data.project`, then it remains valid with the same type, subject and revision.
- Given each lifecycle fact, when a canonical ID is present, then validation accepts it; missing required fields, invalid project types, empty project, and unrelated extras fail.
- Given a plausible string alone, when considering provenance, then the contract requires PJangler registry validation and does not claim JSON Schema proves it.
- Given this source change alone, when considering emission, then Candybar model/copy alignment and its durable known/unknown snapshot remain prerequisites and no activation is claimed.

## Implementation Notes

- Each closed payload now declares the same optional nonempty `project` string. Other schema semantics, constants and required fields remain unchanged. Tests use full synthetic legacy-shaped envelopes and a registered canonical example; they do not establish live producer or registry behavior.
- `python3 -m unittest discover -s services/agent-hooks/tests -p 'test_candybar_origin_project.py' -v`: exit 0, four tests; every matrix row ran across all three actions.
- `mise run smoketest:schemas`: exit 1 on unrelated `test_interpreter_without_nats_fails_loudly`: `/usr/bin/python3` unexpectedly imports user-site nats. With `PYTHONNOUSERSITE=1` alone the mise Python lacks nats (exit 1); isolated environment initially also lacked PyYAML (exit 1).
- `source "$TMPDIR/bb114-schema-venv/bin/activate" && export PYTHONNOUSERSITE=1 MISE_DISABLE_TOOLS=python && mise run smoketest:schemas`: exit 0 after installing `nats-py`, `jsonschema[format]`, and `pyyaml` into scratch venv. Complete log: runtime terminal output `out-1798396218-4946-b950.log`.
- Parent owns independent spec and quality review, landing and Candybar coordination. No activation was performed.

## Spec Change Log

## Review Triage Log

- Blind review: **medium / patch** — focused compatibility tests were not selected by CI patterns or `smoketest:schemas`. Added the exact focused task and chained it into the schema gate.
- Verification-gap review: **medium / patch** — independently identified the same gate-selection gap; resolved by the same task wiring.
- Parent reports independent spec review **PASS** and quality review **PASS** on implementation commit `8ad4a53628a3140ec49a18a9dd2378a4b6eb1e04`; quality found no additional issues. Parent reports focused and full schema-gate checks exited 0 in an isolated environment. Parent will review and gate this wiring delta separately.
- Final independent follow-up reviewed `333b26b2ef6c8ffc7eafff34fbfc87da84752b6c`: **SPEC PASS, QUALITY PASS**, focused task exit 0; gate-selection findings resolved. Parent classified the two findings medium/patch (the verification-gap reviewer proposed nonblocking defer); no source contract defects remained. Only this completion metadata follows that exact reviewed source. Ordinary authorized landing and Candybar source-readiness callback follow; no activation is claimed.

## Verification

- `python3 -m unittest discover -s services/agent-hooks/tests -p 'test_candybar_origin_project.py' -v`
- `mise run smoketest:schemas`
