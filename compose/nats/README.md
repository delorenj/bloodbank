# NATS JetStream topology (Bloodbank)

Machine-readable counterpart: `streams.json` in this directory.

Authoritative naming contract: **`bloodbank/docs/event-naming.md`**. Any
conflict between this file and the contract is a defect here — fix this
file. ADR-0001 (metarepo, TBD) locks the stream names and `bloodbank-pubsub`
component name; everything else flows from the Bloodbank naming contract.

## Streams

| Stream                | Subjects                                              | Retention   | Storage | Max age | Discard |
|-----------------------|-------------------------------------------------------|-------------|---------|---------|---------|
| `BLOODBANK_EVENTS`    | `bloodbank.evt.>`                                     | `limits`    | `file`  | `7d`    | `old`   |
| `BLOODBANK_COMMANDS`  | `bloodbank.cmd.>`, `bloodbank.rpy.>`                  | `workqueue` | `file`  | `7d`    | `old`   |

- **Events** (`limits` retention) are durable CloudEvents facts. They are
  replayable, aged out after 7 days, and consumed by projections and
  downstream services.
- **Commands** (`workqueue` retention) are operational requests and their
  replies. They are handled once and aged out after 7 days (the outage window; each consumer
  judges how old a command it will act on, see below). They are
  **not** replayable as source-of-truth history.

### `BLOODBANK_COMMANDS` retention audit (AD-9, artifact-service story 1.3, resolved by DW-57)

`max_age` is the **outage window**: how long a command waits for a consumer that is down. It is not
the age limit for acting on one. A longer window lets every durable act on an older command, so each
durable declares its own staleness bound and answers `expired` past it instead of acting or dropping
it silently. The contract, the per-consumer bound table and the reply shape are in
[`docs/command-staleness.md`](../../docs/command-staleness.md); the machine-readable twin is
`BLOODBANK_COMMANDS.retention_audit.staleness` in `streams.json`.

The eleven live durables, as audited 2026-12-04 and guarded 2026-12-06:

| Durable | Bound (2026-12-06) |
|---------|--------------------|
| `bloodbank-hermes-gateway` | 24 h guard (was unsafe), `invocation.failed` `command_expired` |
| `bloodbank-hermes-gateway-cancel` | exempt (starts nothing; the target is already terminal) |
| `bloodbank-hermes-gateway-feedback` | 24 h guard (was unsafe, soft) |
| `bloodbank-hermes-gateway-interactive` | 24 h guard (was unsafe) |
| `candybar-executor-invoke` | 24 h for every trigger (manual invokes were a gap); scheduled backlog stays 2 min |
| `candybar-steward` | 24 h of its own (`COMMAND_MAX_AGE_S`), no longer derived from `max_age` |
| `milkshake-farm-invoice` | 900 s for an `apply` (`require_apply_age`) |
| `milkshake-mercury-hook` | exempt (idempotent, "covered" check) |
| `pilot-harvest-worker` | `harvest.start` 24 h; `harvest.publish` exempt (files what a person accepted) |
| `zellij-sentinel` | 10 min (`STALE_COMMAND_S`), now answers `multiplexer.resumed` `expired` |
| `bloodbank-artifact-service` | exempt: idempotent, ordered by producer intent (AD-10, AD-12), see the contract doc |

**Outcome: `max_age` is `7d`, in this file and live (raised 2026-12-06, after every guard above was
running).** `ops/live/command-stream-report.py --strict` now also fails on a live durable that has no
`staleness` entry in `streams.json` (`undeclared`), an entry with neither a bound nor an exemption
(`malformed`), and a `max_age` that differs between this file and the live stream
(`max_age_drift`), so a new consumer cannot ship without declaring its bound.

**Orphan and stranded subjects (DW-7).** The durable table above only judges messages some durable
will read. `ops/live/command-stream-report.py --strict` also audits the messages nobody will read:
an *orphan* is a `bloodbank.cmd.>` subject in the stream that no durable filters (exact or
wildcard), a *stranded* message matches a durable but sits at or below its ack floor. A durable
that gains a filter does **not** rewind: messages on the new subject that arrived before the change
stay stranded until `max_age` (two `project.artifact.delete` commands, seq 624521 and 624549, from
2026-12-05 12:25Z were stranded this way when `bloodbank-artifact-service` gained its delete filter;
they were delete-proof probes that later proof runs re-sent under new command ids, and both were
deleted from the stream by sequence on 2026-12-06). Replies (`bloodbank.rpy.>`) are unacked by design and are not audited. Reviewed
orphans live in the script's `ORPHAN_BY_DESIGN` (today only `bloodbank.cmd.audio.task.start`:
wax's traceability mirror, whose `bloodbank.evt.audio.task.requested` twin is the record); any
other orphan or any stranded message makes `--strict` exit 1. The raise to 7d needed a
clean `--strict` run first, or a week of orphans would wait for the first durable bound to them
with deliver policy `all`.

Reply cost, measured live (2026-12-04, `ops/live/command-stream-report.py`): a `published`
reply is about 1.4 KiB of payload. Replies share this workqueue stream and nothing acks them, so
they stay until `max_age`. At 1d that was negligible; at 7d it is roughly 1 MiB per 700
artifacts. The `artifact_service_stream_bytes` gauge tracks the stream size.

The `bloodbank-artifact-service` durable (filter `bloodbank.cmd.project.artifact.create`, pull,
explicit ack, `ack_wait` 120 s, `max_deliver` 20, deliver policy `all`) is created by the
service itself; its start-up preflight refuses to run when another durable's filter overlaps it,
which a workqueue stream would otherwise reject.

## Subject conventions

Per `bloodbank/docs/event-naming.md` §3:

```
bloodbank.<kind>.<domain>.<entity>.<action>
```

where `<kind>` ∈ `{evt, cmd, rpy}`. Five dot-separated tokens, all lowercase
`[a-z][a-z0-9_]*`. The corresponding CloudEvents `type` drops the `<kind>`
marker:

```
bloodbank.<domain>.<entity>.<action>               (4 tokens)
```

### Events: `bloodbank.evt.<domain>.<entity>.<action>`

Past-tense action. Examples:

- `bloodbank.evt.conversation.message.appended`
- `bloodbank.evt.cli.session.started`
- `bloodbank.evt.system.heartbeat.received`

Subjects carry no version token. The action-failure extension that briefly
lived at `bloodbank.evt.v2.repo.maintenance.failed` is now just the richer
schema behind `bloodbank.evt.repo.maintenance.failed` — its `action` failure
phase is distinguished by the payload, not by a subject. A breaking payload
change gets a new action or entity, never a version segment, so
`bloodbank.evt.>` is all any catch-all consumer ever needs to bind.

### Commands: `bloodbank.cmd.<domain>.<entity>.<action>`

Imperative action. Examples:

- `bloodbank.cmd.agent.invocation.start` (canonical PM->agent invocation command; route via `data.target_agent_id`)
- `bloodbank.cmd.agent.invocation.invoke` (interactive-lane twin of `start`: same payload, own durable consumer and reserved slots; only for commands a human is waiting on)
- `bloodbank.cmd.cli.process.spawn`

### Replies: `bloodbank.rpy.<domain>.<entity>.<action>`

Mirrors the command action; used as `reply_to` on the command envelope.
Consumers correlate via `correlationid` / `in_reply_to`.

Examples:

- `bloodbank.rpy.agent.invocation.start`
- `bloodbank.rpy.cli.process.spawn`

For the domain / entity / action allowlists and banned-token rules, see
`docs/event-naming.md` §6–§9.

## Retention posture

- **Events:** 7-day rolling window, file-backed. Long enough to cover a
  weekend outage plus a deliberate replay window, short enough to keep disk
  use predictable on the sandbox host. Production tuning is a follow-up.
- **Commands:** 1-day rolling window, file-backed, `workqueue` retention so
  that once a consumer acks a command it is removed from the stream.

## Replay posture

Only `BLOODBANK_EVENTS` is replayable. Replays are run by operator
tooling (tracked in V3-007) and must:

1. **Preserve original event IDs.** The CloudEvents `id`, `correlationid`,
   `causationid`, and `source` fields are copied verbatim from the original
   message. Consumers must therefore be idempotent on `id`.
2. **Tag replays via NATS headers**, never by mutating the CloudEvents
   envelope. The scaffold reserves the following header names (matching
   `replay_posture.metadata_headers` in `streams.json`):

   | Header                      | Purpose                                                     |
   |-----------------------------|-------------------------------------------------------------|
   | `Bb-Replay`                 | `"true"` when this delivery is a replay.                    |
   | `Bb-Replay-Batch-Id`        | UUID identifying the replay batch.                          |
   | `Bb-Replay-Reason`          | Free-form operator-supplied reason, e.g. `projection-rebuild`. |
   | `Bb-Original-Publish-Time`  | RFC3339 timestamp of the original (non-replay) publish.     |

3. **Route through Dapr `bloodbank-pubsub`.** Replay tooling must not
   bypass the pub/sub abstraction, so consumer wiring stays uniform.

Commands are not replayable. If a command needs to be re-issued, the
operator issues a new command with a new `command_id` and a
`causation_id` referencing the original.

## Dead-letter posture

Dead-letter handling is **documented, not implemented** in the scaffold
wave. The expected model:

- Each durable consumer gets a paired dead-letter stream (e.g.
  `BLOODBANK_EVENTS_DLQ_<consumer>`).
- A message lands there after exceeding `max_deliver` on the primary
  stream.
- Operator tooling (V3-007) provides inspection and redrive commands.
- DLQ streams inherit `file` storage, `limits` retention, and a longer
  `max_age` than the primary stream.

No DLQ infrastructure is provisioned from this directory in the current
scaffold. Adding it is V3-007's responsibility.

## Bootstrapping the streams

`compose/nats/init.sh` reads `streams.json` and applies each stream
definition via the `nats` CLI on container startup (the `nats-init`
one-shot service in `compose/docker-compose.yml`). Idempotent — re-running
with existing streams is a no-op.

## Zombie consumers after an unclean shutdown

A hard crash can zero-fill a durable consumer's state file
(`obs/<consumer>/o.dat` in the JetStream store). NATS 2.10 keeps that
consumer in the stream's name list but cannot load it:

- `nats consumer ls <stream> --names` still lists it;
- `$JS.API.CONSUMER.INFO.<stream>.<consumer>` answers 404, `err_code` 10014;
- `$JS.API.CONSUMER.CREATE...` answers with neither an error nor consumer info.

Dapr 1.13's `pubsub.jetstream` dereferences that missing info, so the
sidecar panics in `jetstreamPubSub.Subscribe` (`nil pointer dereference`,
`jetstream.go:272`) and restart-loops. That is how `enricher-daprd` looped
810 times after the 2026-10-22 01:07 UTC crash of big-chungus. Restarting
NATS does not help, because it reloads the same zeroed file.

`init.sh` deletes every zombie it finds (`NATS_ZOMBIE_ACTION=report` only
lists them). The subscriber recreates the consumer from its own
`deliverPolicy` on its next start: `new` resumes at the head, `all`
replays the retained stream, which consumers must already tolerate
(they are idempotent on event id). `nats-init` is a one-shot that a host
reboot does not rerun, so after a crash run it by hand:

```bash
docker compose -f ~/code/33GOD/33god-platform/compose.yaml run --rm --no-deps nats-init
```

## Durables the server lists but cannot resolve (after a hard reset)

A hard reset can leave a durable consumer's state file (`obs/<consumer>/o.dat` in the
store) zero-filled, because the size reached disk but the data did not. nats-server 2.10
still lists the consumer, but `CONSUMER.INFO` answers 404 and `CONSUMER.CREATE` answers
with an empty `consumer_create_response`. Clients restart forever. nats-py raises
`ConsumerInfo.__init__() missing ... 'name', 'stream_name', and 'created'`, and daprd 1.13
crashes on a nil pointer in `jetstreamPubSub.Subscribe`. On 12 and 13 Dec 2026 this hit
`aai-llm-observability-pull-v1` and `candystore-events`, and their clients looped for
about two days.

```bash
bin/bb-consumer-doctor check          # API half: listed-but-unresolvable durables (infra-doctor runs this every minute)
sudo bin/bb-consumer-doctor check     # also decodes every o.dat and prints the repair line
sudo bin/bb-consumer-doctor repair BLOODBANK_EVENTS/<consumer>@<ISO-time> [...] --yes
```

`repair` finds the first stream sequence at the given time and stops the server. It
writes a valid state that resumes there, starts the server again, and confirms the
durable resolves. The suggested time is the moment the bad file was last written, minus
15 minutes. That is safe only for consumers that drop duplicates by event id, which
candystore and aai-llm-observability both do.

Prevention: `33god-platform/compose.yaml` runs the server with `sync_interval: always`.
Every JetStream write is then fsynced, consumer state included, which closes the
delayed-allocation window that produced the zero-filled files. It doesn't make the write
atomic. NATS rewrites `o.dat` with `O_TRUNC|O_SYNC`, so a crash between the truncate and
the write can still leave an empty file. NATS reads an empty file as "no state", and the
durable then replays from its deliver policy rather than becoming unresolvable. Keep the
probe and this procedure in place: the setting reduces the risk but does not remove it.
