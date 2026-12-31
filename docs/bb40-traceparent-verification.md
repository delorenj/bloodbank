# BB-40 — omission of unproved trace context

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
- The schema smoke above was rerun on the repair worktree and exited 0; the repair subsequently changed publisher/session code and tests, not schema files. CI runs the new removal and isolated publisher/retry suites under unittest; checkout fetches history for the old-producer fixture.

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

Independent SPEC and QUALITY review of this repair commit remain outstanding. A worker review identified a limit: if an earlier self-rooted event's incomplete ledger is first encountered during a *different* hook, the ledger records only the hub pin, not the original adapter-chosen envelope ID; the hold can protect the pin but cannot establish the other ID without additional evidence. Operators must preserve the associated spool and reconcile that uncertainty. The local files also rely on the existing hub per-session serialization; no concurrent-writer or filesystem-failure injection proof was added.
