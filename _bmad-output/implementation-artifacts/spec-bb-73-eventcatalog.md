---
title: 'BB-73: Inventory-driven EventCatalog'
type: feature
created: '2026-12-27'
status: done
route: dispatch
baseline_commit: 31e747782efe32d81c45c056f39e8a0ce8c8c4a6
review_loop_iteration: 1
context:
  - '{project-root}/docs/event-naming.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** EventCatalog has no generated content and points to an unauthorized image; GIB cannot establish external registration.

**Approach:** Fix GIB discovery for every declared external inventory, one abstraction level up, by consuming Bloodbank's schemas and a configured inventory list into genuine EventCatalog resources. Independently compare actual artifacts to the input before building and serving them.

## Boundaries & Constraints

**Always:** Bloodbank owns generation and consumer wiring. Each external repo owns its inventory and schemas. Preserve exact input bytes, revisions, kind, type and declared schema references; preserve unversioned GIB commands as such. Capture input hashes, including dirty input state, and make the output revision-addressable. Use deterministic output, and verify all referenced schema targets. Build or render with real EventCatalog; distinguish source, rendered output and deployed runtime.

**Never:** Modify external repos or primary worktree, claim an artifact is deployed merely because generated, invent semantic schema revisions, disable hooks, push or land before independent review, or change gameplay, mobile, telemetry or schedules.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|---------------|----------------------------|----------------|
| Repeat | unchanged local and external sources | byte-identical generated resources and revision | fail if unequal |
| Missing input | declared inventory or schema absent | no successful generation | actionable error |
| Missing pair | generated EventCatalog page removed | actual-artifact check fails | identify missing pair |
| Missing revision | declared schemaref removed from page | actual-artifact check fails | identify missing ref |
| Broken target | generated schema or dependency deleted or changed | actual-artifact check fails | identify target |
| No declared schema revision | GIB command has empty schemarefs | page includes schema but claims no wire revision | do not invent one |
| Dirty external input | working tree has changes | hash exact consumed bytes and record source HEAD | never modify external repo |

</frozen-after-approval>

## Code Map

- `schemas/bloodbank/` -- canonical local JSON Schemas. `properties.type.const` and `properties.kind` drive classification; four kinds list command and reply together. Some omit explicit schemaref.
- `ops/smoketest/smoketest-schema-contract-consistency.sh` -- existing schema reader and contract gate.
- `compose/eventcatalog/README.md`, `compose/docker-compose.yml`, `compose/README.md`, `README.md` -- conflicting ownership and unusable image/mount. EventCatalog upstream supports generating a static `dist` via `eventcatalog build`; serve the rendered output, not uncompiled input.
- External `green-in-between/server/schemas/gib/catalog.json` -- owner-declared type, kind, schemarefs and schema path (paths relative to `server/`); v1/v2 may be definitions in one file; commands intentionally lack schemarefs. `server/tests/event_catalog.rs` checks input but not publication.
- `.gitignore`, `mise.toml` -- generated output ignored; add reproducible task entry points.

## Tasks & Acceptance

**Execution:**
- [x] `compose/eventcatalog/` -- add inventory declarations, deterministic generator, artifact validation, real EventCatalog build configuration and operator instructions.
- [x] `compose/docker-compose.yml`, `README.md`, `compose/README.md` -- wire a supported rendered consumer and correct ownership.
- [x] `mise.toml`, `.gitignore` -- expose generation/check/build tasks and exclude generated output.
- [x] `compose/eventcatalog/test_catalog.py` -- exercise deterministic generation and negative actual-artifact tamper cases.
- [x] `_bmad-output/implementation-artifacts/` -- retain this spec and exact execution evidence.

**Acceptance Criteria:**
- Given clean checkout and documented external prerequisites, when the generation task runs twice, then resources are byte-identical and events, commands, services and domains are present.
- Given current inputs, when actual generated pages are compared, then every Bloodbank schema type and exactly the external inventory's kind/type set and every declared schemaref and target match, without count constants.
- Given a missing pair, revision or schema target in the generated artifact, when checked, then validation fails.
- Given generated resources, when built and served by the configured actual EventCatalog consumer, then pages and schema references are accessible and evidence records the artifact revision, location and source provenance; runtime deployment remains a separate post-review gate.
- Given operators read root and compose docs, when they follow the recipe, then the generator and schema ownership are consistent.

## Implementation Notes

Historical pre-implementation investigation (superseded by execution evidence below): baseline was clean at the stated commit. GIB input was at `/home/delorenj/code/green-in-between`, HEAD `18a13664e0f5bd945e5cc23988f6abe1ad428d72`; its schema tree had no `git status --short` changes when inspected, while unrelated work is dirty. Inventory SHA-256 `5b5f7bd400b45c109fa05393da4ca4e8e0974ab0360e5e1cf2e902579cd49ca4`; 32 distinct pairs (23 event, 9 command), 25 declared refs, all 32 row target files existed. These numbers are evidence, not acceptance constants; subsequent artifact verification is recorded in the execution evidence.

Current image `quay.io/eventcatalog/eventcatalog:2.11.1` was absent locally, and `docker pull` returned unauthorized. Upstream `@eventcatalog/core@2.11.1` installed successfully and a single fabricated probe (not GIB source or delivery) built and served through its actual static output; crucially this release maps `index.md`, while `index.mdx` silently produced no event page. With `index.md`, `/docs/events/gib.game.session.opened/1.0.0/` and `/generated/events/gib.game.session.opened/schema.json` both returned 200 from isolated Python static server; the schema was a minimal probe, not the GIB schema. Source of the mapping: `scripts/map-catalog-to-astro.js` in the npm package. EventCatalog `version` is required documentation metadata; it must not be presented as a schema revision where none is declared. At that investigation checkpoint full inventory rendering and packaging remained unimplemented; the subsequent actual build is documented in the execution evidence. Live deployment remains pending.

`mise run smoketest:schemas` exited 1 in an unrelated pre-existing `services/artifact-sidecar/test_sidecar.py::RendererTests.test_interpreter_without_nats_fails_loudly`: expected nonzero return, got 0 (476 tests run). `docker compose -f compose/docker-compose.yml config --quiet` exited 0 on unchanged baseline. No hooks disabled, no live containers changed, no push, no board writes.

## Spec Change Log

Source implementation and independent review are complete: SPEC PASS and QUALITY PASS for `5afa7a4dde7e0c2f81756d7263cdf61250984c25`. Results and deployment boundary are recorded in `bb-73-execution.md`; live rollout remains a parent-owned gate.

## Review Triage Log

- Accepted: rendered validation must parse the real Download schema anchor and require its expected href, not merely validate an independently located file. Added CLI tamper coverage against a private copy of an actual build, including changed href, removed href and missing anchor.
- Accepted: resolve Git's common directory absolutely for normal checkouts invoked from another cwd; added an isolated normal-checkout CLI regression without `GIB_REPO`.
- Accepted: correct Apicurio README schema ownership and distinguish the separately tracked registry sync pipeline.

## Verification

- Focused tests, deterministic comparison, tamper vectors and actual EventCatalog render/serve checks.
- `mise run smoketest:schemas` and `docker compose -f compose/docker-compose.yml config`.
