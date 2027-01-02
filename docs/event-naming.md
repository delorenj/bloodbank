# Bloodbank Event Naming Contract

**Status:** Locked  
**Adopted:** 2026-05-14  
**Supersedes:** the `<domain>.<entity>.<action>` shape documented in
`compose/nats/streams.json` and the open-ended `type` regex in the legacy
Holyfields `_common/cloudevent_base.v1.json`.

This document is the single source of truth for Bloodbank event identity.
Any conflict between this doc and other artifacts (CLAUDE.md, streams.json,
schemas, code) is a defect in the other artifact.

**Schema home:** the canonical schema tree lives in this repo at
`bloodbank/schemas/` (see §12). Holyfields previously hosted the tree; that
copy is retained only as a transitional fallback for downstream consumers
and will be removed once they cut over. Future re-extraction into a neutral
registry repo is appropriate once there are multiple serious consumers
outside Bloodbank.

---

## 1. The non-negotiable rule

> Bloodbank event types describe **provider-neutral facts**. Provider, model,
> CLI, agent, session, thread, and IDs belong in `source`, `subject`, `actor`,
> envelope metadata, or `data`. They do **not** belong in `type`.

If a Claude session and a Copilot session produce the same semantic fact,
they emit the **same `type`** with different `actor` metadata. That is the
whole point.

---

## 2. CloudEvents `type` — shape and regex

Every event's CloudEvents `type` is exactly four dotted tokens:

```
bloodbank.<domain>.<entity>.<action>
```

The vendor prefix (`bloodbank`) is baked into the type so a consumer reading a
single envelope knows which contract the fact belongs to without parsing
`dataschema`. There is no contract version token; §3.1 states the rule that
replaced it.

Regex (anchored, lowercase, underscores allowed in body tokens):

```
^bloodbank\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$
```

Valid:

```
bloodbank.conversation.message.appended
bloodbank.llm.response.received
bloodbank.cli.stdout.appended
bloodbank.agent.invocation.started
bloodbank.repo.maintenance.failed
```

Invalid (contract violation):

```
agent.session.started                  # legacy 3-token shape; no vendor prefix
bloodbank.v1.agent.session.started     # version token; segment 2 is the domain
bloodbank.agent.claude.response        # provider name in type
bloodbank.copilot.message.generated    # provider name in type
bloodbank.agent.session.response       # response is not an action verb
bloodbank.conversation.message         # only 3 tokens
bloodbank.Agent.session.started        # uppercase forbidden
```

Token rules:

- `bloodbank` is literal segment 1.
- `domain` (segment 2) MUST be in §6 allowlist.
- `entity` (segment 3) MUST be in §7 allowlist.
- `action` (segment 4) MUST be in §8 allowlist and MUST match the tense
  required by §5 for the envelope `kind`.
- Every body token is `[a-z][a-z0-9_]*` (lowercase, may contain underscores,
  must start with a letter). Hyphens are not allowed.

---

## 3. NATS subject — shape, kind marker, stream mapping

NATS subject mirrors `type` but inserts a **kind marker** as the second
segment so JetStream streams can be bound by transport-level routing
without parsing the envelope body:

```
bloodbank.<kind>.<domain>.<entity>.<action>
```

`<kind>` ∈ `{ evt, cmd, rpy }`:

| Marker | Envelope `kind` | Stream               | Subject filter    |
| ------ | --------------- | -------------------- | ----------------- |
| `evt`  | `event`         | `BLOODBANK_EVENTS`   | `bloodbank.evt.>` |
| `cmd`  | `command`       | `BLOODBANK_COMMANDS` | `bloodbank.cmd.>` |
| `rpy`  | `reply`         | `BLOODBANK_COMMANDS` | `bloodbank.rpy.>` |

Subject is 5 tokens. `type` stays 4 tokens. The subject's kind marker is a
**transport-only** redundancy with the envelope `kind` field — consumers
MUST treat `envelope.kind` as authoritative; the subject marker exists only
so NATS can route without deserializing.

The pair `(domain, entity, action)` is identical across subject and type.

Example for `conversation.message.appended`:

```
type     bloodbank.conversation.message.appended
subject  bloodbank.evt.conversation.message.appended   # event
```

Example for `agent.invocation.start` command:

```
type     bloodbank.agent.invocation.start
subject  bloodbank.cmd.agent.invocation.start          # command
```

Repository maintenance and company reporting use these provider-neutral
event routes:

| CloudEvents `type`                     | NATS subject                                 |
| -------------------------------------- | -------------------------------------------- |
| `bloodbank.repo.maintenance.started`   | `bloodbank.evt.repo.maintenance.started`     |
| `bloodbank.repo.maintenance.completed` | `bloodbank.evt.repo.maintenance.completed`   |
| `bloodbank.repo.maintenance.failed`    | `bloodbank.evt.repo.maintenance.failed`      |
| `bloodbank.reporting.report.started`   | `bloodbank.evt.reporting.report.started`     |
| `bloodbank.reporting.report.completed` | `bloodbank.evt.reporting.report.completed`   |
| `bloodbank.reporting.report.failed`    | `bloodbank.evt.reporting.report.failed`      |
| `bloodbank.reporting.journal.received`  | `bloodbank.evt.reporting.journal.received`   |
| `bloodbank.reporting.incident.observed` | `bloodbank.evt.reporting.incident.observed`  |
| `bloodbank.system.incident.opened` | `bloodbank.evt.system.incident.opened` |
| `bloodbank.system.incident.recorded` | `bloodbank.evt.system.incident.recorded` |
| `bloodbank.system.incident.resolved` | `bloodbank.evt.system.incident.resolved` |
| `bloodbank.system.incident.reopened` | `bloodbank.evt.system.incident.reopened` |
| `bloodbank.system.incident.corrected` | `bloodbank.evt.system.incident.corrected` |
| `bloodbank.system.incident.report_linked` | `bloodbank.evt.system.incident.report_linked` |

`bloodbank.conversation.signal.detected` (`bloodbank.evt.conversation.signal.detected`) records a configured Jev bucket's positive classification of a source-bound conversation excerpt. The `signal` entity is restricted to `conversation`; it is neither the established `turn.annotated` work-output summary nor a repo decision or automatic action. The source completed-turn event is the cause, and `data.source_event_ids` identifies the frozen excerpt's source events. Its data contains only identities, fingerprints, model, probability, threshold and coverage markers, not source text or a contribution score. A model's probability is not a human assessment. Multiple buckets may match independently. Consumers must resolve the bucket/version and source IDs before any action; no PM dispatch or Hindsight write follows automatically.

`bloodbank.evaluation.run.recorded` (`bloodbank.evt.evaluation.run.recorded`) is one revision of one automated classifier cycle, whichever service ran it: the trigger, the source it read, a disposition for every configured bucket (matched, no_match, not_evaluated, pending, failed, disabled) and every model request, including cycles that were excluded, had missing content, failed or were invalidated later. Each revision is the whole state, so the highest `revision` per `evaluation_id` is current and summing revisions counts twice. Token and cost fields the provider did not report are null, never zero. It is metadata only: source text, model input and raw provider errors stay in the evaluator's private ledger. It is not `llm.usage.recorded`, which is one settled gateway request from the billing ledger; do not add the two together. `bloodbank.evaluation.assessment.recorded` (`bloodbank.evt.evaluation.assessment.recorded`) is the operator's explicit valid/invalid/uncertain judgment of one run revision or one bucket in it. It never changes the run. The rationale text stays private and only its digest is published. The `run` and `assessment` entities belong to `evaluation` alone.

The `system.incident` facts are a separate source-linked operational incident lifecycle; they do not change `reporting.incident.observed`. `opened` establishes the source prompt and initial state; `recorded` captures investigations, findings, applied actions and checks; `resolved` names the applied action and prior state; `reopened` names the prior resolution and recurrence; `corrected` supersedes a fact without erasing it; `report_linked` identifies a verified publication and its input manifest. Consumers must preserve all facts, detect missing or competing predecessor links, and never infer source content. Source references retain native IDs and explicit availability. Producers can freeze a complete valid envelope to a durable file before first send and call `bb-emit --replay-envelope <file> --ack --strict`; the exact file bytes and event ID are reused. This mode validates the envelope and fails closed on validation or absent PubAck.

These lifecycle events use strict, privacy-preserving telemetry. Maintenance
failures identify a structured phase and code. Setup and preflight failures
set provider fields to `null`; provider and merge failures use schema branches
that require only the fields valid for that phase. Completed report coverage
lists each section and its state instead of publishing independent counters
that can contradict one another.

Report artifacts use opaque IDs such as `report:2026-07-15:json`, never raw
filesystem paths. Delivery metadata uses a configured logical
`destination_alias`, never a chat ID, user ID, phone number, or webhook URL.
Failure summaries are redacted, limited to 500 characters, and marked with
`redacted: true`. Producers MUST NOT publish stderr dumps, credentials,
credential-bearing URLs, access tokens, or absolute filesystem paths in these
events.

### 3.1 The subject is an address, not a version

A subject names *where a fact is delivered*. It does not carry a contract
version, and the five-token head above is fixed for the life of the system.
This is the rule that replaced versioning, and it is the whole of it:

- **A semantic fact change gets a new `action`, or a new `entity` — never
  a version segment.** A breaking payload change normally follows that rule.
  The explicit CAND-51 governance decision (§13.1) permits the SAME candybar
  registration fact to gain a finite-only representation through `dataschema`,
  with closed, preserved cron v1 and separately governed finite v2 branches.
  This is not generic permission for ungated breaking changes. The address
  must not move underneath the consumers bound to it.
- **Payload compatibility lives in `dataschema` (§13), not in the subject.**
  The schema revision is a separate axis that evolves independently and is
  read from the envelope, not from the routing layer.
- **Therefore `bloodbank.evt.>` is all any catch-all consumer ever needs to
  bind**, and a durable's `filter_subject` is stable enough to be asserted
  against a compiled constant.

The two axes are easy to confuse because both once used a `v`. They are not
the same thing, and only one of them still exists:

```
type        bloodbank.repo.maintenance.failed                              # the fact — no version
dataschema  apicurio://holyfields/bloodbank.repo.maintenance.failed/versions/2   # the schema revision
schemaref   bloodbank.repo.maintenance.failed.v2                          # the same revision, short form
```

The trailing `/versions/<n>` and `.v<n>` are the **schema revision**. They are
expected to increment, they say nothing about the subject, and nothing about
them is deprecated by the removal of the contract version.

### 3.2 Command dispatch and registry eligibility

Canonical PM->agent dispatch contract:

- Command envelope type: `bloodbank.agent.invocation.start`
- Command subject: `bloodbank.cmd.agent.invocation.start`
- Target routing key: `data.target_agent_id`

Routers and consumers MUST dispatch this command by `data.target_agent_id`
rather than encoding the target agent in the subject path.

**Two delivery lanes.** The same data payload travels on two command types, each
with its own durable consumer on `BLOODBANK_COMMANDS` and its own in-flight
slots, so interactive work never queues behind batch work:

| type | subject | meaning |
| --- | --- | --- |
| `bloodbank.agent.invocation.start` | `bloodbank.cmd.agent.invocation.start` | Batch lane. Unattended or scheduled work: ticket grooming, delegation, PM fan-out. FIFO behind other batch work. Durable `bloodbank-hermes-gateway`, 4 slots. |
| `bloodbank.agent.invocation.invoke` | `bloodbank.cmd.agent.invocation.invoke` | Interactive lane. A human is waiting on the answer (a voice memo, a chat nudge). Durable `bloodbank-hermes-gateway-interactive`, 2 reserved slots. |

The BB-67 `bloodbank.review.feedback.send` command is an opt-in, dedicated
feedback durable on `bloodbank.cmd.review.feedback.send`, **not** an alias of
`agent.invocation.invoke`. It reuses the gateway's internal invocation and
final-answer machinery but keeps the frozen review command and identity. Its
lifecycle facts have `data.lane = feedback`. See `docs/review-feedback.md` for
the retry, uncertain execution and Holocene owner contract.

The BB-77 `bloodbank.agent.invocation.cancel` command is the operator stop for
a running turn. It has its own durable (`bloodbank-hermes-gateway-cancel`, on
`bloodbank.cmd.agent.invocation.cancel`) that never waits behind the batch or
interactive slots, so a stop reaches a saturated gateway. A stopped turn closes
with `agent.invocation.failed`, `data.error_code: cancelled_by_operator`, then
`conversation.turn.completed` with `outcome: canceled`. When there is nothing to
stop the gateway answers `bloodbank.agent.invocation.cancel_rejected`
(`data.reason`: `already_terminal`, `unknown_invocation` or `unknown_target`),
never only a log line. Dedupe is on the cancel's `command_id`; the convention is
`uuid5(NAMESPACE_URL, "bloodbank:agent.invocation.cancel:<invocation_id>")`
(`bloodbank_hermes_gateway.contract.cancel_command_id`). See
`services/hermes-gateway/README.md` (Operator cancel).

`invoke` is for commands where a human is waiting, nothing else. The gateway
still emits `agent.invocation.queued/started/completed/failed` for both (not
`agent.invocation.invoked`; Section 8.2 pairing is by review, not enforced),
stamping `data.lane` (`batch` | `interactive`) on those invocation lanes' facts.
The separate feedback command stamps `feedback`. Design:
`docs/interactive-command-lane.md`.

`agent.invocation.queued` is the gateway's durable-claim fact: exactly one per
command the gateway accepted, published when the claim is journaled and before
the command waits for a conversation lock or an execution slot (up to the
batch lane's queue wait of about an hour). Whoever sent the command, the bus now
shows that a turn is pending. It carries the same `invocation_id` as the later
`started` / `completed` / `failed` facts, the command's `correlationid`,
`causationid` = the command envelope `id`, and in `data`: `command_id`,
`target_agent_id`, `profile_name`, `lane`, `context` (echo of the command's
`data.context`), `issuer` (the command's `actor`, verbatim), `command_service`
(the command envelope's `service`, e.g. `krebs-tick`, `n8n-ticket-grooming`),
and capacity diagnostics `lane_inflight` / `lane_queued`. It is stored in the
gateway journal and replayed with the same event id on redelivery. Every
`queued` closes with exactly one `completed` or `failed`; `started` is optional
in between, and `started.time` is the real start, so the wait is
`started.time - queued.time`. A command refused after the claim and before any
turn began closes with `agent.invocation.failed`, `data.error_code:
rejected_pre_start` (and no `conversation.turn.*` facts). Decision:
`krebs/docs/adr/0001-turn-queue-visibility.md`.

The fleet-shared Hermes consumer treats registry routing as an explicit
eligibility contract. The registry root must be a mapping with exact integer
`schema_version: 1` and an explicit `agents` mapping. Empty/missing documents,
unsupported versions, non-string agent keys, and non-mapping agent records are
transient registry failures; consumers must not skip ambiguous records and then
fall through to direct-profile routing. Agent keys must be canonical lowercase
slugs matching `^[a-z0-9]([a-z0-9-]*[a-z0-9])?$`; whitespace-padded,
case-variant, or otherwise invalid keys make the entire snapshot transiently
invalid and are never normalized. A structurally valid registry record is
routable only when `profile_name` is nonblank and `bloodbank` is a mapping whose
`gateway_scope` is exactly `fleet` and whose `target_agent_id` exactly equals
the registry `agent_id`. Activation defaults to ALLOW: an absent
`bloodbank.enabled` means enabled, the YAML boolean `true` means enabled, and
only an explicit `false` quarantines the agent. A present `enabled` that is not
a YAML boolean (`"true"`, `null`, `1`) is invalid; the consumer treats the row
as disabled and logs an ERROR naming `agents.<id>.bloodbank.enabled`. A missing
`bloodbank` mapping, an explicit `false`, an invalid `enabled`, or a
mismatched scope/target is a terminal not-routable result.

Eligibility is re-read after durable claim and immediately before dispatch. If
it becomes invalid after either started event may have escaped, the consumer
must durably store and publish the existing canonical
`agent.invocation.failed` -> `conversation.turn.completed` closure before
terminally acknowledging the command. Failed closure persistence/publication is
retryable, and exact redelivery replays the stored envelopes without executing
the agent. A pre-start rejection is eventless only for a row the gateway claimed
before `agent.invocation.queued` existed; otherwise the `queued` fact it
published is closed by `agent.invocation.failed` (`rejected_pre_start`). Explicit
adapter `target_profiles` entries are separate, operator-owned static overrides
and do not inherit registry eligibility.

---

## 4. Envelope `kind` discriminator

The CloudEvents envelope carries a top-level `kind` field, distinct from
CloudEvents `type`:

```json
{ "kind": "event"   }   // immutable, fan-out, retained 7d
{ "kind": "command" }   // single-consumer, workqueue, retained 7d (each consumer bounds its own staleness: docs/command-staleness.md)
{ "kind": "reply"   }   // short-lived correlation; not source of truth
```

Per ChatGPT Discussion 2: commands carry `delivery: "single_consumer"`,
`command_id`, and `idempotency_key`. Events carry `correlationid`,
`causationid`, and `ordering_key`. Both inherit the rest of the CloudEvents
1.0 envelope.

---

## 5. Action tense — events vs commands

| Envelope `kind` | Action tense                        | Examples                                                                                             |
| --------------- | ----------------------------------- | ---------------------------------------------------------------------------------------------------- |
| `event`         | past tense / past-participle        | `created`, `started`, `completed`, `appended`, `spawned`, `received`, `failed`, `canceled`, `denied` |
| `command`       | imperative present                  | `create`, `start`, `complete`, `append`, `spawn`, `send`, `cancel`, `deny`, `invoke`                 |
| `reply`         | same form as the command it answers | mirrors the command's action verb                                                                    |

Mixing tenses across kind is a contract violation. The validator MUST reject
a `kind=event` envelope whose action is in §8.2 (imperative) and a
`kind=command` envelope whose action is in §8.1 (past).

`response` and `request` are **not** valid actions — they are nouns. Use the
verb pair `received` / `sent` for protocol boundaries (e.g.
`llm.response.received`, `llm.request.sent`).

---

## 6. Domain allowlist

Segment 3 of `type` MUST be one of:

| Domain         | Meaning                                                            | Status   |
| -------------- | ------------------------------------------------------------------ | -------- |
| `conversation` | The durable user-facing thread of turns and messages.              | active   |
| `agent`        | Agent runtime lifecycle and orchestration of LLM invocations.      | active   |
| `llm`          | Protocol-boundary events with a model provider.                    | active   |
| `cli`          | Terminal/process-backed agent runtimes (stdin/stdout/stderr/exit). | active   |
| `system`       | Bloodbank platform health (heartbeats, dapr, nats, replay) and host-observed process facts: a process or container exited (`process.exited`); a terminal multiplexer's server failed (`multiplexer.failed`), a resume of its agent panes was commanded (`multiplexer.resume`) and carried out (`multiplexer.resumed`). | active   |
| `audio`        | Audio capture lifecycle — inbox ingestion, transcription jobs, intake extracted from transcripts. | active   |
| `ticket`       | Authority lineage, binding and start facts and native ticket observations (r3 §4); registration does not activate producers. | registered |
| `repo`         | Repo-scoped PM facts such as decisions, intake triage, and tasks.  | active   |
| `lifecycle`    | Finite development mission: status, roadmap, checkpoints, gates, blockers. | active   |
| `finance`      | Household finance facts from the tiller sync — accounts, transactions, recurring/zombie subscriptions, cashflow projection. | active   |
| `billing`      | Project cost snapshots and their immutable revisions; customer statements requested from the Farm and generated by the billing authority; the billing authority's own ledger changes (Milkshake: rules, recorded costs, issued and delivered statements, pushed snapshots, and the bank transactions its cash book reads from Mercury). | active |
| `attendance`   | Timekeeping and clock-state transitions across work sessions.       | active   |
| `curator`      | Purpose-driven curation of a watched directory — classify, enrich, rename, and route incoming files (the `folder-curator` skill). | active   |
| `reporting`    | Company reporting runs, archives, and delivery outcomes.             | active   |
| `project`      | Project-scoped facts keyed by the pjangler project slug: periodic activity reports, deployments of built artifacts, and other whole-project outcomes that span a project's repos and boards. | active   |
| `telephony`    | Phone calls on the operator's lines (Telnyx numbers and the forwarded personal cell): calls, recordings, voicemail transcripts, and call commands executed through Telnyx. Text messages are `messaging` (one entity per transport: `sms`, `mms`, `rcs`, `imessage`). | active   |
| `messaging`    | Human messages and platform alerts on every channel — email, chat platforms, messaging apps, and carrier texts (SMS/MMS/RCS/iMessage). The entity segment names the platform (`messaging.<platform>.<action>`: `received` for a message, `notified` for a mention/reaction/activity alert); see the platform rows in §7. | active   |
| `crank`        | Desk-mode crank sessions: the operator's circuit of agent tabs in the zellij Workspace and Wingman, the voice pair programmer that watches it (`duty.started`, `duty.ended`, `alert.raised`); and the session-scoped crank bindings that prod one live agent session each (`binding.created`, `binding.ended`) and the red flags they raise (`flag.raised`). | active   |
| `genesis`      | The hosted client-agent liaison (Genesis): a client's desk asked the client to approve an action (`approval.requested`) and how that ended (`approval.granted`, `approval.denied`, `approval.expired`), and things that need the operator's attention (`alert.raised`). Client and desk identity is data, never part of the type. | active   |
| `cron`         | Time-driven scheduling facts from the Candybar cron framework: the UTC minute heartbeat every schedule keys off (`tick.fired`) and the registered-unit lifecycle (`candybar.*`), plus the `candybar.invoke` dispatch command; and the Candybar steward's task lifecycle (`steward_task.*`) with its `candybar.steward` command. | active   |
| `watch`        | Target-focused alerts: an inbound message on any provider (email, chat, carrier text, call, voicemail) matched to a watched target (`target.detected`), and what the sink did about it (`target.routed`). Provider-agnostic: the fact names the target, not the channel; provider identity is data (see §10.1). | active   |
| `evaluation`   | Automated classifier cycles: one run per trigger with every bucket's disposition and every model request (`run.recorded`), and the operator's judgment of a run (`assessment.recorded`). Producer-neutral: `data.evaluator.id` names the classifier. | active   |
| `krebs`        | The ticket lifecycle dispatcher at work: each run (`tick.completed`) and each thing it did to a ticket, with the reason (`decision.recorded`: dispatch, release, triage, review and so on). Agent and board are data. The ticket's move itself stays `repo.task.transitioned`. | active   |
| `game`         | Provider-neutral game production and delivery observations. BB-34 contracts are accepted and landed; producer activation and delivery remain separate (§11.5). | registered |
| `approval`     | Human-in-the-loop gates: a service is waiting on the operator (`approval_request.created`) and how it ended (`approval_request.resolved`). First producer: Voxxy's consent review queue. | active   |
| `workspace`    | Working directory / git state mutations.                           | reserved |
| `workflow`     | Multi-step workflow orchestration: scheduled agent workflows such as the gateway's daily free-provider scout (`account.expired`, `task.completed`, `task.failed`), and the n8n ticket lifecycle lanes — Ticket Grooming (`ticket-grooming`), Ticket Delegation (`ticket-delegation`), Ticket Delegation — Groomed in Todo (`ticket-delegation-groomed`) and the Pickup Chip (`ticket-pickup-chip`) — which report a run that died as `task.failed` (typed lane, ticket, owner, error class and recovery in `data`; the lane's slug is `data.workflow`). | active   |
| `memory`       | Provider-neutral persistent memory operation completions (BB-53 source contracts; producer adoption pending). | active |

`reserved` means the domain is registered but not yet emitted. Producers
MUST NOT invent domains; add them to this table in a PR before emitting.

---

## 7. Entity allowlist

Segment 4 of `type` MUST be one of:

| Entity             | Domain pairing (typical) | Notes                                                       |
| ------------------ | ------------------------ | ----------------------------------------------------------- |
| `cost`             | `billing`                | Scoped provider bill-period snapshot, replaced by revisions. Commands `billing.cost.receive` (read vendor costs into the ledger) and `billing.cost.close` (settle a manual-versus-vendor conflict). |
| `invoice`          | `billing`                | One customer statement requested from the Farm and generated (planned or issued) by the billing authority; the client and period live in data. |
| `rule`             | `billing`                | One Milkshake ledger rule that decides who bears a vendor cost or what the client is charged (`billing.rule.recorded`, `billing.rule.revoked`; command `billing.rule.cancel`); the client lives in data. |
| `snapshot`         | `billing`                | One `milkshake/v1` snapshot of a client's billing state accepted by the Farm (`billing.snapshot.sent`; command `billing.snapshot.send`). |
| `farm_command`     | `billing`                | The outcome of one allow-listed `ms` command the Farm asked Milkshake to run through the palette (Story 10.3), other than Create Invoice: `billing.farm_command.completed`, `denied`, `failed`; the command name, client and status live in data. The ledger facts an apply caused are announced separately (`billing.rule.revoked`, `billing.cost.recorded`, `billing.snapshot.sent`). |
| `payment`          | `billing`                | One issued statement's payment status as judged against the bank's cash; command `billing.payment.receive` reads it (a plan) or records the change (an apply: `yrd.payment_changed`). |
| `line_item`        | `billing`                | One customer line of a client's statement (a label and its total) for one period, moved by a Milkshake ledger change (`billing.line_item.updated`: previous and new cents, `open` or `issued`); the client, period and label live in data, never a vendor. |
| `thread`           | `conversation`           | One durable agent conversation across many turns — the original model of an agent session. `thread:<thread_id>` is the ordering bucket for `conversation.turn.*`; `thread.created`/`thread.resumed` have schemas but no producer emits them. Not used by `messaging` (there a thread is `data.thread_id`). |
| `turn`             | `conversation`           | One user-prompt-to-final-response unit inside a thread.     |
| `run`              | `evaluation`             | One automated classifier cycle for one trigger; each event is a full revision. |
| `assessment`       | `evaluation`             | One explicit operator judgment of one run revision or one bucket in it. |
| `message`          | `conversation`           | A single user/assistant message appended to the transcript. (Retired in `telephony` and `messaging`: texts and chat messages are per-transport/per-platform `messaging` entities.) |
| `email`            | `messaging`              | The email platform: `messaging.email.received` (one message), `messaging.email.notified` (one alert). |
| `telegram`         | `messaging`              | The Telegram platform: `messaging.telegram.received` (one message), `messaging.telegram.notified` (one alert). |
| `webform`          | `messaging`              | A form a person submitted on one of our web pages (the `form-intake` service, `/_forms/<form>` on any `*.delo.sh` site, plus allow-listed sites off delo.sh posting cross-origin to `forms.delo.sh`): `messaging.webform.received`. Site and form slug are data (`data.site`, `data.form`; `site` is the allow-listed Origin's host for a cross-origin post); the submission is stored before it is published, and for sites off delo.sh personal fields are withheld from the event (`data.withheld`). |
| `slack`            | `messaging`              | The Slack platform: `messaging.slack.received` (one message), `messaging.slack.notified` (one alert). |
| `teams`            | `messaging`              | The Microsoft Teams platform: `messaging.teams.received` (one message), `messaging.teams.notified` (one alert). |
| `whatsapp`         | `messaging`              | The WhatsApp platform: `messaging.whatsapp.received` (one message), `messaging.whatsapp.notified` (one alert). |
| `google_chat`      | `messaging`              | The Google Chat platform: `messaging.google_chat.received` (one message), `messaging.google_chat.notified` (one alert). |
| `sms`              | `messaging`              | Carrier SMS: `messaging.sms.{received,sent,completed,failed}` and the `messaging.sms.send` command (Telnyx). |
| `mms`              | `messaging`              | Carrier MMS (media): `messaging.mms.{received,sent,completed,failed}` and the `messaging.mms.send` command (Telnyx). |
| `rcs`              | `messaging`              | RCS chat through Google Messages / BlueBubbles: `messaging.rcs.{received,sent}`. |
| `imessage`         | `messaging`              | iMessage through BlueBubbles: `messaging.imessage.{received,sent}`. |
| `invocation`       | `agent`                  | One round of agent runtime calling an LLM. For a Hermes gateway command: `queued` (exactly one per command the gateway accepted, at durable claim, before it waits for a slot; every `queued` closes with exactly one terminal fact) -> `started` (0..1 per attempt, the real start) -> `progressed` (0..n: an interim assistant message of the running turn, `data.seq` 1..n per command, `data.text` <= 500 chars; the Hermes gateway publishes every non-blank one, consumers throttle) -> `detached` (0..1 per attempt: the turn outlived its interactive lane's wall clock and gave its slot back; it runs on, and its terminal fact carries `detached: true`) -> `completed` or `failed`. |
| `session`          | `cli`                    | One CLI session (e.g. `claude` or `copilot` process tree). Also used under `agent` for the agent-session lifecycle: `agent.session.started`, `agent.session.ended`, and `agent.session.annotated` (the enricher's roll-up of a finished session: `data.session_id`, `cwd`, `summary`, `event_count`, `tool_call_count`, `summary_source`, `target_event_id`; `causationid` = the `session.ended` event id, `correlationid` = the session's; it replaces the retired bare `report.session.completed` topic). |
| `process`          | `cli`, `system`          | `cli`: an OS process spawned within a CLI session. `system`: a host-observed process or container that exited (`system.process.exited`). This is the official type for a container exit (§11.7). |
| `stdout`           | `cli`                    | A stdout chunk emitted by a CLI process.                    |
| `stderr`           | `cli`                    | A stderr chunk emitted by a CLI process.                    |
| `request`          | `llm`                    | A request sent to an LLM provider.                          |
| `response`         | `llm`                    | A response received from an LLM provider.                   |
| `usage`            | `llm`                    | One settled gateway request's normalized token and timing fact. |
| `allowance`        | `llm`                    | A provider-reported account/window utilization snapshot.    |
| `task`             | `llm`                    | A root task of LLM spend. `llm.task.annotated`: a person or agent states its value (`data.root_ref`, `kind` fib/points/complexity, `value`, `source` human/agent, `by`, `basis`); immutable, the newest human value wins. |
| `tool`             | `agent`                  | A tool-use action performed by an agent or subagent.        |
| `hook`             | `agent`, `system`        | Payload-free hook invocation revisions and hook-hub inventory/health observations. |
| `heartbeat`        | `system`                 | Liveness/health beat.                                       |
| `multiplexer`      | `system`                 | A terminal multiplexer session (zellij) hosting operator agent panes: its server failed (`failed`), a resume was commanded (`resume`) and the agent panes were re-driven (`resumed`). The multiplexer and session name live in data, never in the type. Chain: `multiplexer.failed` (root, `causationid` null; `data.reason` `panic`, `oom_killed`, `server_absent_at_start` or `unknown`) -> command `multiplexer.resume` (`causationid` = the failed event `id` and `correlationid` = the failed event's when `data.trigger` is `failure`; `boot` and `manual` resumes may be roots) -> `multiplexer.resumed` (`causationid` = the command envelope `id`, `correlationid` = the command's; `data.outcome` `ok`, `partial`, `failed` or `noop`; one `data.panes[]` row per held pane). One incident is one `correlationid`; producers pass it explicitly (`bb-emit --correlation`), since bb-emit's default is derived from the type alone. All three share `ordering_key = multiplexer:<multiplexer>:<session>`, which bb-emit derives from `data.multiplexer` and `data.session`. |
| `decision`         | `repo`, `krebs`          | `repo`: PM decision recorded for a repo; repo slug lives in data. `krebs`: one thing the dispatcher did to one ticket, or tried to, and why (`data.decision`, `data.cause`). |
| `intake`           | `repo`, `audio` | Incoming request awaiting PM triage. `repo`: triaged by a PM (repo slug in data). `audio`: one ticketable task extracted from a transcript (pjangler project in `data.project_id`); `repo.intake.triaged` closes the loop through the same `data.intake_id`. |
| `task`             | `repo`, `workflow`       | `repo`: repo work item created; repo slug lives in data. `workflow`: one workflow run's task finished (`task.completed`) or stopped without finishing (`task.failed`); the workflow name and run id live in data. |
| `board`            | `repo`                   | Provider-neutral project board; repo slug and provider identity live in data. |
| `maintenance`      | `repo`                   | Automated repository maintenance run and merge-gate outcome. |
| `skill`            | `repo`                   | Repo-scoped agent skill mutation from an automated tuning cycle; repo slug and skill name live in data. |
| `file`             | `audio`, `curator`       | An on-disk artifact observed by a watcher — an audio inbox file, or a file arriving in a curated directory. |
| `transcription`    | `audio`, `telephony`     | A speech-to-text job over a single audio file, or over a call recording or voicemail. |
| `memo`             | `audio`                  | A short voice prompt captured on a device (Holocene Auto / Agent Pad) and routed to an agent. One memo is one journey: `uploaded` -> `received` -> `transcribed` -> `dispatched` -> `replied` -> `played` (the device reports playback), or `failed` at any stage. While the agent works, `narrated` (0..n: the watcher spoke a progress update for the car) and `notified` (0..n: the car's speech arbiter queued, started, ended, deferred, dropped or interrupted an acknowledgement, heard-echo, progress update or reply) annotate the journey; before `replied`, `voiced` (1..n: one sentence-chunk of a long reply rendered and uploaded as `replies/...-<memo_id>-c<ii>of<nn>.opus`, so the car starts speaking while the rest renders; a reply short enough for one file publishes one `voiced`, chunk 1 of 1, naming the reply file itself, when it is up; `replied` waits for the watcher's phone-or-car decision and still names the full file); after `replied`, `mirrored` (0..1: the reply's Earshot phone copy landed late, in the watcher's background retry, after `replied` had said it was left to the car); on the fast in-car conversation path (`MEMO_CONVERSE`), `routed` (1 per fast-model decision, between `transcribed` and `replied`: `conv_id`, `action`, `heard_text` (the driver's words) and `say` (the desk's spoken line), so one fact holds the exchange that hook-hub's car-desk-context gives every Hermes session of the agent, answering model, rung, attempts, latency, tokens, or `fallback_reason` when the turn went direct to the agent) and `delegated` (1 per driver-confirmed brief, at dispatch: `tile_agent_id`, `target_agent_id`, `conv_id`, `brief_id`, `brief_sha256`, `command_id`, `lane`, `perm`). Every stage fact and the agent invocation command share `correlationid = data.memo_id`. |
| `earshot`          | `audio`                  | A sound file dropped in an Earshot bucket channel, as the phone plays it. One drop is one journey: `detected` -> `started` -> `ended`, or `failed` (could not play) or `skipped` (the phone saw it too late and did not play it). `data.phase` carries the device's own word (`finished`, `missed`). `correlationid = data.event_id`, `ordering_key = earshot:<event_id>`. |
| `harvest`          | `audio`                  | One transcript harvest: the pilot harvest worker waits for wax enrichment, runs `px harvest`, hands back a review form link, then publishes the reviewed items as tickets. Journey: command `start` -> `queued` -> `started` -> `completed` (review link in `data.links`) or `failed`; command `publish` -> `published` or `failed`. `correlationid` = the start command's. |
| `approval_request` | `approval`               | One thing a service cannot decide alone and is waiting on the operator for: `created` (title, summary, how to decide) then `resolved` (`approved`, `rejected` or `withdrawn`), joined by `data.approval_id`; `correlationid = uuid5(NAMESPACE_URL, "urn:33god:approval:<service>:<approval_id>")`. Pushed loud by the ntfy router. |
| `worktree`         | `workspace` (reserved)   | Git worktree lifecycle.                                     |
| `branch`           | `workspace` (reserved)   | Git branch state changes.                                   |
| `diff`             | `workspace` (reserved)   | Captured diff artifact.                                     |
| `lifecycle`        | `lifecycle`              | Finite development mission envelope.                        |
| `mission`          | `lifecycle`              | A single lifecycle instance (status, roadmap, checkpoints). |
| `attention`        | `lifecycle`              | A ticket parked on a person (`px attention`, label `lifecycle:needs-input`): `requested` (`ticket_ref`, `board`, `question`, `asked_of`, `asked_by`, `url`). Pushed loud by the ntfy router; a re-park of one ticket updates the same notification. |
| `checkpoint`       | `lifecycle`              | A roadmap milestone that can be reached.                    |
| `gate`             | `lifecycle`              | An intentional pause or review point on a lifecycle.        |
| `roadmap`          | `lifecycle`              | A versioned plan of phases and checkpoints.                 |
| `status`           | `lifecycle`              | Aggregate lifecycle status and health.                      |
| `sync`             | `finance`                | One sheet→Postgres sync run (tiller).                       |
| `account`          | `finance`, `workflow`    | `finance`: a tracked bank/credit/manual account. `workflow`: a provider account a scheduled workflow signed up for and lost (`workflow.account.expired`). |
| `transaction`      | `finance`, `billing`     | A posted transaction on an account. `finance`: tiller's household books. `billing`: one transaction on AAI's Mercury account as Milkshake's cash book records it; command `billing.transaction.receive` (a Mercury webhook asks Milkshake to read the bank into its ledger), events `billing.transaction.recorded` (the ledger holds Mercury's current state of what the delivery named), `denied`, `failed`; never an amount or a counterparty on the bus. |
| `subscription`     | `finance`                | A recurring charge/income series (detected or curated).     |
| `zombie_charge`    | `finance`                | A charge on a series the owner already canceled.            |
| `paycheck`         | `finance`                | A recognized income deposit.                                |
| `projection`       | `finance`                | The liquid cashflow projection (breaches, troughs).         |
| `clock`            | `attendance`             | A time-clock integration session or state transition.       |
| `report`           | `reporting`              | One company report run, archive, and delivery lifecycle.     |
| `journal`          | `reporting`              | Durable receipt for a developer journal entering its workflow. |
| `incident`         | `reporting`              | One dated occurrence of a tracked problem area.             |
| `approval`         | `genesis`                | One action a client's desk asked the client to approve, from request to outcome (`requested`, then `granted`, `denied` or `expired`); `data.approval_id` is the proposal; the envelope `correlationid` is `uuid5(NAMESPACE_URL, "urn:33god:genesis:approval:<approval_id>")`, since the id itself is not a UUID. |
| `escalation`       | (none)                   | Reserved generic entity; no live schema (the `portfolio` domain was retired, BB-78). |
| `activity`         | `project`                | One audience-specific activity report over a bounded window of a project's repos, boards and agent sessions. |
| `deployment`       | `project`                | One install of a project's built artifact on a target (phone, host service, site); version, commit, checksum and target live in data. |
| `artifact`         | `project`                | One durable user-facing deliverable of a project (diagram, chart, document, idea, BMAD artifact) captured into content-addressed storage before publication; digest, media type, revision and provenance live in data, never paths or bytes. `created` was the sidecar's capture of an agent-written deliverable (no longer emitted since story 5.2: the sidecar sends an `artifact.create` command instead, 11.4.1); `published` is the artifacts skill pushing a page, file, folder, video or gallery to a host (MinIO projects/share, R2 video): entry URL, per-file digest manifest and publisher identity live in data. `delete` is the command that removes one artifact location on any of the four hosts and `deleted` the fact that it happened (11.4.2): host, name, the one locator the host needs and an object count live in data, never a URL, token or path. |
| `duty`             | `crank`                  | One Wingman duty session: from going on duty to going off. `data.duty_id` is the session and the envelope `correlationid`. |
| `value_report`     | `ticket`                 | Immutable graded, missing or abstained value-report disposition; `recorded` only. Registration is not producer activation. |
| `provenance`       | `ticket`                 | `recorded`: committed origin, root or parent assertion. |
| `lineage`          | `ticket`                 | `updated`: committed coherent workspace cut. |
| `start_decision`   | `ticket`                 | `recorded`: authority decision, distinct from provider outcome. |
| `parent`           | `ticket`                 | `observed`: native parent assertion from activity evidence. |
| `state`            | `ticket`                 | `observed`: native state transition from activity evidence. |
| `binding`          | `crank`, `ticket`        | `crank`: live session crank binding; `ticket.binding.recorded`: append-only session-to-ticket assertion. |
| `flag`             | `crank`                  | Crank red flag on one agent session: `drift` (the work stopped serving the goal) or `repeated_nudge` (crank's own message is not landing). `data.flag_id` is the row in the crank ledger. |
| `alert`            | `crank`, `genesis`       | `crank`: one line Wingman said to the operator about crank tabs (a tab waiting, finished, broken, waiting too long, or the focused tab's progress); the signals behind it live in data. `genesis`: one thing that needs the operator (a desk asked for help, a gateway failure, a private-content guard firing); `data.reason` and `data.severity` say which. |
| `flag`             | `crank`                  | One red flag crank raised on an agent session (`raised`): drift, or the same nudge repeated without effect. |
| `call`             | `telephony`              | One phone call on an operator line, from setup to hangup; recordings and voicemails are `call.recorded`. |
| `tick`             | `cron`, `krebs`          | `cron`: one UTC minute boundary fired by the Candybar heartbeat publisher; `tick:<unix_epoch_minute>` is both the ordering bucket and `data.tick_id`. `krebs`: one dispatcher run that finished, whether or not it changed anything. |
| `candybar`         | `cron`                   | One registered scheduled unit in the Candybar cron framework: registration (`created`/`updated`), real deletion (`deleted`, not archive/pause), invocation lifecycle (`invoked`/`completed`/`failed`), suppressed fires (`skipped`), and the `candybar.invoke` dispatch command. |
| `steward_task`     | `cron`                   | One Candybar steward task (enrich, fix, evaluate or refactor) for a registered candybar: `queued` -> `started` -> `completed` or `failed`; the `candybar.steward` command runs it (candybar `steward-contract.md`). `data` is the task; `ordering_key = candybar:<candybar_id>`, so a task orders with its candybar's facts. |
| `target`           | `watch`                  | One watched target (a person or organisation the operator keeps watch on): `detected` (an inbound message of any provider was matched to it) and `routed` (the sink filed or updated a ticket, only notified, skipped a duplicate, or failed). `data.watch_id` is the target's slug; `ordering_key = watch:<watch_id>`. |
| `implementation`   | `game`                   | Candidate: `started` once per canonical new-game implementation, not per retry, reservation or revision. |
| `pack`             | `game`                   | Candidate: `released`, one exact immutable pack/version/hash actually playable on verified channels, not upload/registration/deploy. |
| `app_launch`     | `project`                | Candidate: `recorded`, first actual native app startup per persisted installation + native bundle/version/final iOS build (§11.5). |
| `device`         | `project`                | One Android phone in mobile-deploy-hub's device Registry (test target): the `enroll` command, the `pair` command that first authorizes a phone over Wireless debugging, and the facts `enrolled` (the Registry accepted the add), `verified` (its identity was read back over adb and compared) and `collision` (its serial, udid or model clashed with a device already enrolled). `data.device_name` is the bucket key. |
| `concept_pool`     | `game`                   | Candidate: `breached` projects an existing complete low-water episode; never a competing threshold evaluator. |
| `item`             | `game`                   | Candidate: `created` once per new ready Thing landed in content main; registry status remains explicit and separate. |
| `memory`           | `reporting`              | Completed memory analysis report (`analyzed`), not a database operation. |
| `record`           | `memory`                 | Memory records retained or deleted by one operation. |
| `query`            | `memory`                 | Memory query recalled (returned results, never query content). |
| `bank`             | `memory`                 | Memory bank consolidated. |
| `mental_model`     | `memory`                 | A mental model refreshed. |
| `commit`           | `repo`                   | One locally recorded commit. |
| `push`             | `repo`                   | One remote-acknowledged push operation completed. |
| `nudge`            | `crank`                  | One session nudge sent or refused. |
| `service`          | `system`                 | Source-observed failure, restart, or confirmed OOM kill (§11.6). |
| `probe`            | `system`                 | One thing a host guard checks: `transitioned`, `notified` and the hourly `recorded` summary (§11.8). |
| `event`            | `system`                 | One message durably dead-lettered, not an inferred silent loss. |
| `attention`        | `agent`                  | One attention alert raised: an agent waits on a person. agent-hooks publishes it beside each `deckard.evt.attention` message, under the same id, and alone for an agent with no zellij pane. |
| `state`            | `agent`                  | An authoritative ASM edge transitioned; BB-51 owns emission. |

BB-53 additionally pairs existing `task`, `session`, and `status` with `audio`,
including `audio.task.start`; `artifact` with project also admits `published`
(a verified publication receipt, distinct from the existing `created` capture).
The finite mappings and payload meanings are [schema-derived inventory](../sdk/bb53/inventory.json).
New entities above have closed domain/action pairs in `BB53_PAIR_ACTIONS`;
`memory` is closed to its four registered entities.

The six r3 ticket routes are `bloodbank.evt.ticket.provenance.recorded`,
`bloodbank.evt.ticket.lineage.updated`, `bloodbank.evt.ticket.binding.recorded`,
`bloodbank.evt.ticket.start_decision.recorded`, `bloodbank.evt.ticket.parent.observed`,
and `bloodbank.evt.ticket.state.observed`. The obsolete design name
`bloodbank.session.ticket.bound` maps to `bloodbank.ticket.binding.recorded`; it
is not an alias route. Krebs owns the first four outbox facts. BB-101 owns both
native observations through signed Plane intake, using `actor_member_uuid` from
activity, not the integration identity. BB-33 owns certified native session ID,
incarnation, `turn_seq` and `submitted_at` (r3 §5.1–5.2). None of this allocates
an estimate field: the missing r3 §4 estimate payload remains a reported defect.

Ordering is `ticket:<ticket_key>` for provenance, start, parent and state;
`workspace:<workspace_key>` for lineage; `binding:<binding_key>` for binding.
Schema validation checks structure; `validate_envelope` also checks local
cross-field relationships. Neither proves a complete authority snapshot or a
provider event's authenticity. BB-101..107 remain gated until this allocation
lands, and all other named owner holds remain in force.

Entity additions follow the same PR-first rule as domains. A domain may not
emit an entity not paired with it here.

**Candybar invocation origin (BB-114).** The existing `cron.candybar.invoked`,
`completed` and `failed` payloads may carry `data.project`, a nonempty string
containing the canonical PJangler project ID. This additive revision-1 field
changes neither type nor subject. Omission means unknown or legacy, not an
explicit global classification; unknown is omitted, never encoded as null.
The producer may set it only from exactly one explicit registered
`project:<id>` tag whose ID PJangler validates against its canonical registry.
JSON Schema checks string shape, not registry membership. Never infer origin
from target, working directory, job name, steward, or an alias. Candybar owns
durable capture of known or unknown once per invocation, including retries and
terminal reconstruction. Before emitting the field, coordinate its typed models
and schema copies with the canonical schema and verify compatibility. This
source contract does not activate emission or change ticks or registration.

**`messaging` entities are platforms, on purpose.** In `messaging` the entity
segment names the chat platform (`messaging.email.received`,
`messaging.telegram.notified`, …) rather than generic `message` /
`notification` entities with the platform in `data`. A chat platform is the addressable channel a message
travels on, not a compute provider: it is not a §9 banned token, and the §10
rule (provider/CLI/model identity lives in `actor`) is about who *produced* an
event, not where a human message was *sent*. Splitting by platform lets each
platform's schema grow its own payload (email headers, Slack blocks) and lets
subscribers bind to `bloodbank.evt.messaging.<platform>.>`, or to
`bloodbank.evt.messaging.*.received` / `.*.notified` across every platform.
The action says what happened: `received` is a message, `notified` is an alert
that isn't one (mention, reaction, activity ping). A new platform is a new
entity row here plus a `received` and a `notified` schema; there is no
`data.platform` field. Ordering is `messaging:<platform>:<thread_id>` (§11.1),
never the agent-conversation `thread:` bucket.

Carrier texts follow the same rule, with the transport as the entity:
`messaging.sms.*`, `messaging.mms.*`, `messaging.rcs.*`,
`messaging.imessage.*` (there is no `data.channel` field). They moved here
from `telephony.message.*`, which is retired; telephony keeps calls. Unlike
chat platforms, carrier texts order per operator line (`line:<line>`), so a
conversation that switches between SMS and MMS, or falls back from RCS to
SMS, stays in one bucket. `bloodbank.evt.messaging.*.received` therefore
covers every inbound human message, texts included.

---

## 8. Action allowlists

### 8.1 Immutable event actions (past tense / past participle)

`created`, `resumed`, `started`, `ended`, `completed`, `failed`, `canceled`,
`generated`, `appended`, `received`, `sent`, `granted`, `denied`, `opened`,
`closed`, `spawned`, `exited`, `checked_out`, `requested`, `invoked`,
`recorded`, `triaged`, `updated`, `reached`, `resolved`, `reopened`, `corrected`, `report_linked`, `detected`,
`flagged`, `routed`, `breached`, `observed`, `clocked_in`, `clocked_out`, `enrolled`, `verified`,
`collision` and `mismatch` (the only nouns here, registered for `project.device` alone: `project.device.collision`,
an enrollment clashed with an enrolled device; `project.device.mismatch`, an enroll command's device identity
disagreed with the phone or the Registry; the validator refuses either for any other entity),
`delegated`, `raised`, `released`, `expired`, `skipped`, `notified`,
`revoked` (`billing.rule.revoked`: a rule was revoked; the rule's recording stays), `issued` (`billing.invoice.issued`: a statement was frozen on the ledger), `delivered` (`billing.invoice.delivered`: an issued statement was raised on a delivery rail),
`fired` (`cron.tick.fired`: the UTC minute heartbeat every candybar schedule keys off),
`queued` (`agent.invocation.queued`: the Hermes gateway durably claimed a command and it waits for a slot; `cron.steward_task.queued`: a steward task was accepted and waits for the steward; `audio.harvest.queued`: the harvest worker accepted a start command and waits for wax enrichment),
`published` (`audio.harvest.published`: a reviewed harvest was published as tickets),
`deleted` (`project.artifact.deleted`: the artifact-service removed one artifact location and tombstoned it; one fact per delete that changed something; `cron.candybar.deleted`: a registered unit was really deleted, not archived or paused, §13.1),
`detected` (`watch.target.detected`: an inbound message was matched to a watched target), `routed` (`watch.target.routed`: the watch sink acted on a detection),
`uploaded`, `transcribed`, `dispatched`, `replied`, `played` (the `audio.memo.*`
journey stages: a voice memo that is uploaded, transcribed, dispatched to an agent,
answered aloud, and played back on the device), `progressed` (`agent.invocation.progressed`:
a running turn said what it is doing, one interim assistant message), `detached` (`agent.invocation.detached`: a running turn outlived its lane's wall clock and gave its slot back instead of being stopped; not terminal), `narrated`
(`audio.memo.narrated`: one such progress line spoken aloud for the car while the memo's
turn still runs), `voiced` (`audio.memo.voiced`: one sentence-chunk of the reply rendered and
uploaded, so the car starts speaking before the whole reply is rendered; a reply short enough for one
file publishes one, chunk 1 of 1, when that file is up), `mirrored`
(`audio.memo.mirrored`: the phone's Earshot copy of the reply was dropped late, after `replied`)), `routed` (`audio.memo.routed`: the fast in-car conversation layer decided one turn; payload names `conv_id` and `action`), `delegated` (`audio.memo.delegated`: a confirmed brief from that layer was dispatched to an agent; payload names `brief_id`, `brief_sha256`, `command_id`).

BB-53 adds event actions `analyzed`, `retained`, `recalled`, `consolidated`,
`refreshed`, `refused`, `restarted`, `oom_killed`, `dead_lettered`, `transitioned`
(and uses `deleted` for `memory.record.deleted`). These are source contract registrations, not producer activation.

### 8.2 Command actions (imperative present)

`create`, `resume`, `start`, `end`, `complete`, `fail`, `cancel`, `generate`,
`append`, `receive`, `send`, `grant`, `deny`, `open`, `close`, `spawn`, `kill`,
`checkout`, `invoke`, `request`, `toggle`, `clock_in`, `clock_out`,
`enroll`,
`steward` (`cron.candybar.steward`: run one steward task for a candybar),
`publish` (`audio.harvest.publish`: publish a reviewed transcript harvest as tickets; event pair `published`),
`delete` (`project.artifact.delete`: remove one artifact location through artifact-service; event pair `deleted`),
`pair` (`project.device.pair`: authorize one phone for the hub's adb with a one-time code; no event pair, the reply is the outcome).

Pairing across kinds is by semantic intent, not lexical: command `start`
yields event `started`; command `kill` yields event `exited`; command
`checkout` yields event `checked_out`. The validator does not enforce the
pairing — schema review does.

---

## 9. Banned tokens in `type`

The following tokens MUST NOT appear in any segment of `type`:

```
claude, anthropic, copilot, github, openai, gemini,
cursor, opencode, amazonq, codex, ollama, llama, mistral
```

Add to this list in a PR if a new provider integration appears. The
validator's check is `tokens(type) ∩ banned_tokens == ∅`.

Also forbidden in `type`:

- The literal words `response`, `request` as the `action` segment (use the
  verb pair `received` / `sent`; the noun form `response` / `request` lives
  in the `entity` segment).
- Any thread/turn/session/process **ID** (IDs live in `subject` and `data`).

---

## 10. Where provider / CLI / model identity lives

Provider, CLI tool, and model name go in the envelope's `actor` extension
object:

```json
{
  "actor": {
    "type": "agent_cli",
    "agent_id": "bloodbank.agent.claude",
    "cli": "claude",
    "provider": "anthropic",
    "model": "claude-sonnet-4.5"
  }
}
```

```json
{
  "actor": {
    "type": "agent_cli",
    "agent_id": "bloodbank.agent.copilot",
    "cli": "copilot",
    "provider": "github_copilot",
    "model": null
  }
}
```

`actor.type` is open-ended (`agent_cli`, `agent_api`, `operator`, `service`,
`scheduler`). `actor.provider` and `actor.cli` are free-form strings — the
banned-token rule applies to `type`, NOT to `actor.*`.

The existing CloudEvents `producer`, `service`, `domain`, and `source`
fields continue to apply per `cloudevent_base.v1.json`. Conceptually:

- `source` — origin URI of the producer (e.g. `urn:33god:agent:claude-code`).
  Provider names are allowed here because `source` is a free-form URI.
- `producer` — canonical producer name (e.g. `claude-code`, `copilot-cli`).
- `actor` — who/what generated this fact, normalized for downstream agnostic
  consumption.

### 10.1 Provider identity of an inbound message (`x-sender`)

Inbound messages name their sender in provider-specific places: an email
schema keeps it in `data.sender.handle`, a carrier text in `data.from`, a call
in `data.from`. So that a consumer can match a sender without knowing the
provider, every inbound schema carries a top-level `x-sender` annotation (a
JSON Schema annotation keyword that validators ignore) saying where the sender
lives: `handle_paths` (dotted paths into the envelope, for example
`data.sender.handle`), `name_paths`, `thread_path`, `text_paths` (empty when
the event has no text), `time_path`, `inbound_when` (`{"path": ..., "equals": [...]}`
for types that carry a direction, `null` for types inbound by definition) and
`handle_kinds` (`email`, `e164`, `label` or `platform_user`: what the handle may
look like). `matched_on.kind` on `watch.target.detected` records either one of these
four sender-handle kinds or `subject` for a topic target: the latter is a
casefolded phrase matched in an email subject, not an `x-sender` handle kind.
The topic matcher checks the email channel and optional sender-domain fences
before publishing; handle matches still take precedence for the same target.

Every `messaging.*.received` schema and the inbound `telephony` types
(`call.ended`, `call.recorded`, `transcription.completed`) MUST carry one; every
path must resolve to a property of the schema's `data`, and a type whose `data`
has a `direction` MUST set `inbound_when`.

The consumer is the `watch` domain (`watch.target.detected`): it reads `x-sender`
from the schemas directory at runtime and matches the extracted handle against
every watched target. Adding a provider therefore means adding `x-sender` to
that provider's inbound schema and nothing else; every existing watch picks the
provider up. `ops/smoketest/smoketest-watch-contracts.py`
(`mise run smoketest:watch-contracts`) fails when a `messaging.*.received`
schema or a listed telephony inbound schema lacks a valid `x-sender`.

---

## 11. Required envelope fields beyond the CloudEvents base

In addition to everything required by `bloodbank/schemas/_common/cloudevent_base.v1.json`:

| Field             | Applies to            | Required? | Notes                                                                         |
| ----------------- | --------------------- | --------- | ----------------------------------------------------------------------------- |
| `kind`            | event, command, reply | yes       | One of `event`, `command`, `reply`. Subject kind marker MUST match.           |
| `actor`           | event, command        | yes       | Object per §10. Replies inherit the actor of the command they answer.         |
| `ordering_key`    | event                 | yes       | Stable string ordering bucket. See §11.1.                                     |
| `command_id`      | command               | yes       | Unique command identifier. Same value across retries.                         |
| `idempotency_key` | command               | yes       | Stable key for the command's effect. See §11.2.                               |
| `delivery`        | command               | yes       | Always `single_consumer` for v1.                                              |
| `correlationid`   | event, command, reply | yes       | Already required by base. For commands, equals `command_id` when root-issued. |
| `causationid`     | event, command, reply | yes       | Already required by base. For replies, equals the originating `command_id`.   |

An agent that writes an envelope by hand sends it with `core.nats_publish.publish`. That call fills in
what the subject or another header already says (`specversion`, `id`, `subject`, `time`, `correlationid`,
`service`, `domain`, `kind`, `ordering_key`, and the `hermes-agent:` prefix of a desk's `producer`) and
raises before it connects when the sender or the data is missing. It never changes a value the sender
wrote. `bb emit` is still the shorter way to send one event.

Schema validation enforces JSON Schema `date` and `date-time` formats. Invalid
calendar dates and non-RFC 3339 timestamps fail validation; the `format`
keyword is not documentation-only.

### Agent and conversation event project attribution (BB-116, BB-117, BB-131)

For every `bloodbank.agent.*` **event**, `project` and `project_kind` are paired top-level CloudEvents extensions, not members of `data` or `actor`. Both are **required on every agent event whose `time` is 2027-01-01 or later**. An event dated before that may omit both, so saved 2026 bytes replay unchanged. The cutoff is UTC midnight. A `time` written with another offset gets up to a day of leeway, always towards accepting it, because a JSON Schema pattern cannot compare instants. If either appears, both must appear, and neither may be null or blank.

`project_kind` is one of `project`, `domain`, `agent`, `directory`, or `service`. For the first three and `service`, `project` is a canonical lowercase ID of 1–128 ASCII letters, digits and internal hyphens (no leading or trailing hyphen). For `directory`, it is an absolute path (POSIX, Windows drive-rooted or UNC). Schema validation checks representation, not registry membership or path existence.

Examples: `{"project":"bb","project_kind":"project"}` and `{"project":"/tmp/work","project_kind":"directory"}`. On a pre-2027 event, omission means attribution is unavailable, not that no identity exists. The rule binds producers: consumers, Candystore included, must not reject or dead-letter an otherwise valid event solely for omission. Paths, agent names and service names must not become Prometheus labels.

`bloodbank.conversation.*` events take the same pair under the same rules, with one difference: there the pair is still **optional**, with no cutoff date. Without it, the prompt and the reply of a turn done in a scratch clone were filed under no project while the tool calls they caused were filed correctly (BB-131). `conversation.turn.annotated` and `conversation.signal.detected` are facts about an existing turn, so they copy that turn's pair and resolve nothing.

Producers never ask a caller for the project: they resolve it with `services/agent-hooks/core/attribution.py`, or fall back to their own service name. Producers and their status: `docs/BB-119-producer-inventory.md`. Do not rewrite historical events. Commands and all other domains are unchanged.

### 11.1 `ordering_key` rules

`ordering_key` is a deterministic string that places this event into a total
order with siblings on the same logical entity. Convention:

```
thread:<thread_id>               # agent conversation (conversation.turn.*); not messaging
turn:<turn_id>
invocation:<invocation_id>
session:<session_id>             # agent CLI session (was cli_session)
process:<process_id>
multiplexer:<multiplexer>:<session> # system: every fact of one multiplexer session (multiplexer.failed, the multiplexer.resume command, multiplexer.resumed); e.g. multiplexer:zellij:Workspace
transcription:<transcription_id>
usage:<usage_id>
allowance:<provider>:<account_id>:<window>
file:<sha256(file_path)|file_id>
memo:<memo_id>                   # audio.memo.*: every stage of one voice memo journey
earshot:<event_id>               # audio.earshot.*: one dropped sound file, event_id = uuid5(NAMESPACE_URL, "s3://earshot/" + key)
sync:<run_id>                    # finance: one tiller sync run
account:<account_id>             # finance: per-account transaction/paycheck order
transaction:<txn_id>
subscription:<series_id>         # finance: recurring-series lifecycle incl. zombie strikes
projection:liquid                # finance: single household-wide projection bucket
clock:<clock_system>:<principal> # attendance: one worker/system time-clock state bucket
duty:<duty_id>                   # crank: every fact of one Wingman duty session (duty.*, alert.raised)
binding:<binding>                # crank: every fact of one session crank (binding.created, binding.ended, flag.raised); binding = crank-<cli>-<sid8>-<pid>
approval:<approval_id>           # genesis: one approval request and its outcome (approval.requested, then granted|denied|expired)
alert:<alert_id>                 # genesis: one alert (alert.raised)
tick:<tick_id>                   # cron: the minute heartbeat itself (tick_id = tick:<unix_epoch_minute>)
candybar:<candybar_id>           # cron: every lifecycle fact of one registered candybar, its steward tasks included
attention:<correlationid>        # agent.attention.raised: every alert of one agent session
krebs:tick                       # krebs: every dispatcher run (krebs.tick.completed); runs never overlap
krebs:<ticket_ref>               # krebs: every decision about one ticket (krebs.decision.recorded), e.g. krebs:BB-54
watch:<watch_id>                 # watch: every detection and routing outcome of one watched target
evaluation:<evaluation_id>       # evaluation: every revision of one classifier cycle and every operator assessment of it
project:<project_slug>           # project: one bucket per pjangler project; activity audiences and deployments share it
device:<device_name>             # project.device.*: every enrollment fact of one device in mobile-deploy-hub's Registry (a device belongs to the hub, not to one project)
<resource.kind>:<resource.id>    # a command that carries a one-time secret handle (docs/contracts/ephemeral-secret-ingress.md): what its scope names, e.g. android_adb_pairing_service:adb-<serial>-<suffix>
call:<call_id>                   # telephony: every event of one phone call, recording and transcript included
line:<line>                      # messaging carrier texts (sms/mms/rcs/imessage) on one line ("cell", "imessage" or a Telnyx E.164)
messaging:<platform>:<thread_id> # messaging: one platform-native thread; a threadless notified alert uses its notification_id
invoice:<client>                 # billing: every invoice fact of one client (billing.invoice.*); `invoice:unverified` while the command was refused before its client was proven
task:<repo>:<ticket_id>         # workflow.task.failed of a ticket lifecycle lane: <repo> is the repo slug (else the board id), so a failure orders with the ticket's other task facts
workflow:<workflow_id>:<execution_id> # workflow.task.failed with no ticket known (a trigger-only failure, or a lane that never reached a ticket): one bucket per workflow run
ledger:<client>                  # billing: every other ledger fact of one client announced by Milkshake (billing.rule.*, billing.cost.recorded, billing.snapshot.sent, billing.line_item.updated) and the outcome of each palette command (billing.farm_command.*), so an outcome orders with the ledger facts it caused; `ledger:global` for a fact of no client (`billing.transaction.*` use `ledger:global`: AAI's bank is no client's), including a `farm_command` event refused before its client was proven (the claimed client is unverified, so it must not name a bucket; `invoice:unverified` stays for the `billing.invoice.*` family). Invoice issued/delivered use `invoice:<client>` so one client's invoice facts stay in order.
```

BB-34 contracts add `game:<project_slug>:<aggregate>:<id>` for the
implementation, concept_pool, item or pack aggregate; project app launch uses
`project:<slug>:installation:<uuid>` (§11.5).

Pick the narrowest bucket that captures the event's natural ordering.
A `conversation.message.appended` uses `turn:<turn_id>`. A
`cli.stdout.appended` uses `process:<process_id>`. An
`audio.transcription.completed` uses `transcription:<transcription_id>`,
and every `audio.intake.detected` extracted from that transcript shares the
bucket so the intakes order after the completion that caused them;
an `audio.file.received` uses `file:<sha256(file_path)>` so re-detections
of the same artifact form a stable bucket. Every `audio.memo.*` stage uses
`memo:<memo_id>`, where `memo_id = uuid5(NAMESPACE_URL, "s3://holocene-auto/" + key)`. A `project.activity.recorded`
uses `project:<project_slug>` — the slug from the project's `.project.json`
— never `activity:<slug>`; the bucket names the aggregate, not the entity.
A `project.artifact.created` or `project.artifact.published` event uses the
same `project:<project_slug>` bucket: the artifact is a fact of the same
aggregate.
An `llm.usage.recorded` event uses `usage:<usage_id>`, and an
`llm.allowance.observed` event uses
`allowance:<provider>:<account_id>:<window>` so retries and observations for
one account window form a deterministic sequence.
An `llm.task.annotated` event uses `task:<root_ref>` (a ticket key such as `AAI-123`, or
`session:<session id>`), one bucket per root task.

`llm.usage.recorded` grows by additive optional objects, never a new schema
version (`schema_version` stays 1, `dataschema` stays `versions/1`). `data.usage.input_estimated`,
`data.attribution` (the owner), `data.routing` (the model the caller named, the
mode `auto`/`free`/`explicit`, the strategy and its policy hash, the auto
decision's role, rung, tier, effort and id), `data.task` (task ref, subagent id,
parent session id; omitted when all are null) and `data.cost` (`usd` and its
`basis`: `upstream_reported`, `derived_quota`, `subscription`, `free`),
`data.ledger` (which request of which gateway ledger the row is: the only certificate of a logical request,
`request_id` is not one) and `data.work` (the session, turn and dispatch ticket the request named) are the
cases so far. An exporter attaches an object only when the ledger row has the
data, so an event published without it keeps its exact bytes and event identity.
Task refs and ids are references, never prompt text.

### 11.2 `idempotency_key` rules

For commands, idempotency is `<action>:<entity-scope>`:

```
agent.invocation.start : target:<target_agent_id>:command:<command_id>
cli.process.spawn      : cli_session:<session_id>:cmd:<sha256(args)>
agent.tool.invoke      : invocation:<invocation_id>:tool_call:<id>
billing.invoice.generate : client:<client>:command:<command_id>
billing.cost.receive   : client:<client>:command:<command_id>
billing.cost.close     : client:<client>:command:<command_id>
billing.rule.cancel    : client:<client>:command:<command_id>
billing.payment.receive : client:<client>:command:<command_id>
billing.snapshot.send  : client:<client>:command:<command_id>
billing.transaction.receive : mercury_event:<event_id>:command:<command_id>
cron.candybar.invoke   : candybar:<candybar_id>:tick:<tick_id>    # scheduled fire
                       : candybar:<candybar_id>:manual:<uuid>     # manual invoke
cron.candybar.steward  : <task_id>                                # one steward task (its row id)
system.multiplexer.resume : uuid5(NAMESPACE_URL, "bloodbank.system.multiplexer.resume:" + correlationid)
                       # derived by bin/bb-emit; the sentinel passes the failed event's
                       # correlationid, so every resume of one failure shares one key
```

`watch.target.*` events carry no idempotency key. Each has a deterministic
CloudEvents id, also sent as `Nats-Msg-Id`, over the namespace
`uuid.NAMESPACE_URL` (6ba7b811-9dad-11d1-80b4-00c04fd430c8): a detection is
`uuid5(NAMESPACE_URL, watch_id + ":" + dedupe_key)`, where `dedupe_key` is
`<source_type>:<message id or call id>` (the source type keeps `call.ended`
and `transcription.completed`, which share a `call_id`, apart), and a routing
outcome is `uuid5(NAMESPACE_URL, detection_event_id + ":" + action)`.

The id makes a republish of the same fact recognisable; it does not by itself
deduplicate. JetStream drops a repeated `Nats-Msg-Id` only inside the stream's
duplicate window (`BLOODBANK_EVENTS` sets none, so the 2-minute default), a
near-duplicate source delivery with a different message id gets a different
`dedupe_key`, and a redelivered detection that yields a different `action`
gets a different routed id. Producers and consumers therefore also dedupe on
`id` (detections) and on the detection id (outcomes) in their own state; the
sink records the first outcome per detection and publishes at most one
`routed` event for it. The envelope validator enforces
`ordering_key == "watch:" + data.watch_id` and `causationid` equal to
`data.source_event_id` (detected) or `data.detection_event_id` (routed).

A retry of the same command MUST present the same `idempotency_key`. Bloodbank
deduplicates on `(idempotency_key, command_id)` before forwarding.

### 11.3 Portfolio payload lineage (retired)

The `portfolio` domain was retired in BB-78 (33GOD I-15): it had no producer
and no consumer. Its schemas, validator branch and smoketests are gone, and
`portfolio` is no longer in `ALLOWED_DOMAINS`. History:
[`portfolio-orchestration-contracts.md`](portfolio-orchestration-contracts.md).

### 11.4 Project activity audience rule

`bloodbank.project.activity.recorded` carries its audience in
`data.audience` (`internal` | `external`), never in the type: §5 makes the
action a past-tense verb and §7 makes the entity a noun, so an adjective
cannot be an address. One type, one schema, one ordering bucket
(`project:<slug>`); consumers that want only client-safe reports filter on
`data.audience == "external"`, exactly as they filter on `actor.provider`.

The schema and `assert_project_invariants` (validate.py) together enforce:

- `ordering_key == "project:" + data.project.slug`
- `correlationid == data.generator.run_id` (one skill run is one correlation;
  the internal and external events of a run share it)
- `data.window`: `end > start`, `duration_seconds == end - start`,
  `basis == cap_24h` ⇒ 86400 s, `basis == previous_report` ⇒
  `previous_event_id` is the prior event of the SAME audience
- `data.tokens`: every `by_agent` bucket sums, and `total` is the sum of buckets
- `audience == external` ⇒ `sources` and `tickets` are absent, and
  `report.title|raw|markdown` contain no `<identifier>-<n>` ticket key,
  no commit sha, no absolute workstation path; `report.html` contains no ticket key
- `audience == internal` ⇒ `sources` and `tickets` are present

Hygiene inherited from `reporting`: no credentials, no stderr dumps, no
absolute filesystem paths anywhere in `data`; `additionalProperties: false`
at every level.

`bloodbank.project.deployment.completed` / `.failed` share only the bucket
rule (`ordering_key == "project:" + data.project.slug`), `data.schema_version == 1`
and the path hygiene above; `assert_project_invariants` skips the window,
token and audience rules for them. `data.summary` is the one line a
notification shows.

`bloodbank.project.device.enrolled` / `.verified` / `.collision` / `.mismatch` (mobile-deploy-hub
device enrollment, MOBI-8 and MOBI-60) name no project: a device belongs to the hub's Registry.
They carry no `data.project` and no `data.schema_version` (the revision is `schemaref`
`.v1`), and `assert_project_device_invariants` binds the bucket instead:
`ordering_key == "device:" + data.device_name`, which `bb-emit` derives by itself, plus
the path hygiene above. `data` is `additionalProperties: false`: `enrolled` carries
`device_id`, `device_name`, `host`, `timestamp` and, when known, `model`, `serial`,
`udid`; `verified` carries `device_id`, `device_name`, `timestamp`, `result`
(`success|failure|warning`), `details` (what the phone reported) and `errors`;
`collision` carries `device_name`, `timestamp` and `collisions[]` (`type`
`serial|udid|model`, `value`, `existing_device_id`, `existing_device_name`,
`severity`); `mismatch` carries `device_name`, `timestamp`, `command_id`, `against`
(`device`: the adb readback differs from the command; `registry`: the phone verified but the
Registry record differs), `mismatches[]` (`field` `model|serial|name|host`, `expected`,
`observed`, null when absent) and, when known, `device_id` and `host`. A mismatch answers one
enroll command: `causationid == data.command_id`, the command's correlation, and producer
`mobile-deploy-hub`. Never a pairing code, credential or stderr dump.

`bloodbank.project.device.enroll` (MOBI-60) is the command any producer sends to
enroll a device (Holocene first, HOLOC-83), on `bloodbank.cmd.project.device.enroll`;
the hub's `mobile-deploy-hub-enroll` durable answers on
`bloodbank.rpy.project.device.enroll`. Command and reply share the one schema
`schemas/bloodbank/project/device.enroll.json` (contract release 1.0.0 = `.v1`).
Scope is authorized-only: the device must already be authorized for adb on the hub
host, and both payloads are closed (in the schema and in `_assert_project_device_enroll`,
so the stdlib publish path refuses a pairing code too; the pairing journey is MOBI-82).
Command data: `platform` (`android|ios`), `device_name`, `requested_by`, and for
android `model` + `serial`; optional `display_name`, `host`, `why`, `udid` (ios),
and `kind` (`phone|tablet`). Omitted `kind` remains valid and follows legacy hub
behavior. Failed `kind_conflict` replies carry `error.stored_kind` and
`error.requested_kind`, each `phone|tablet`; those fields are not used for other
errors. The kind selection does not change the idempotency key. Before any
producer sends these fields or conflict replies, coordinate and verify that the
hub's strict schema and stdlib validator copies accept them; source availability
alone is not deployed availability. This contract does not activate a producer.
The envelope id is the `command_id`, the correlation defaults to it, and
`idempotency_key = uuid5(NAMESPACE_URL, "bloodbank.project.device.enroll|<platform>|<device_name>|<serial>|<udid>")`;
`bb-emit` derives all three. A reply comes from `mobile-deploy-hub`, is caused by its
command (`causationid == data.command_id`) and has the id
`uuid5(NAMESPACE_URL, "bloodbank.project.device.enroll|reply|<command_id>|<state>")`, so a
replayed reply carries the same id. States: `pending` (interim), `confirmed`
(`device_id`, `already_enrolled`), `failed` and `unavailable` (`error.code`,
`message`, `retryable`; iOS is always `unavailable`/`platform_unavailable`). A refused
enrollment emits no fact, except an identity mismatch: a `failed` reply with
`identity_mismatch` whose `event_ids` name the `device.mismatch` fact it caused (and a
`device.verified` failure when a Registry record already holds the device). A consumer holds
each inbound command to `bb verify-envelope --schema` (the contract plus the JSON Schema)
before it records anything, so an invalid first command never claims its correlation and a
corrected command under the same correlation is acted on. Both kinds bucket
on `device:<device_name>`. The hub acts on a command at most 900 s after its `time`
and answers `failed`/`expired` past it (docs/command-staleness.md).

`bloodbank.project.device.pair` (MOBI-82) comes before `enroll` for a phone that adb does
not know yet: it pairs the phone over Wireless debugging and does nothing else. It is the
first command on the `bb-ephemeral-1` profile
([contract](contracts/ephemeral-secret-ingress.md)), so the six-digit code is never in a
command, a reply or a file. `bb-emit --secret-tty` or `--secret-stdin` hands the code to the
live hub and puts only a one-time handle in `data.secret_ref`. `data.scope` says what to
pair: operation `wireless_pair`, the `android_adb_pairing_service` whose id is the mDNS
instance name the phone advertises while its pairing dialog is open (`adb-<serial>-<suffix>`), and the `address` and
`port` that `adb mdns services` lists for it. The hub compares them as text with what it sees
itself. Both payloads are closed, in the schema and in the stdlib publish path.

The reply has its own schema beside the command's,
`schemas/bloodbank/project/device.pair.reply.json`: a command on this profile cannot
describe its reply in the same document. Every such reply is `_common/ephemeral-reply.v1.json`:
`command_id`, `retryable`, and an `outcome` of `success`, `secret_unavailable` (nothing was
done; get a fresh code and send a new command), `execution_uncertain` (look at the phone's
real state first) or `command_conflict`. Its id is
`uuid5(NAMESPACE_URL, "<type>|reply|<command_id>|<outcome>")`. Neither carries a reason, a
device name or adb's output. After `success`, enroll the phone with a separate
`device.enroll`. This contract does not activate a consumer.

Any producer that must not lose or double a message can publish with `bb-emit --ack`:
the envelope goes through JetStream (`HPUB` with `Nats-Msg-Id` = the envelope id) and
bb-emit exits 0 only on a PubAck from the stream that holds the kind's subjects
(`BLOODBANK_EVENTS` for events, `BLOODBANK_COMMANDS` for commands and replies);
`--print-ids` then adds `stream`, `seq` and `duplicate`. `--id <uuid>` fixes an event's
envelope id before it is sent (commands use `--command-id`; device.enroll replies derive
theirs), so a producer that republishes after a crash sends the same fact, which
JetStream drops inside its duplicate window and a reader dedupes by id after it. The
enroll consumer publishes every reply and fact this way, each fact with
`uuid5(NAMESPACE_URL, "<fact type>|fact|<command_id>")`. Without `--ack` the publish is
a core `PUB` confirmed only by a PONG, as before.

`bloodbank.project.artifact.created` (LEGACY since story 5.2: no producer emits it; the
artifact-sidecar sends an `artifact.create` command, 11.4.1; the schema and validator
stay until Candystore's readers stop querying it) also shares only the bucket rule and the
path hygiene, plus artifact-specific invariants enforced by the same
function: every `content.ref` equals `sha256:` + its sibling digest
(`storage: "content-addressed"`, never a path or URL), a `render` twin (when
present) has a different digest from the canonical form, and
`envelope.causationid == data.origin.source_event.id` — the artifact fact is
caused by the agent event whose bytes were captured. `data.origin.basis` is
one of `agent_tool_write`, `conversation_reply_mermaid`,
`conversation_reply_delivered`, `project_activity_report`,
`operator_resolution`; attribution always
comes from the canonical pjangler registry or an operator resolution of a
held capture, never a guess. `project_activity_report` is the one basis whose
project is read from the source event itself (a `project.activity.recorded`
report names its own project, there is no working directory to attribute):
`origin.source_event.type` must be `bloodbank.project.activity.recorded` (and
that source type admits only this basis or `operator_resolution`), the
canonical form is the report markdown and `artifact.render` is the report's
self-contained HTML. Qualification is strict: a write qualifies only
with the full structural shape (path + full inline content, user-facing
media type, non-denied location) AND an explicit user-facing signal — a
producer delivery marker or a project producer-output tree (`_bmad_output/`,
`_bmad-output/`; evidence/logs/scratch/tmp excluded). Genuine binaries
(PNG/PDF) are captured only from explicitly delivered local files read under
operator-allowlisted roots, never from inline strings. The
bytes never travel in the event; they live in the sidecar's content-addressed
store before the event is published (docs/project-artifact-sidecar.md).

`bloodbank.project.artifact.published` is the publish fact of the `artifacts`
skill (`publish.py`, `video.py`). It is deliberately NOT `artifact.created`:
`created` is a deliverable the sidecar *captured* into content-addressed
storage out of an agent event (content ref, revision, `causationid ==
source_event.id`, closed capture-basis enum), while `published` is a
deliverable a publisher *pushed* to a host, a different fact with a different
payload (`entry_url`, a file manifest, no content ref, no causation chain).
One page can be both; neither implies the other. Producer is `artifacts-skill`,
service `artifacts` (or, for a fact `artifact-service` emitted after storing the
bytes for an `artifact.create` command, producer and service `artifact-service`;
see 11.4.1), `kind` `event`, schema
`schemas/bloodbank/project/artifact.published.json`. Besides the bucket rule
and the path hygiene, `assert_project_invariants` enforces:

- `data.artifact.host` is `minio-projects`, `minio-share`, `minio-private` or
  `r2-video`; `url_date` (YYYY-MM-DD) exists iff the host is `minio-projects`.
- `entry_url` is an https URL and is required for `minio-projects` and
  `r2-video`. It is FORBIDDEN for `minio-share`: share links are bearer
  secrets, so a share carries `share_token_sha256` (sha256 hex of the token)
  instead, and no string anywhere in `data` may contain an
  `s3.delo.sh/share/` URL. `share_token_sha256` is refused on other hosts.
  `minio-private` (story 5.1, bucket `artifact-private`, no anonymous access)
  has no address a reader could fetch: it carries no `entry_url`, no `url_date`
  and no `share_token_sha256`, and its kind is page, file or folder.
- `files` holds 1 to 255 entries, `path` relative (no leading slash, no `..`,
  unique), `sha256` hex (null only with an `etag`, for a backfill that did not
  re-read bytes), `bytes`, `media_type`.
- `file_count == len(files)`, `bytes_total == sum(files[].bytes)` and
  `manifest_sha256` recomputes: sha256 over the sorted lines
  `"<path> <sha256 or etag:<etag>>\n"`.
- Identity is deterministic so a republish dedupes: `artifact_id =
  uuid5(6f1b0c4e-3d2a-5b8e-9c71-a0b1c2d3e4f5, "host|project|url_date|name")`
  (`url_date` empty when absent) names the published location, and the
  envelope `id` is the uuid5 of the same string plus `|manifest_sha256`. A
  `minio-share` location appends `|<share_token_sha256>` to that string, in the
  `artifact_id` and in the `id` alike (the same bytes shared under a new token
  must not dedupe onto the old token's id); every other host's ids are unchanged.
  A `minio-private` location is `minio-private|<slug>||<name>`: no date and no
  token, so one capture path re-published supersedes itself.
  Identical bytes at the same location are the same event (JetStream
  `Nats-Msg-Id` and Candystore `ON CONFLICT` collapse it); changed bytes are a
  new event with the same `artifact_id`. `correlationid` is the event id unless
  the publisher runs inside an agent turn that exports one; `causationid` is
  null or a uuid.
- `data.origin`: `basis` is `skill_publish`, `skill_backfill` or
  `artifact_service`, `tool` is `publish.py`, `video.py` or `artifact-sidecar`,
  `machine` is the short hostname, `agent` `{cli, session_id, agent_name}` is
  best-effort, `published_at` is RFC 3339.
- Basis `artifact_service` holds exactly when the envelope `producer` is
  `artifact-service` (its `service` is then `artifact-service` too; otherwise
  `artifacts-skill` / `artifacts`) and `causationid` is a uuid, the `command_id`
  of the `artifact.create` command that caused the fact. Such a fact carries the
  command's `correlationid`, `actor.agent_id` `bloodbank.service.artifact-service`
  and the command's `origin.tool`, `machine` and `agent`.
- The share token never appears in a fact: no `share_token` key anywhere in
  `data` (only `share_token_sha256`), on top of the share-URL rule above.

`bin/bb-emit` derives the envelope `id` for this type from the payload, so
`bb emit --check --type bloodbank.evt.project.artifact.published` with the
payload on stdin passes. The valid sample envelope is
`services/agent-hooks/tests/fixtures/project.artifact.published.sample.json`;
the artifact-service flavour is `project.artifact.published.service.json`.

#### 11.4.1 `bloodbank.project.artifact.create` (command and reply), I-16

The one door for creating an artifact (architecture spine
`_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md`,
AD-1 to AD-8). A producer sends the command; `artifact-service`, the only writer
of artifact storage, stores and verifies the bytes, answers on the reply subject,
and emits the fact above. A new producer learns only this command; a new
destination only subscribes to the fact.

- Type `bloodbank.project.artifact.create`. Command: `kind` `command`, subject
  `bloodbank.cmd.project.artifact.create`, `delivery` `single_consumer`. Reply:
  `kind` `reply`, subject `bloodbank.rpy.project.artifact.create`. Both are
  `project` domain envelopes, so both carry `ordering_key project:<slug>` and
  `data.schema_version` 1. A reply has the same `type` as its command, and the
  validator resolves a schema by `type` only, so ONE file,
  `schemas/bloodbank/project/artifact.create.json`, holds `$defs.command_data` and
  `$defs.reply_data` and selects between them on `kind` (`_schema_path_for` is
  unchanged). There is no contract version token; `.v1` is the schema revision.
- **Command data** (`additionalProperties: false` at every level):
  `schema_version`, `project {slug, name}`, `artifact`, `options? {index,
  allow_link}`, `origin {tool, machine, agent?, requested_at}`.
  `artifact` is `{name, kind, audience, title?, entry, url_date | share_token,
  manifest_sha256, files[1..2000], video?, items?}`: `name` is
  `[a-z0-9][a-z0-9._-]*` (at most 200), `kind` is `page`, `file`, `folder`,
  `video` or `gallery`, `audience` is `internal`, `external` or `private`. **The host is
  derived and never sent**: `internal` means `minio-projects` for page, file and
  folder (and then `url_date`, the client's local date fixed at send, is
  required and `share_token` forbidden) and `r2-video` for video and gallery
  (below); `external` means `minio-share` (and then a 16-64 hex `share_token` is
  required and `url_date` forbidden); `private` means `minio-private` (and then
  neither `url_date` nor `share_token` is sent). An `external` video or gallery
  is refused by schema and validator ("external video"), and so is a `private`
  one ("private video"). Each file
  is `{path, sha256, bytes, media_type}` plus EXACTLY ONE of `inline {encoding
  utf8|base64, data}` or `ref` (`"sha256:" + sha256`, a claim check into the
  staging bucket). A path is relative: at most 512 characters, no leading slash,
  no `..`, `.` or empty segment (so no `a//b` and no trailing slash), no
  backslash, no control character and no newline. `entry` is one of the
  `files[].path` values. `manifest_sha256` is the
  sha256 over the sorted lines `"<path> <sha256>\n"` and is recomputed.
- **The artifact-sidecar as a producer (story 5.2).** `origin.tool` `artifact-sidecar`, audience
  `private`, `causationid` the source agent event id (and `correlationid` that event's when it is a
  uuid), `actor.agent_id` `bloodbank.service.artifact-sidecar`,
  `source` `urn:33god:service:artifact-sidecar`. Files are always inline (the sidecar does not stage); a
  capture that does not fit one command is held, never truncated. `command_id` is minted once and is the
  envelope `id` and the `Nats-Msg-Id`; a resend (header `Bb-Resend: <n>`) is the status query, answered by the
  same reply. The sidecar keeps no durable on BLOODBANK_COMMANDS: the reply subject and the other clients'
  commands (its dedupe feed against a `publish.py` run of the same bytes) are core subscriptions.
- **Size.** The compact JSON of the whole command (`separators=(",", ":")`,
  `ensure_ascii=False`, UTF-8) is at most 524288 bytes (512 KiB, AD-8); a client
  inlines files smallest-first and stages the rest as refs. The validator does
  not re-hash inline bytes: the service does (`digest_mismatch`).
- **Video and gallery (story 3.1, AD-4a).** Kind `video` or `gallery` with
  audience `internal` has host `r2-video` (R2 behind `https://v.delo.sh/<token>/<name>`)
  and adds `artifact.video {title (1..300), description? (0..1000), poster?
  {ref} | {at_seconds 0..86400}, captions? {ref, lang?}, indexable?, burn_title?,
  encode? auto|always|never, token (16-64 hex), token_source
  existing|minted|explicit}`; a gallery also carries `artifact.items[2..26]
  {path, label (1..120), notes? (0..1000)}`. Rules, all checked by both gates
  unless marked stdlib-only: `url_date`, `share_token` and `artifact.title` are
  not sent (the title travels in `video.title`); `video` and `items` exist only
  on their kinds, and a video has no `items`; every file carries `ref`, never
  `inline` (the service re-hashes the staged source). A video's `files[]` is
  exactly the entry (the source) plus the files `poster.ref` / `captions.ref`
  name, two different files and neither the entry (stdlib-only). A gallery's
  `files[]` paths are exactly the `items[].path` set, unique, with `entry ==
  items[0].path` (stdlib-only), and its `video` has no `poster`, `captions` or
  `burn_title`. `token_source` is provenance: a rerun of an unchanged source
  resolves `existing` where the first run `minted`. `captions.lang` is the caption file's BCP-47
  tag (2-3 letter language plus up to seven `-` subtags, at most 35 characters; shape only, not the
  registry): the player page's `<track srclang>` and its menu label (`pt-BR` shows as `Portuguese
  (pt-BR)`). Absent means `en`/`English`, and an absent `lang` leaves the key exactly as before
  (a given one moves it, like every other option).
  `bb contract` and `bb emit --check` accept these. The live artifact-service
  serves both (stories 3.2 to 3.4): it encodes on the heavy lane, writes R2,
  purges the Cloudflare edge and answers with `entry_url`
  `https://v.delo.sh/<token>/<name>`. Only a unit started without the R2 and
  Cloudflare settings answers a valid video or gallery command `rejected` with
  code `kind_not_served` (permanent, nothing stored).
- **Private (story 5.1).** `audience: private` (page, file or folder) stores
  under host `minio-private`, bucket `artifact-private` (no anonymous grant: an
  anonymous GET answers 403), at `<slug>/<name>/`. The service verifies with an
  authenticated GET, writes no hubs, and answers and emits with no URL at all.
  The vault sink fetches it with its own read-only credential and writes a note
  with no link. `options.index` is accepted and ignored. The same slug and name
  re-published supersede one location rather than multiplying per day. Vault
  copies of a private artifact are dated by publish day (one dated folder per
  publish day; earlier ones are kept, since the vault sink never deletes).
- **Identity (AD-5).** `command_id` is a uuid4 minted once, identical on every
  resend, and equals the envelope `id` (it is also the NATS `Nats-Msg-Id`).
  `idempotency_key = uuid5(6f1b0c4e-3d2a-5b8e-9c71-a0b1c2d3e4f5,
  "<host>|<slug>|<url_date or ''>|<name>[|<share_token_sha256>]|<manifest_sha256>")`,
  the same formula as the fact's `id` with the share-token refinement above. The
  validator recomputes it from the payload and `bin/bb-emit` derives it, as it
  does for `system.multiplexer.resume`. **Video and gallery (host `r2-video`)**
  cover the source and the options instead: `idempotency_key = uuid5(NS,
  "r2-video|<slug>||<name>|<manifest_sha256>|<options_sha256>")`, where
  `options_sha256` is the sha256 of the UTF-8 canonical JSON (`sort_keys=True`,
  separators `(",", ":")`, `ensure_ascii=False`) of `{"video": <artifact.video
  minus token_source>}` plus `"items": <artifact.items>` for a gallery. So the
  source manifest and every `artifact.video` / `artifact.items` field (title,
  description, poster, captions, token, flags, labels) move the key, while
  `token_source` does not; `data.options` and a file's `media_type` or `bytes`
  do not. The service decides the token (a name keeps its URL; `url_changed` and
  `requested_url` on the reply say it kept another than the one sent), so for
  the duplicate check it judges a video by `dedupe_key`: the same formula with
  `video.token` also left out of the options. A rerun of the same source and
  options with a freshly minted token therefore answers `duplicate` with the
  name's own fact instead of encoding again. The key is NOT the fact's id there: the
  fact's `id` is the unchanged `project_artifact_published_ids` formula over the
  OUTPUT manifest (player page, encoded media, poster, captions), so two
  commands with different keys that yield the same outputs announce one fact, and
  the service's ledger maps key to fact ids. For page, file and folder the key equals
  the id of the fact the service emits (except a folder over 255 files: the
  fact's manifest stays capped at 255, so its id differs from the key). `correlationid` is the exported
  `BLOODBANK_CORRELATION_ID` or the `command_id`; `causationid` is the exported
  `BLOODBANK_CAUSATION_ID` or null (`bin/bb-emit` applies both defaults when
  `--correlation` / `--causation` are not passed).
- **Duplicate is judged against the location's current head, not history
  (AD-5).** The service keeps per location (`host|slug|url_date|name[|token
  hash]`) the `head_key` (the key currently live), `head_meta_sha256` (sha256 over
  `entry`, `title`, every `media_type` and `options.index`) and a `deleted`
  tombstone. A command is `duplicate` only when its key equals `head_key`, its
  meta digest equals `head_meta_sha256` and the location is not deleted. The same
  key with a different meta digest is applied (Content-Type, entry link and hubs
  are rewritten; the fact id is unchanged). A key equal to an OLDER head (A, B,
  then A again, or A again after a delete) is applied and answered `published`,
  never `duplicate`, because the URL would otherwise serve B under a duplicate
  receipt. For `r2-video` the ordering location is `r2-video|<name>` (the URL
  `<token>/<name>` does not depend on the project), and the head also stores
  `head_fact_id`, the fact the head answers a duplicate with.
- **Location identity (DW-21, DW-40, DW-41).** An existing location's identity
  is the ledger's, never the sender's. The location row stores the `slug`,
  project `name` and `artifact_id` of the project that first published it, and
  while the location is live every later command at it (create or delete) is
  answered, and its fact built, with that identity: `data.project`, the
  `ordering_key` bucket and `artifact_id` are the first project's, so a share URL
  (`<token>/<name>`) or an `r2-video` name published from a second project is ONE
  artifact. The same bytes from another project are `duplicate`; new bytes are a
  new event of the same `artifact_id`; a `deleted` fact and reply carry the id of
  the fact they retire. The reply's `idempotency_key` stays the sending command's.
  A deleted location is free again (the next sender claims it), a row that
  predates the identity columns and no fact names keeps the sender's identity,
  and `minio-projects` and `minio-private` locations hold the slug, so they never
  cross projects. A second project is mapped, not rejected: video.py takes its
  slug from the current directory, so rejecting would break republishing a URL
  from another directory.
- **Reply data.** `schema_version`, `command_id`, `idempotency_key`, `state`,
  `artifact? {artifact_id, host, kind, name, url_date?, entry_url?,
  share_token_sha256?, file_count, bytes_total, manifest_sha256}` (host
  `minio-private` carries none of `url_date`, `entry_url`, `share_token_sha256`),
  `event_ids?`, `indexes? {date_index_url, project_index_url}`, `error?
  {code, message, retryable}`, `url_changed?`. `artifact.host` is also
  `r2-video` and `kind` also `video`/`gallery` (host `r2-video` holds exactly
  for those kinds). An `r2-video` artifact requires `entry_url`, an https URL
  ending `/<token, 16-64 hex>/<name>` (the stdlib gate binds the name), and
  forbids `url_date`, `share_token_sha256` and `indexes`. `manifest_sha256`
  (with `file_count` and `bytes_total`) describes the REQUEST for every kind;
  a video fact's output manifest differs. `url_changed` (boolean) appears only
  with an `r2-video` artifact and says the service kept a different token than
  the command sent. A reply carries no `project` object: the
  `ordering_key` bucket is the only carrier of the slug. Envelope: producer and
  service `artifact-service`; `causationid` equals `data.command_id`;
  `correlationid` and `actor` are the command's. The validator recomputes
  `artifact_id` (the location) and, except for `r2-video` and `minio-share`,
  `idempotency_key` (location plus manifest) whenever `artifact` is present; a
  video key also covers options a reply does not carry, so the command binds it,
  and a share key is the sending command's own (see **Location identity**).
  A `minio-share` reply never carries `entry_url`
  or the token (only `share_token_sha256`); a `minio-private` reply carries no
  URL field at all; `indexes` accompany a `minio-projects` artifact only.
- **State machine.** `state` is `accepted` | `published` | `duplicate` |
  `superseded` | `rejected` | `failed`. Every state except `accepted` (an interim
  answer for the heavy lane only) is terminal. `accepted`, `published`,
  `duplicate` and `superseded` require `artifact`; `rejected` and `failed` may
  omit it (a command the contract refused may not yield one) and require `error`;
  `event_ids` appear for `published` and `duplicate` only, `error` for `rejected`
  and `failed` only. `rejected` is permanent (contract, digest mismatch or
  policy) and has `retryable: false`. `failed` is retryable by resending and is
  not sticky in the ledger: a resend of the same `command_id` re-runs the
  pipeline, while `published`, `duplicate`, `superseded` and `rejected` rows are
  final. `superseded` is answered only to a late send (below) older than the
  location's watermark that is not in the ledger.
- **`Bb-Resend` header (AD-12).** Commands for one location apply in JetStream
  stream-sequence order. `origin.requested_at` is consulted only for a command
  the client marked as a late send: the NATS header `Bb-Resend: <n>`, set on
  every send that is not the first attempt of the run that built it. A
  first-attempt command is never `superseded`, so a client clock running behind
  cannot swallow the owner's publish. The header is transport metadata, never part
  of the envelope.
- **Hygiene (AD-19).** No absolute filesystem path, presigned URL or share URL in
  any command, reply or fact string (inline file bytes are the artifact's
  content, not envelope metadata, and are not scanned). The share token appears
  in exactly one field, `command.data.artifact.share_token`; replies and facts
  carry `share_token_sha256` only, and a `share_token` key in either is refused.
- Fixtures: `services/agent-hooks/tests/fixtures/project.artifact.create.command.{inline,ref,share,video,gallery}.json`,
  `project.artifact.create.reply.{accepted,published,duplicate,superseded,rejected,failed,video.published,share.claimed}.json`,
  `project.artifact.published.{service,video}.json`. Tests:
  `test_project_artifact_create.py`, `test_project_artifact_published.py`,
  `test_bb_emit_artifact_create.py`, chained into `mise run smoketest:schemas` and
  `mise run smoketest:project-artifact-contracts`.
- Dry run: `jq .data services/agent-hooks/tests/fixtures/project.artifact.create.command.inline.json | bb emit --check --type bloodbank.project.artifact.create`
  prints `kind command`, subject `bloodbank.cmd.project.artifact.create`, schemaref
  `bloodbank.project.artifact.create.v1`, dataschema
  `apicurio://holyfields/bloodbank.project.artifact.create/versions/1` and the AD-5
  `idempotency_key`. The video flavour is
  `jq .data services/agent-hooks/tests/fixtures/project.artifact.create.command.video.json | bb emit --check --type bloodbank.project.artifact.create`:
  it prints the AD-5 video key (source manifest plus options), equal to the
  fixture's `idempotency_key`. `bb-emit` infers `kind command` for a 4-token `--type` whose
  action only a command may carry (`create`, `resume`, `invoke`, ...);
  `--kind` still overrides.

#### 11.4.2 `bloodbank.project.artifact.delete` (command and reply) and `bloodbank.project.artifact.deleted` (fact), I-16 AD-17

The delete half of the one door (story 5.3). A producer names an existing artifact
location; `artifact-service` removes its objects, tombstones the location and announces
the fact. No client deletes storage itself.

- **Command.** Type `bloodbank.project.artifact.delete`, `kind command`, subject
  `bloodbank.cmd.project.artifact.delete`, `delivery single_consumer`, `id == command_id`
  (uuid4, stable across resends), `ordering_key project:<slug>`, `schemaref
  bloodbank.project.artifact.delete.v1`, `dataschema
  apicurio://holyfields/bloodbank.project.artifact.delete/versions/1`. `data` is
  `{schema_version 1, project {slug, name}, artifact {host, name, url_date?, share_token?},
  origin {tool, machine, agent?, requested_at}}`, `additionalProperties: false` at every
  level, at most 512 KiB. **A delete sends `host`** (unlike create, which derives it): a
  delete names an existing location, and the location string starts with its host (AD-5).
  `host` is `minio-projects | minio-share | minio-private | r2-video`; `url_date` is
  required for `minio-projects` and refused elsewhere; `share_token` (16-64 hex) is
  required for `minio-share` and refused elsewhere. `idempotency_key =
  uuid5(NAMESPACE, "<location>|delete|<origin.requested_at>")`, the location being the
  AD-5 one (a share appends `sha256(share_token)`); the validator recomputes it. The same
  request time is the same command; a later one is a new command.
- **Reply.** Same `type`, `kind reply`, subject `bloodbank.rpy.project.artifact.delete`,
  `causationid == data.command_id`; ONE schema file, `artifact.delete.json`, selected on
  `kind`. `data` is `{schema_version, command_id, idempotency_key, state, artifact?,
  event_ids?, error?}` with `state` one of `deleted`, `absent`, `superseded`, `rejected`,
  `failed`. `artifact` is `{artifact_id, host, name, url_date?, share_token_sha256?,
  objects_deleted}` and is required for `deleted`, `absent` and `superseded` (a share is
  named by the token's hash, never the token). `event_ids` is present exactly when the
  state is `deleted`; `error` exactly when it is `rejected` or `failed` (a `rejected`
  error is not retryable).
- **Identity of what a delete retires (DW-40, DW-41).** The `artifact_id` of the reply and
  of the `deleted` fact is the ledger's id for the location (see "Location identity" in
  11.4.1), not a fresh uuid5 of the sending project: a share or `r2-video` delete sent from
  another project names the project that published it (`data.project`, the reply's
  `ordering_key` bucket) and the id of the `published` fact it retires, so a consumer joins
  create to delete on `artifact_id`. The command's own `idempotency_key` still follows the
  sender's slug. A delete of a location with no head names the sender's own id.
- **States.** `deleted`: objects were removed, or a live head existed with its storage
  already gone (`objects_deleted` 0); one fact. `absent`: nothing there or already
  deleted; no fact, but the watermark still moves so an older create resend cannot
  resurrect the location. `superseded`: a create or delete ordered after this one owns the
  location (AD-12: `Bb-Resend` with `requested_at` below the watermark, or a lower stream
  sequence than the head); nothing is deleted. `rejected contract_violation` and
  `rejected host_not_served` (an `r2-video` delete on a service with no video sink) are
  final; `failed` retries (delivery 20 ends in `retries_exhausted`).
- **Fact.** `bloodbank.project.artifact.deleted`, `kind event`, subject
  `bloodbank.evt.project.artifact.deleted`, `producer`/`service` `artifact-service`,
  `causationid` the command id, `id = uuid5(NAMESPACE, "<idempotency_key>|deleted")`.
  `data` is `{schema_version 1, project {slug, name}, artifact {artifact_id, name, host,
  url_date?, share_token_sha256?, objects_deleted}, origin {basis "artifact_service",
  tool, machine, agent?, deleted_at}}`. It carries no URL, no share token and no path.
  The vault sink never deletes on it: a delete leaves the vault copy, the pointer note and
  the projection row (AD-16).
- **Service.** One durable, `bloodbank-artifact-service`, with `filter_subjects [create,
  delete]`; a delete takes create's per-location lock and AD-12 watermark, so the two
  serialize per URL. It lists and deletes the location's objects (`r2-video`: every
  `<token>/` prefix the name ever held), queues the public URLs in a durable purge queue
  before deleting and purges the Cloudflare edge afterwards (a failed purge naks and the
  redelivery purges what is still queued), rewrites the hubs of a `minio-projects` page,
  sets the tombstone, then commits ledger row, fact and location in one transaction. A
  republish of the same bytes after a delete is applied and answered `published`, never
  `duplicate`.
- **Clients.** `video.py --delete NAME_OR_TOKEN` (`r2-video`) and `publish.py --delete
  NAME` (`minio-projects` by `--project`/`--date`, `minio-share` with `--share-token`,
  `minio-private` with `--private`) send this command, wait up to 120 s and print
  `{ok, state, command_id, name, objects_deleted}`; a timeout is `pending`, spooled and
  resent.
- **Fixtures and dry run.** `services/agent-hooks/tests/fixtures/project.artifact.delete.command.{projects,share,private,video}.json`,
  `project.artifact.delete.reply.{deleted,absent,superseded,rejected,failed}.json` and
  `project.artifact.deleted.{projects,video}.json`.
  `jq .data services/agent-hooks/tests/fixtures/project.artifact.delete.command.projects.json | bb emit --check --type bloodbank.project.artifact.delete`
  prints `kind command`, the subject, the `schemaref`, the `dataschema` and the
  recomputed key, equal to the fixture's `idempotency_key`.

---

### 11.5 BB-34 five-fact lifecycle contract

**Accepted and landed Bloodbank source, not proof of production activation.** The
existing scout `wf_0f5bd884-cdb` is completed (`2026-11-08T01:08:00.668Z`, all
four agents done); its findings were source discovery, not naming approval.
Bloodbank PM selected and accepted these five distinct facts, retaining the
local `concept_pool` name over the scout's proposed `concept_inventory`:

| Type | Subject |
| --- | --- |
| `bloodbank.game.implementation.started` | `bloodbank.evt.game.implementation.started` |
| `bloodbank.game.pack.released` | `bloodbank.evt.game.pack.released` |
| `bloodbank.game.concept_pool.breached` | `bloodbank.evt.game.concept_pool.breached` |
| `bloodbank.game.item.created` | `bloodbank.evt.game.item.created` |
| `bloodbank.project.app_launch.recorded` | `bloodbank.evt.project.app_launch.recorded` |

Five fact/entity addresses avoid discriminator-dependent consumer semantics and
unblock the product while dogfooding the platform and reusing narrow source
facts. The abandoned delivery-observation union is not registered. App launch
is a project/app fact, not a game, pack or deployment fact. Other project facts
keep their existing rules; app launch has its own schema, identity and ordering
exception (`project:<slug>:installation:<uuid>`), with no shared game payload.

Revision 1 uses matching `.v1` and `/versions/1` handles (§13). `GAME_ENTITY_ACTIONS`
and `ENTITY_DOMAINS` close the new pairs in both directions without rewriting
legacy pairings. `app_launch` pairs only with project and action `recorded`.
`bb contract --json` remains flat vocabulary, not a pairing list.

Exact payloads, stable UUID5 arrays/vectors, source boundaries, channel truth,
outbox/retry requirements and selected ntfy topic are specified in
[BB-34 producer contract](contracts/bb-34-tolt-producers.md). The namespace remains
`uuid5(NAMESPACE_URL, "https://33god.dev/bloodbank/game")`, including app launch
for continuity of this contract. Schema revision is not an address
or event-identity input. IDs are also `Nats-Msg-Id` and durable idempotency keys.

Original `data.observed_at` and immutable envelope `time` remain distinct from
broker/Candystore receipt time. Game payload lineage twins remain equal to their
envelope fields; app launch uses envelope lineage only. Root cause is explicit
null and self-causation is rejected. Retried envelopes are identical saved bytes,
not newly generated timestamps or refreshed supported channels.

The existing Forge `ltf.concept-low-water/1` UUID4 episode is authoritative:
complete <=5 (zero included) opens an episode; >5 rearms; unknown neither means
zero nor rearms. Bloodbank projects that fact, never adds a second detector.
The direct infra ntfy cutover prohibits dual pushes and retroactive notifications
for historical episodes. Monitoring's MONI-1 handoff reported topic `tolt`
accepted and configured with a labeled HTTP wiring check; it did not establish
phone subscription, wake or presentation. Ordinary family routing was installed
and enabled. The Forge-owned permanent fence, coordinated read-only ownership
mount and genuine low-water seam proof remain separate; BB-91 tracks the latter.
Direct infra remains authoritative until the replacement is proved.

---

### 11.6 BB-53 bounded emitter contracts

The [finite schema-derived inventory](../sdk/bb53/inventory.json) records all
28 requested facts, exact types, subjects, kinds, meanings, schema revisions and
SDK exports. [Owner adoption and monitoring obligations](contracts/bb-53-emitters.md)
include required sanitized Wax payload/envelope transformations (not direct
compatibility with current emitter bytes), the arbiter's initial `none` sentinel,
and canonical source identities. Only OOM attribution spans user/system/unknown
manager scope; MONI-3 failures stay user-scoped. These obligations
are part of this contract. No wildcard is an address. Hindsight operation names
map to provider-neutral `memory.record.retained`, `memory.query.recalled`,
`memory.bank.consolidated`, `memory.mental_model.refreshed`, and
`memory.record.deleted` (all prefixed `bloodbank.`). ASM maps to
`bloodbank.agent.state.transitioned`: an authoritative edge, not a second fold.
Existing `audio.task.exhausted`, `project.artifact.created` and
`system.multiplexer.failed` are different facts and remain unchanged, not aliases.

`system.service.*` counts distinct source observations, with 1–100 members per
batch, positive half-open source windows of at most 300 seconds, and at most
5 fixed redacted context lines of at most 200 characters each. Context is not
counted. Unknown attribution is explicit null; neither NRestarts nor archive
rows establish represented counts. The linked contract specifies disjoint
initial/summary membership, kernel victim versus oomd action units, durable
cursor/dedup/replay obligations, incident evidence and bounded privacy rules.

### 11.7 Container exits: `system.process.exited`

A container that stopped is published as `bloodbank.system.process.exited`
(subject `bloodbank.evt.system.process.exited`), whoever saw it. There is no
`service.container.exited`: `service` is not a domain, and a container is one
kind of process, named by `data.resource_kind: "container"` and
`data.runtime: "docker"`. Decided in BB-28.

- Producers: `docker-health-monitor` (`ops/publish/container_exit.py`) and
  `traefik-deathwatch`. Another monitor uses the same type with its own
  `producer`.
- `data.incident_summary` is the sentence an operator reads.
  `data.compose_file` is set when the container belongs to a Compose project
  and is null otherwise.
- `data.expected_exit: true` marks a container that nothing was going to
  restart (a one-shot job, a test container). An alert must check it: most exits
  are expected.
- It is not `system.service.failed`, `.restarted` or `.oom_killed` (§11.6).
  Those count what systemd or the kernel reported over a time window; this is
  one exit of one process.

### 11.8 Host guards: `system.probe.*`

A guard is a small program on its own timer that checks something and pages
when it breaks: `infra-doctor`, `infra-doctor-deadman`, `hermes-gateway-watchdog`.
Three facts, and nothing per healthy run (INFR-155):

| Type | When |
| --- | --- |
| `bloodbank.system.probe.transitioned` | One probe changed level (`from` and `to` are `OK`, `WARN`, `FAIL`; `from` may be `NEW`). |
| `bloodbank.system.probe.notified` | The guard paged and the level did not change: a reminder, a repair it started, a repair it gave up on. |
| `bloodbank.system.probe.recorded` | The guard's summary of its own runs, at most one an hour. `data.count` is the number of runs it stands for. |

- A page never waits for the bus. The guard picks the event id first, prints it
  in the page, writes the event to disk, and publishes after the check is done.
  While the bus is down events wait on disk, so `data.observed_at` can be
  earlier than the envelope `time`.
- `data.monitor` is the guard, `data.unit` its systemd unit, `data.probe` what it
  looked at. Ordering key: `probe:<monitor>:<probe>` (the summary uses
  `probe:<monitor>`).
- `data.incident_id` is the event that took the probe out of `OK`, and it is the
  `correlationid` of every event until the probe is `OK` again. `causationid` is
  the previous event of the same outage.
- It is not `system.service.*` (§11.6), which counts what systemd reported, and
  not `system.process.exited` (§11.7), one process that stopped.

---

## 12. Schema directory layout

Bloodbank schemas live under `bloodbank/schemas/` in this repo. The tree is
keyed by **domain**, not by contract version — §3.1 removed the version token
from the type, so there is no `v1/` or `v2/` tier to sort into:

```
bloodbank/schemas/
  _common/
    cloudevent_base.v1.json
    types.v1.json
  bloodbank/
    <domain>/
      <entity>.<action>.json
```

The `_common/*.v1.json` filenames keep their suffix on purpose: those are
JSON Schema documents with their own revision line (§13's `<n>`), not event
types. Everything under `bloodbank/<domain>/` is named for the fact it
describes and nothing else.

There are 24 live domains — `agent`, `attendance`, `audio`, `billing`,
`cli`, `conversation`, `crank`, `cron`, `curator`, `evaluation`, `finance`, `genesis`, `krebs`, `lifecycle`, `llm`,
`messaging`, `project`, `repo`, `reporting`, `review`,
`system`, `telephony`, `watch`, `workflow` — matching the active half of
`ALLOWED_DOMAINS` in `services/agent-hooks/core/validate.py`. A domain
directory appears when its first schema does.

Each schema:

- `$id` MUST be `https://33god.dev/schemas/bloodbank/<domain>/<entity>.<action>.json`.
- MUST `$ref` `../../_common/cloudevent_base.v1.json` — two levels up, not
  three. The `v<N>/` tier that made it three is gone.
- MUST set `properties.type.const` to the full 4-token type string.
- MUST set `properties.kind.const` to `event` or `command`.
- MUST set `properties.domain.const` to match segment 2 of `type`.

There is no provider-named subdirectory (for example,
`bloodbank/schemas/bloodbank/copilot/`) — provider identity does not shape
the schema tree.

BB-34 registered the `game/` schema directory. A landed contract alone is not
evidence of a deployed or active producer.

Runtime validator lookup (`services/agent-hooks/core/validate.py`) resolves
the schema root in this order:

1. `BLOODBANK_SCHEMAS_DIR` env var (canonical override).
2. `HOLYFIELDS_SCHEMAS_DIR` env var (backward-compat override).
3. Walk up from the source file to a directory containing both
   `docs/event-naming.md` and `schemas/` (this repo).
4. Sibling `holyfields/schemas/` (transitional fallback).
5. `$HOME/code/33GOD/bloodbank/schemas` / `holyfields/schemas` final fallback.

Run `mise run validate:schemas` to confirm the tree is internally
consistent (every `$id` unique, every `$ref` resolves).

---

## 13. `dataschema`, `schemaref`, and Apicurio keys

Following the new shape:

- `dataschema` — `apicurio://holyfields/bloodbank.<domain>.<entity>.<action>/versions/<n>`
- `schemaref` — `bloodbank.<domain>.<entity>.<action>.v<n>` (string)

The `<n>` in both is the schema revision described in §3.1, and it is the only
version number left in the contract. It is expected to move; the type and the
subject are not.

The Apicurio registry's artifact ID is the 4-token type string, not the
filesystem path. Holyfields' registration script (`scripts/register-schemas.sh`
or equivalent) uses the type as the key when uploading.

### 13.1 CAND-51 candybar registration and deletion

Governance: `t_ff84ad7e`, PM comment 72. Canonical review and landing precede
downstream mirroring and any publication; schema authoring is not emission
authorization. Both facts use `kind: event`, `domain: cron`, and exactly
`ordering_key == "candybar:" + data.candybar_id`.

That bucket is the one §11.1 already names for every candybar fact; the
validator now enforces it for these two types, v1 registrations included. All
446 registrations stored on 2027-01-01 satisfy it. `bb-emit` derives it when the
caller names no ordering key.

| Fact | Type | Subject | Schema handles |
| --- | --- | --- | --- |
| Registration (cron or finite) | `bloodbank.cron.candybar.created` | `bloodbank.evt.cron.candybar.created` | `apicurio://holyfields/bloodbank.cron.candybar.created/versions/<n>` and `bloodbank.cron.candybar.created.v<n>` |
| Real deletion | `bloodbank.cron.candybar.deleted` | `bloodbank.evt.cron.candybar.deleted` | `apicurio://holyfields/bloodbank.cron.candybar.deleted/versions/1` and `bloodbank.cron.candybar.deleted.v1` |

Registration has ONE canonical file, `schemas/bloodbank/cron/candybar.created.json`,
dispatching closed revision-conditioned branches. `data.schema_version`,
`dataschema`, and `schemaref` MUST agree exactly; unknown revisions fail.

- **v1 (cron), preserved:** required `schema_version: 1`, UUID `candybar_id`,
  lowercase slug `name`, string `description`, string-array `tags`, nonempty
  string `schedule`, boolean `noise`. Optional nonempty string `timezone`
  (default UTC) and boolean `enabled` retain their original allowances,
  including no new IANA lookup on v1. `dates` and unknown keys are rejected;
  `schedule` remains required.
- **v2 (finite only):** required `schema_version: 2`, the same required
  `candybar_id`, `name`, `description`, `tags`, `noise`, a nonempty `dates`
  array, and an actual IANA `timezone`; optional boolean `enabled`.
  `schedule` and unknown keys are forbidden. Each local wall time is exactly
  `YYYY-MM-DDTHH:MM` or `YYYY-MM-DDTHH:MM:00`: real calendar dates only,
  no offsets, Z, fractions, or nonzero seconds. Duplicate dates, including
  equivalent minute / `:00` spellings, fail. Runtime validation uses local
  zoneinfo lookup, never network schema retrieval.

No DST gap/fold resolution, past-date rejection, missed-date, pause, edit,
or settlement policy is chosen here. Those are exclusively owner gate
`t_7204a764`; accepting a wall-time representation is not selecting its
resolved UTC instant or authorizing a schedule. Downstream finite edits
must replace the schedule variant atomically, omitting the obsolete field:
cron keeps `schedule` and omits `dates`; finite keeps `dates` plus `timezone`
and omits `schedule`. `candybar.updated.json` remains byte-identical v1;
this decision does not introduce an updated revision.

Deletion v1 is a closed payload with ALL fields required:
`schema_version: 1`, UUID `candybar_id`, lowercase slug `name`, UTC RFC3339
`deleted_at`, `reason: manual | schedule_exhausted`, and
`last_invocation_id: UUID | null`. No last invocation means an explicit null,
not omission. `deleted_at` uses `Z` or `+00:00`, never a non-UTC offset.

**Producer obligations (not Bloodbank application implementation):** perform
real active-definition removal, retained identity/history/dedupe state, and
a durable deletion outbox entry in ONE transaction. Persist a stable envelope
UUID in that outbox. Commit before publishing; retries reuse that UUID.
A rolled-back deletion produces no fact. Archive/pause are reversible states,
not deletion. `schedule_exhausted` asserts the producer's owner-governed
settlement decision; elapsed wall time or publication alone does not establish it.

**Consumer and mirror handoff:** see [candybar-event-contract.md](candybar-event-contract.md)
for exact local lookup/revision handling, generator limits, and post-landing
copy/hash instructions. No `.v2.json` sibling or subject/type version token.

---

## 14. Canonical event sequence for an agent turn

For a single agent turn from any CLI (Claude, Copilot, Codex, future), the
normalized event sequence is:

```
bloodbank.conversation.thread.created         # only on first turn of a thread
                                                  # OR
bloodbank.conversation.thread.resumed         # if a known thread is reopened
bloodbank.agent.invocation.queued             # gateway-dispatched commands only: at durable claim, before waiting for a slot
bloodbank.conversation.turn.started
bloodbank.agent.invocation.started
bloodbank.agent.session.started               # agent CLI session (supersedes cli.session.started)
bloodbank.cli.process.spawned                 # CLI-backed paths only
bloodbank.cli.stdout.appended                 # 0..n; chunked
bloodbank.cli.stderr.appended                 # 0..n; chunked
bloodbank.llm.request.sent                    # protocol boundary
bloodbank.llm.response.received               # protocol boundary
bloodbank.agent.tool.requested            # 0..n
bloodbank.agent.tool.invoked              # 0..n
bloodbank.agent.tool.completed            # 0..n
bloodbank.agent.invocation.progressed     # 0..n; interim assistant messages, between the tool rounds
bloodbank.agent.invocation.detached       # 0..1; the turn ran past its lane's wall clock and runs on (late reply)
bloodbank.conversation.message.appended       # durable transcript record
bloodbank.agent.invocation.completed
bloodbank.conversation.turn.completed
```

Claude, Copilot, and Codex adapters MUST emit the same sequence; only
`actor.*` and payload details differ.

**Whose turn it is.** `agent.session.started`, `agent.session.ended`, `conversation.turn.started` and
`conversation.turn.completed` carry `harness`, `native_session_id` and `session_incarnation` in `data`: the
agent process that holds the session, `<pid>:<start time in clock ticks>`, or `uncertified` when it could not be
read. The two turn events also carry `turn_seq`, which counts the submits the hook hub accepted for that process,
and the turn's `submitted_at`. Both are absent when the process is `uncertified`, when the hub's time is not known,
and for a submit that arrived after a later one was counted. The terms are `krebs-i19-authority/3` §5.4.

---

## 15. Verifier checks

`ops/smoketest/smoketest-bloodbank-naming.sh` (`mise run
smoketest:bloodbank-naming`) is a stdlib verifier — no Docker — that walks the
§14 sequence for each emitter and asserts:

```
type matches §2 regex
type has exactly 4 dot-separated tokens
tokens[0] == "bloodbank"
tokens[1] in §6 domain allowlist
tokens[2] in §7 entity allowlist
tokens[3] in §8.1 for kind=event, §8.2 for kind=command
tokens ∩ §9 banned tokens == ∅
subject == "bloodbank." + {evt|cmd|rpy} + "." + tokens[1..4].join(".")
subject's kind marker matches envelope.kind
source, actor, subject, correlationid, ordering_key all present on every event
actor.cli ∈ {claude, copilot, codex, ...} per actual emitter
ordering_key is stable across events on the same entity
```

---

## 16. References

- [CloudEvents 1.0 spec](https://github.com/cloudevents/spec/blob/main/cloudevents/spec.md) — `type`, `source`, `subject`, duplicate detection via `source + id`.
- [NATS subject-based messaging](https://docs.nats.io/nats-concepts/subjects) — dot-hierarchy guidance.
- Source directives: `~/d/Inbox/Bloodbank ChatGPT Discussion 2.md` (2026-05-14).
- Repo conventions: `bloodbank/CLAUDE.md`, `bloodbank/compose/nats/streams.json`.

---
