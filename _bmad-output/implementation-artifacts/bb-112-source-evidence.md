# BB-112 source candidate evidence

Base: `bfbf1c81cd42b39712b02531290c5855de736619`, branch `feat-bb112-value-report`. Strict-clean preflight passed before the initial edits and before the repair. This is source-only, not activation or integration proof.

## Repair and checks

- The independent SPEC and QUALITY reviews of `967ddac8e70914c93faf369d88e389120a29c606` requested changes. The repair adds a qualified Plane completion carrier with opaque activity ID, local root/workspace and self-link checks, bounded UTC microsecond precision, a pinned rubric, conditional citations and structured spend coverage. The cited PX-59 planning source does not establish a delivered result shape or completion truth.
- `PYTHONNOUSERSITE=1 MISE_PYTHON_VERSION=path:$TMPDIR/bb112-isolated UV_PROJECT_ENVIRONMENT=$TMPDIR/bb112-isolated UV_CACHE_DIR=$TMPDIR/bb112-uv-cache BLOODBANK_SCHEMAS_DIR=$PWD/schemas mise run smoketest:schemas`: **passed**, exit 0. The scratch virtualenv had Python 3.14.4, jsonschema 4.26.0, nats-py 2.17.0 and PyYAML 6.0.5; user-site isolation prevented the unrelated `/usr/bin/python3` NATS assumption from seeing user packages. The chain validated 249 schemas, ran 22 focused ticket tests, checked 238 schema types and completed all downstream tasks including 476 artifact-contract tests and agent-hooks SSOT. Full log is local scratch `bb112-final-schema-gate.log`.
- Focused tests exercise `validate_envelope` with positive and negative schema/cross-field inputs; `assert_contract` is only a naming/base check. The offline model covers ordered/pending/unknown heads, duplicates and byte conflict, simulated lost-ack/readback uncertainty, reopen/missing history and value/noninterference expectations. It is not producer or consumer code and cannot prove deployment, persistence, retries, source evidence, deadline visibility or projection. Epoch continuity recovery remains an owner disposition, not an invented implementation.
- `git diff --check` passed and the six settled BB-97 ticket schemas have no changes relative to the base.

## Second fixture repair

Independent SPEC and QUALITY re-reviews of `5aee8719cf3f7a01d102c6ff38e9af1fa073284c` both requested changes: the offline head model verified regressed or shifted occurrence histories, and the receipt model ignored a successful strict PubAck. The fixture now checks the report/occurrence association, immutable completion times and occurrence succession, and separately models broker acceptance, source-qualified committed readback and current visibility. Adversarial individually schema-valid histories and positive correction/reopen controls exercise those expectations; they do not test actual producer or projection behavior.

- Focused `test_ticket*.py` discovery with isolated Python and `PYTHONNOUSERSITE=1`: **23 tests passed** (13 BB-97 and 10 BB-112).
- The same isolated `mise run smoketest:schemas` environment described above, with `PYTHONDONTWRITEBYTECODE=1` and inherited `PYTHONPATH` removed: **passed**, exit 0. Captured output: local scratch `bb112-second-repair-schema-gate.log`.
- Independent SPEC review passed exact `9675ccaebbd8e5d1f22929ef59be2d4815cad360`; independent QUALITY review blocked it on the separate supersession defect below. The parent reports an independently passing full schema gate on that exact SHA. These results do not automatically apply to a later commit.

## Supersession fixture repair

The offline head oracle now requires each disposition to supersede the immediately preceding disposition for its own report, or null for that report's first disposition. Individually schema-valid fixtures cover an unrelated supersession, a second first disposition, cross-occurrence supersession on reopening and an older superseded revision; all retain history and return unknown. Valid correction and reopen controls remain verified. No runtime producer or consumer was changed.

- Isolated `test_ticket*.py` discovery with `PYTHONNOUSERSITE=1`: **24 tests passed** (13 BB-97 and 11 BB-112).
- Independent SPEC and QUALITY reviewers both passed exact source candidate `56418b59f22143219e174b744ec8ea95ee742a1d`. Each ran all 24 focused tests and adversarial supersession probes, verified the earlier blockers remained fixed, and reported no remaining blocking findings. Neither reviewer claims live producer/projection proof. The parent's full schema gate passed `9675ccaebbd8e5d1f22929ef59be2d4815cad360`; the only subsequent behavioral delta is the reviewed offline supersession fixture. The final integrated full gate is run before publication.

## Acceptance mapping

1. The allocation and canonical schema pin the exact type, subject, revision, CloudEvents base, qualified completion carrier, root evidence and immutable rubric. Unrelated reporting and effort-annotation schemas are unchanged.
2. Actual validator probes cover distinct graded/missing/abstained states, strict integer grades, null-grade gaps, exact original 24-hour deadlines and local identity relationships; offline vectors preserve completion/reopen history and unknown eligibility/order.
3. The committed allocation pins stable identity and retained-byte equality, append-only revisions, current selection and uncertain publication; offline vectors exercise stale/equal/conflicting revisions, gaps/forks/epochs, same-event retry and separate broker/projection receipts.
4. The additive registration/schema/checks follow landed BB-97. The allocation records Grolf and CANDYS-97 mappings and clause-specific compatibility limits, including newest missing/abstained operator-only value and exact-byte conflict semantics. Their runtime implementation gaps are not reverse dependencies.
5. Focused tests and independent reviews pass; the final integrated full schema gate and fetched origin/main ancestry are publication prerequisites. Source delivery does not establish production or live projection.

The earlier nonisolated full-gate attempt failed on the host's user-site NATS import; the successful isolated run supersedes that environment failure. Landing remains outstanding. Producer 33GOD-209, PX-59 and CANDYS-97 implementation obligations and all named holds remain unchanged.
