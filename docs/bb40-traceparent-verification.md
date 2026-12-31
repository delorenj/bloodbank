# BB-40 — omission of unproved trace context

## Checkpoint status — not accepted

The locally reviewed source candidate is `01f6d07d9910a6aecaa2e4b5bb3e9c7703a1833a`. Nothing has landed on main and BB-40 is not accepted. The first-candidate SPEC review failed ([record](bb40-spec-review.md)); the independent repair QUALITY review remains **changes requested**, with confirmed P1 ([record](bb40-quality-review.md)). There is no successful review of the repair. The separately owned 33GOD session-report correction remains pending with its PM.

## Outcome and boundary

The shared agent-hooks envelope builder now omits `traceparent` on every new
fact it builds. The argument remains accepted but is ignored for all values,
including valid inbound context: the builder cannot establish turn-scoped
propagation. This includes turn-enricher annotations. It does not change an
existing prepared envelope or incident replay bytes. The canonical schemas
keep `traceparent` optional and keep their historical shape-only pattern so
old zero-valued records remain readable; a pattern match is **not** proof of a
valid W3C trace. Trace-ID joins for the affected new events are unavailable
until real tracing exists. Correlation and causation are unchanged.

## Isolated verification

All commands ran from this Bloodbank worktree, with fake transport/extractors
and disposable state; none sent production events. The source-to-consumer
regression runs the real Claude publisher against an owned loopback fake NATS
server, feeds its captured event to the real turn-enricher handler, and checks
identity links and omission on both messages. The fake NATS PubAck is not a
production storage receipt. A separate replay test checks exact incident replay
bytes for absent, valid and legacy zero context; a prepared publisher retry
retains its historical zero field unchanged. Six inbound vectors cover absence,
valid value, malformed value, zero trace ID, zero span ID and both zero.

- `mise run smoketest:schemas` — exit 0; 263 schemas validated, 250 schema
  contract checks and 76 hook binding checks passed; includes other suites.
- `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s services/turn-enricher -p test_main.py -v` — exit 0, 31 tests.
- `BLOODBANK_ASM=false BB_HOOK_HUB=off PYTHONDONTWRITEBYTECODE=1 mise exec -- python3 -m pytest -q -p no:cacheprovider services/agent-hooks/tests/test_puback_bb39.py services/agent-hooks/tests/test_publish_replay_idempotent.py services/agent-hooks/tests/test_bb_emit_ack.py services/agent-hooks/tests/test_traceparent_removal.py services/agent-hooks/tests/test_conversation_signal_contract.py services/agent-hooks/tests/test_incident_contract.py services/agent-hooks/tests/test_hermes_adapter.py services/agent-hooks/tests/test_reply_text.py` — exit 0, 81 tests and 82 subtests, after the local repair.
- `BLOODBANK_ASM=false BB_HOOK_HUB=off PYTHONDONTWRITEBYTECODE=1 mise exec -- python3 -m pytest -q -p no:cacheprovider services/hook-hub/tests/test_bb39_matrix.py` — exit 0, 39 tests.
- The parent subsequently reran the schema smoke on final reviewed source `01f6d07d9910a6aecaa2e4b5bb3e9c7703a1833a`: exit 0; also reran the focused 81 tests / 82 subtests and turn-enricher 31 tests successfully. CI runs the new removal and isolated publisher/retry suites under unittest; checkout fetches history for the old-producer fixture.

## Legacy recovery hold

Independent SPEC and QUALITY both failed first candidate `3ed2a901b049b0d2fc8827eea043649270d3c5b5`: the external report gap below and a local ambiguous replay identity defect. An old pinned ledger with steps but no prepared envelope may have already sent a different body under that ID. The publisher now retains the original session bytes in a mode-0600 per-ID `publication-holds/<uuid>.json` before the single-slot ledger can advance, and reports `legacy_envelope_unknown` rather than reconstructing and sending that ID. A different new fact can proceed after retention; inability to persist the hold fails closed for that invocation. Complete prepared envelopes remain authoritative. The old-to-new test executes the actual base producer on loopback fake NATS, then explicitly removes its prepared envelope and published/post steps to model an older-format send-before-marker state; that state is synthetic, not a naturally observed crash. A second test advances a distinct event before the old retry and checks the retained bytes and refusal. Fake acknowledgments do not prove broker storage or deduplication.

**Operator recovery:** protect and retain the hold, original session state and any hub receipt/spool; these files can contain sensitive session data. Reconcile the original event ID against authoritative stored publication bytes and delivery evidence. Do not recreate a body from the placeholder or issue a new ID for the same fact. There is no automated release or restoration mechanism in this change: if original bytes cannot be established, keep the hold and escalate to the owner. Removing a hold without an approved reconciliation can re-enable a conflicting retry. Holds are local to the session state directory and do not recover older ledgers already overwritten before this code sees them; backup/retention and operational reconciliation remain necessary.

## Cross-owner gap — do not claim complete downstream removal

Read-only compatibility probe against the sibling Candystore's real `insert_event`
with a fake cursor found that missing traceparent is accepted: the SQL column
gets NULL and the raw JSON object retains absence. This does not prove a live
PostgreSQL deployment or byte-level JSONB preservation.

**Blocking scope gap:** `33god-platform/enricher/bb_envelope.py` independently
builds `bloodbank.agent.session.annotated` reports and replaces missing input
with an all-zero placeholder; it also copies any string of length 55, including
malformed context. An isolated import invoked the actual builder and observed
the placeholder for absent input. This sibling is read-only in BB-40 worker
scope, so no sibling code was changed. End-to-end removal from derived reports
is **not achieved**, and requires that owner's correction and its own review;
this candidate alone must not be represented as satisfying that AC. Other
unaffected producers such as n8n and heartbeat still contain placeholders.

## Confirmed local P1 and next correction

The repair did **not** close replay identity safety. The independent QUALITY reviewer and parent each reproduced a prior incomplete self-root session-start encountered first through a different hook: the hold fences the prior hub pin but not the already-issued self-root CloudEvent ID. A later session-start can reuse that ID with a different body. The old-to-new fixture used real producer entrypoints and a synthetic missing-prepared, send-before-marker state with loopback fake NATS; it does not prove actual broker persistence or historical corruption.

The reviewer's proposed **unimplemented** correction is to fence all identities the prior incomplete entry could have issued, including its potential self-root correlation ID derived from retained original session state and adapter, before allowing another hook to overwrite the ledger. If identity cannot be established soundly, fail closed for potentially colliding starts or the session until reconciliation. Preserve exact-pin holds and complete prepared-envelope retries; do not invent original bytes or a new ID. Add positive real-entrypoint regressions for old self-root A → unrelated B → same-correlation start C held, direct A retry held, a safely unrelated new fact permitted, complete prepared retries, fresh omission, and unknown identity fail-closed. See [QUALITY review](bb40-quality-review.md) for the detailed correction and evidence. Existing hub session serialization is assumed; concurrency and filesystem-failure proofs are not established.

## Resume commands

Only after a separately authorized correction, work from the isolated branch (do not reset or alter other worktrees). The prior probe is a **defect observation**, not a passing acceptance test; scratch files may be pruned, so recover or recreate it as a test fixture if absent. Run the newly added positive regressions and applicable focused gates on the new candidate, then obtain fresh independent SPEC and QUALITY reviews before any landing. Do not run production traffic or rewrite stored events.

```sh
cd /home/delorenj/code/33GOD/bloodbank/.worktrees/fix-bb40-omit-traceparent
git status --short --branch
git rev-parse HEAD
BLOODBANK_ASM=false BB_HOOK_HUB=off PYTHONDONTWRITEBYTECODE=1 mise exec -- python3 -m pytest -q -p no:cacheprovider services/agent-hooks/tests/test_puback_bb39.py services/agent-hooks/tests/test_publish_replay_idempotent.py services/agent-hooks/tests/test_bb_emit_ack.py services/agent-hooks/tests/test_traceparent_removal.py services/agent-hooks/tests/test_conversation_signal_contract.py services/agent-hooks/tests/test_incident_contract.py services/agent-hooks/tests/test_hermes_adapter.py services/agent-hooks/tests/test_reply_text.py
BLOODBANK_ASM=false BB_HOOK_HUB=off PYTHONDONTWRITEBYTECODE=1 mise exec -- python3 -m pytest -q -p no:cacheprovider services/hook-hub/tests/test_bb39_matrix.py
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s services/turn-enricher -p test_main.py -v
PYTHONDONTWRITEBYTECODE=1 mise run smoketest:schemas
```

The parent coordinates the separately owned 33GOD report gap; its owner ticket link will be added to the durable handback separately.
