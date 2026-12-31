# Command staleness: the contract every `BLOODBANK_COMMANDS` consumer follows

Decision record for AD-9 (artifact-service spine) and DW-57. Machine-readable twin: the `staleness`
table in `compose/nats/streams.json` (`BLOODBANK_COMMANDS.retention_audit`), which
`ops/live/command-stream-report.py --strict` checks against the live durables.

## The rule

`BLOODBANK_COMMANDS.max_age` (7 d) is the **outage window**: how long a command may wait in the stream
for a consumer that is down. It is **not** the age limit for acting on a command. Every consumer that
acts on a command declares its own staleness bound and, past it, **answers `expired` instead of acting**:

1. Judge the envelope `time` (producer clock, RFC 3339) against the consumer's own bound, at fetch and
   again just before the action when the command may have waited (a lock, a slot).
2. A command past the bound is never executed and never dropped silently. The consumer records and
   publishes a terminal answer in its own vocabulary that says `expired`, then acks (or terms) it.
3. An unparseable or missing `time` is judged by what the action costs: refuse when acting late is
   worse than a resend (sentinel); run when lateness only delays (pilot publish).
4. A consumer whose action is idempotent and ordered by the producer's intent instead of the clock may
   be **exempt**, and says why. The exemption is declared in `streams.json`, not implied.
5. A new durable on the stream must be declared in `streams.json` `staleness` before it ships:
   `command-stream-report.py --strict` exits 1 on an undeclared consumer.

## Declared bounds (audited 2026-12-06, live durables)

| Durable | Bound | On expiry | Evidence |
|---------|-------|-----------|----------|
| `bloodbank-hermes-gateway` (`agent.invocation.start`) | 24 h, `extra.command_max_age_seconds` | `invocation.failed` (`rejected_pre_start`, `rejection_reason: command_expired`) after the queued fact; term | `adapter.py` `_refuse_if_expired`, `tests/test_command_staleness.py` |
| `bloodbank-hermes-gateway-interactive` (`invoke`) | 24 h, `extra.interactive.command_max_age_seconds` | same | same |
| `bloodbank-hermes-gateway-feedback` (`review.feedback.send`) | 24 h of the frozen `createdAt`, `extra.feedback.command_max_age_seconds` | same | same |
| `bloodbank-hermes-gateway-cancel` | exempt | n/a: a cancel stops only what still runs; a stale one is answered `already_terminal` / `unknown_invocation` | `test_a_stale_cancel_is_still_answered` |
| `candybar-executor-invoke` | 24 h (`COMMAND_MAX_AGE`) for every trigger; scheduled backlog stays 2 min (`BACKLOG_MAX_AGE`) | `cron.candybar.skipped` `reason=expired`; ack | `candybar/executor/worker.py`, `tests/test_executor_staleness.py` |
| `candybar-steward` | 24 h (`COMMAND_MAX_AGE_S`), no longer derived from `max_age` | task failed `expired: ...`; ack. Reaper bound capped at 24 h | `candybar/steward/worker.py`, `tests/test_steward_hardening.py` |
| `milkshake-farm-invoice` | 900 s for an `apply` (`require_apply_age`), signed `issued_at_utc`; a plan changes nothing | `FARM_COMMAND_STALE` run result; term | `milkshake/domain/farm_command.py`, existing tests |
| `milkshake-mercury-hook` | exempt | idempotent transaction sync, "covered" check; lateness only delays | `milkshake/domain/mercury_hook.py` |
| `pilot-harvest-worker` | `harvest.start` 24 h (`START_MAX_AGE_MS`); `harvest.publish` exempt | `audio.harvest.failed` reason `expired: ...`; ack. Publish files what a person accepted, idempotent by journal | `pilot/src/harvest/worker.js`, `test/harvest-worker.test.js` |
| `zellij-sentinel` | 10 min (`STALE_COMMAND_S`) | `multiplexer.resumed` outcome `noop`, `error: expired: ...`; ack | `infra/scripts/zellij-sentinel`, `tests/test_zellij_sentinel_staleness.py` |
| `mobile-deploy-hub-enroll` (`project.device.enroll`) | 900 s (`COMMAND_MAX_AGE_MS`) | reply `failed`, `error.code: expired` (retryable); ack | `mobile-deploy-hub` `tools/device/enroll-consumer.mjs`, its test |
| `mobile-deploy-hub-pair` (`project.device.pair`) | 300 s, read from its `streams.json` entry | reply `secret_unavailable` (retryable with a fresh code); ack. Not deployed yet | `services/ephemeral-ingress/service.py`, `test_service.py` |
| `bloodbank-artifact-service` | exempt (see below) | n/a | `tests/test_epic1_gate.py`, `tests/test_delete.py` |

### Why artifact-service is exempt

Its replay is idempotent and ordered by **the producer's intent**, not the wall clock (AD-10, AD-12):
a command whose `command_id` has a final ledger row is answered from the ledger; a create or delete
whose `requested_at` is older than the location's watermark (or whose stream sequence is below the
applied one) is answered `superseded` and changes nothing; the same bytes at the same location are
`duplicate`. A week-old create therefore re-publishes exactly the bytes its client still wants (the
client spool resends until a terminal reply, so waiting a week is the guarantee, not a hazard), and a
staged blob that outlived its 10-day staging window fails retryable `staged_blob_missing`. Refusing it
by age would break the spool contract, which is the reason `max_age` rises at all.

## Reply shape per consumer

The consumers speak different vocabularies, so "expired" is a word each one adds to its own terminal
answer rather than one new event type. Hermes has `rejection_reason` / `error_code` (schema
`invocation.failed`), candybar has `skipped.reason`, the sentinel has `resumed.error`, pilot has
`harvest.failed.reason`. All four are existing, schema-valid fields (free strings by design).
