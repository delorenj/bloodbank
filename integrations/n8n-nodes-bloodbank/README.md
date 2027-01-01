<div align="center">

<img src="assets/bloodbank.png" alt="Bloodbank" width="176">

# n8n Bloodbank nodes

Schema-backed publisher, consumer trigger, Plane webhook ingress, and
agent-fleet dispatch for the 33GOD Bloodbank NATS bus.

</div>

## Nodes

| Node | Group | What it does |
| --- | --- | --- |
| **Bloodbank** | output | Publishes a canonical event or registry-routed invocation command. Also usable as an agent tool. |
| **Bloodbank Trigger** | trigger | Starts workflows from events or single-consumer commands. |
| **Plane → Bloodbank** | transform | Verifies, normalizes, and publishes Plane webhooks. |
| **33GOD Agent Fleet** | output | Hands a ticket to the fleet agent that owns its board, and reports a failed lifecycle-lane run as a bus fact (**Report Lane Failure**). Also usable as an agent tool. |

Each node carries the Bloodbank mark as a light/dark icon pair, so the canvas
reads correctly in either n8n theme. Plane → Bloodbank adds an inbound arrow to
mark it as the edge where outside traffic enters the bus; 33GOD Agent Fleet adds
an outbound fan to mark it as the edge where work leaves for an agent.

## Bloodbank publisher

Event mode remains the default for existing workflows. Command mode publishes
`bloodbank.agent.invocation.start` to
`bloodbank.cmd.agent.invocation.start`. It requires a repository, non-empty
prompt, and retry-stable command UUID, then resolves exactly one eligible agent
from `~/.hermes/agents-registry.yaml`. Profile names remain inside the registry
and are never embedded in workflow data or the command envelope.

The finished command envelope is validated against the canonical JSON Schema
before a NATS connection is opened. Its generated idempotency key is scoped to
the resolved target and command UUID; malformed schemas, registry routes, or
command inputs therefore make zero transport attempts.

## Dropdowns

Every event and command list — trigger, publisher, fleet guard — renders one
shape, generated from the schema tree by `npm run codegen`:

    Repo · On Task Created (bloodbank.repo.task.created)
    Plane · On Ticket Created (plane.ticket.created)

`<Group> · <Label> (<value>)`: the group is the domain (or the provider, for an
alias), the label is derived from entity and action with acronyms kept upright
(CLI, LLM, PM, TTS, MCP), and the value in parentheses is exactly what the
workflow stores. A schema can override its label with a root-level
`"x-n8n-label"`. Descriptions drop the naming-contract boilerplate.

## Provider aliases

A provider alias such as `plane.ticket.created` is a filter over a canonical
event, not an event of its own: it subscribes to the canonical subject and
additionally requires `data.provider` and `data.provider_event_type` to match.

The schema is the single source. Each alias is declared on its canonical
schema's `data.provider_event_type` as an `x-provider-aliases` entry
(`{value, provider, label, description}`); codegen turns those into the
`providerAliases` table (with `canonicalType`), the trigger lists each alias
right after its canonical event, and the Plane normalizer looks its canonical
type up there instead of hardcoding it. A test fails the build if the
normalizer can emit a `provider_event_type` no schema declares.

| Alias | Filters | Declared in |
| --- | --- | --- |
| `plane.board.created` | `bloodbank.repo.board.created` | `schemas/bloodbank/repo/board.created.json` |
| `plane.ticket.created` | `bloodbank.repo.task.created` | `schemas/bloodbank/repo/task.created.json` |
| `plane.ticket.updated` | `bloodbank.repo.task.updated` | `schemas/bloodbank/repo/task.updated.json` |
| `plane.ticket.transitioned` | `bloodbank.repo.task.updated` | `schemas/bloodbank/repo/task.updated.json` |
| `plane.ticket.deleted` | `bloodbank.repo.task.updated` | `schemas/bloodbank/repo/task.updated.json` |
| `plane.ticket.commented` | `bloodbank.repo.task.appended` | `schemas/bloodbank/repo/task.appended.json` |

## Bloodbank Trigger

Choose Events to bind one or more event schemas or provider aliases. Event
delivery is always asynchronous.

**Delivery** (`delivery`, events only) decides what an *active* workflow does
about events published while it is not listening — during an n8n restart, a
deploy, or the gap every save opens (n8n re-registers all of a workflow's
triggers on any save, an API `PUT` that only changes pinData included).

| Value | Behaviour |
| --- | --- |
| `durable` (default) | A JetStream durable pull consumer on `BLOODBANK_EVENTS`, one per (workflow, node), named `n8n-<workflow id>-<node id>`. Filter subjects are the bound subjects. Created with `deliver_policy: new`, so a first activation starts at the newest event rather than replaying the stream's 7 days. Deactivating or restarting keeps the durable, so the next activation resumes exactly where the last one stopped. `inactive_threshold` is 7 days: the durable of a workflow that never comes back deletes itself. |
| `ephemeral` | A core NATS subscription (the pre-0.6.0 behaviour). Hears only what is published while it is open. |

`BLOODBANK_EVENTS` uses `limits` retention, so a durable changes nothing about
what the stream keeps; it only remembers this trigger's position. With a durable:

- Messages are pulled **one at a time** and **Acknowledge** (`acknowledge`)
  decides when each is acked. `afterExecution` (default) acks when the
  execution it started has finished — success or error — so a trigger's
  executions run in stream order. `onEmit` acks as soon as the execution starts
  and lets executions overlap; use it for long-running workflows.
- A message a trigger is not bound to (another alias of the same subject, a
  failed data filter) is acked without an execution. A malformed one is
  terminated and recorded as a failed execution.
- While an execution runs, the message is kept alive with `working()` (ack wait
  30 s); after 5 minutes the trigger acks anyway and moves on.
- **Catch-Up Window (Hours)** (`catchUpHours`, default 24) skips — acks without an
  execution — anything older than the window when it is delivered, so re-enabling
  a workflow after a long break does not replay days of history. `0` = no limit.
- Manual test runs never touch the durable: Replay and Sample read without a
  consumer, and Wait for Live uses a throwaway subscription.

Inspect the durables with `nats consumer ls BLOODBANK_EVENTS` (or
`curl -s 'localhost:8222/jsz?consumers=true'`); delete one with
`nats consumer rm BLOODBANK_EVENTS n8n-<workflow>-<node>` to make the next
activation start fresh from the tip.

**Proven live on 2026-09-23 (0.6.0).** *Re-activation gap:* Ticket Grooming was
deactivated, smoke ticket 33GOD-67 was created (Plane → Bloodbank execution
241014 published the fact; the durable showed `pending 1`), and on re-activation
Grooming execution 241015 dispatched it (`invoked: true`). *n8n stopped:* once
chip execution 241016 had added `agent:working`, n8n was stopped with
`pm2 stop n8n`. 33god-pm's turn ended while n8n was down
(`invocation.completed` 6bfd5f83… at 04:46:06Z, the chip still on the ticket).
After `pm2 start n8n`, chip execution 241018 consumed that event and removed the
chip seven seconds after startup.

**What a durable cannot cover.** The Plane webhook is received by n8n itself
(*Plane → Bloodbank*). While n8n is down, Plane's delivery gets a 502 from
Traefik and Plane does not retry an HTTP error (it retries only connection
failures), so a ticket event that happens during an n8n outage never reaches the
bus at all. Durable triggers protect everything that *is* on the bus — agent turn
events, facts published by other services, and every fact published while a
workflow is being re-saved. Ticket *creations* lost that way are recovered by
[the reconcile sweep](#reconcile-missed-tickets); other ticket events (updates,
transitions, comments) during an outage are still lost.

**Only When Data Matches** (`dataMatch`) drops a message before it becomes an
execution unless every condition holds. A condition is a dot path into the
whole envelope and a comma list of accepted values; an empty list means
"present and non-empty", and an array matches when any element does. Saved as:

    "dataMatch": { "conditions": [
      { "path": "data.context.reason", "values": "ticket-grooming,ticket-delegation" }
    ] }

That is how a stateless workflow on `agent.invocation.started/completed/failed`
sees only ticket turns instead of every agent turn on the machine.

**Test Event Source** (`testEventSource`) decides what a manual "Test step"
emits; an active workflow always consumes live messages.

| Value | Emits |
| --- | --- |
| `replay` (default) | The newest message retained in `BLOODBANK_EVENTS` (or `BLOODBANK_COMMANDS`) that passes the bindings, alias filters and data filter — read with JetStream direct get, so no consumer of any kind is created. Falls back to a generated sample. |
| `sample` | An envelope built from the bound schema, every declared data field present, marked `"sample": true`. |
| `live` | Subscribes and waits for the next matching message (the pre-0.5.0 behaviour). |

Choose Command to bind exactly one command schema. A queue group preserves
single-consumer dispatch among equivalent n8n workflows.

- Asynchronous command processing starts the workflow and publishes no reply.
- Synchronous command processing waits for the n8n run to finish and publishes
  a correlated Bloodbank reply on the matching bloodbank.rpy subject.

Command triggers keep their core NATS queue-group subscription: commands already
live in the work-queue stream `BLOODBANK_COMMANDS`, and the request/reply path
needs the transport reply subject.

The trigger uses the maintained official NATS Node transport and reconnects
automatically. Defaults use the localhost service hostname and can be overridden
per node.

## Plane ingress

The workflow (`iMw484J1ZCqKME2C`) lives in n8n; its export is in
[delonet-n8n-workflows](https://github.com/delorenj/delonet-n8n-workflows)
(`workflows/plane-bloodbank--iMw484J1ZCqKME2C.json`), synced every 15 minutes.

The Webhook node must retain Raw Body. Plane to Bloodbank rejects unsigned or
invalid requests before publishing. `Webhook Secret References` is a JSON
allowlist mapping each trusted Plane `webhook_id` to an `op://` or `env://`
reference; raw values are rejected. Selecting the secret by webhook ID lets one
HTTPS ingress serve multiple Plane workspaces without treating a workspace name
as a trust boundary. Unknown webhook IDs fail before Bloodbank publication.

The committed workflow trusts the production 33GOD and AutomaticAI workspace
webhook IDs. Their independent signing keys live in the DeLoSecrets items
`PlaneWebhook-33GOD` and `PlaneWebhook-AutomaticAI`.

Routing metadata comes from ~/.hermes/agents-registry.yaml. Plane project IDs
map to repo slug, workspace, and project identifier without embedding host
addresses or credentials.

### Routing

A board routes when any enrolled project claims it, agent or not:

1. **pjangler project enrollment** — every repo's `.project.json`
   `ticket_provider.board_id` (type `plane`), read from the pjangler registry
   service (`GET /v1/registry`; `PJ_PROJECT_REGISTRY`, then `PJ_REGISTRY_URL`,
   then `http://localhost:8764`, or the node's Routing › Project Registry). It
   wins on the repo slug: its `slug` becomes `data.repo`. Cached for 30 s and
   served stale if the service is down.
2. **The Hermes registry** (`HERMES_AGENTS_REGISTRY`, then
   `HERMES_FLEET_REGISTRY_FILE`, then `~/.hermes/agents-registry.yaml`) fills in
   boards pjangler does not index.
3. **Manifests of Hermes rows that name no board** — the `.project.json` at
   the row's `project_path`.

A supported event on a board none of these claim is **unrouted**, never
guessed from the workspace. Node version 2 (the default for new nodes) sends
it to a second output, **Unrouted**; version 1 keeps a single output and
answers it there (`routed: false, unrouted: true`) so a saved workflow behind
a "respond with last node" webhook keeps answering Plane. When you move a
workflow to version 2, set the Webhook node to respond immediately — with the
last-node response mode an unrouted delivery leaves the main output empty and
n8n answers 500. Events Bloodbank does not model (project updates, cycles,
modules) stay on the main output as `unsupported`.

`repo.board.created` for a board no project claims carries `repo: null`; the
workspace is always the slug (`workspace_slug`), never its UUID.

### Shared boards

Several projects (or agents) may own one Plane board, for example the TOLT
monorepo's root, game and forge projects. Routing is then decided per ticket
from the ticket's labels, never from the order rows were read in:

| Where | Field | Meaning |
| --- | --- | --- |
| a project's `.project.json` `ticket_provider` (served by pjangler) | `scope_label` | the label this project takes, e.g. `repo:game` (a string) |
| same | `scope_default` | `true` on at most one project: it takes tickets whose labels match no project's `scope_label` |
| a Hermes registry row's `plane` block | `scope_label` | the label(s) this agent drives (a string or a list) |
| same | `scope_default` | `true` on at most one agent: it drives unlabeled and unknown-label tickets |

pjangler rows decide `data.repo` (the project the fact belongs to); Hermes rows
decide which agent the Fleet node invokes. A ticket that carries a label an
owner declares goes to that owner; otherwise to the owner flagged
`scope_default`. If nothing is flagged, or several are, the owner whose repo
slug (agent id for Fleet) sorts first wins, so the answer is still stable.
Labels are compared case-insensitively. A board with a single owner ignores
all of this. Plane's comment webhook carries no labels, so a comment lands on
the board default. Trello boards shared by several projects (the
IntelliForia `INT` board) are not Plane routes and are unaffected.

### Event ids and Nats-Msg-Id

Every Plane fact's event id is `uuid5` of a dedupe key, so a redelivered
webhook derives the same id, and Candystore (insert `ON CONFLICT (id) DO
NOTHING`) and Ticket Grooming / Delegation (command id from the causing event
id) treat it as the one fact it is.

| Fact | Dedupe key | `Nats-Msg-Id` |
| --- | --- | --- |
| ticket created | `plane.ticket.created:<board>:<ticket>` | yes |
| ticket deleted | `plane.ticket.deleted:<board>:<ticket>:<updated_at>:…` | yes |
| comment | `plane.ticket.commented:<board>:<ticket>:<comment>:<time>` | yes |
| board created | `plane.board.created:<board>:<time>` | yes |
| ticket updated / transitioned | `<type>:<board>:<ticket>:<updated_at>:<state>:<changed fields, sorted>:<old>><new>` | **no** |

A ticket update says where the ticket came from: `previous_phase` is the name of
the state it left and `previous_tp_band` its group. Plane's webhook gives only
the old state's id, so the node remembers the id, name and group of every state
a delivery or the reconcile sweep has shown it (`src/states.ts`), and keeps them
in the workflow's static data across restarts. An id nobody has named yet gives
`null`, never the id. Both fields are `null` when another field changed; the old
value of whatever did change is in `previous_value`, as Plane sent it.

Plane stamps every activity row of one save with the same `updated_at` and
sends one webhook per row, so two labels added in one PATCH, or an assignee and
a priority changed together, are several deliveries with the same time and
state. Until 0.7.1 the update key was only `(time, state)`: those deliveries got
one event id, and the stream's duplicate window and Candystore kept only the
first. The key now carries the changed fields and the activity's old → new
value (identifier when Plane gives one). Because that key is still inferred from
the delivery, updates no longer claim a `Nats-Msg-Id`: JetStream would drop a
wrongly-matched update outright, while a duplicate update that does reach the
stream is absorbed downstream by its event id. Facts whose key names the fact
itself keep it.

### Reconcile missed tickets

Operation **Reconcile Missed Tickets** (`operation: reconcile`) is the other half
of ingress, run by the *Plane Ingress Reconcile* workflow every 10 minutes (at
minute 3, 13, 23 …). Candybar is its clock: the candybar
`plane-ingress-reconcile` (`bloodbank/.candybars/`) POSTs the webhook
`candybar/plane-ingress-reconcile`, and *Reconcile — Verdict* answers from the
Report after the recovery pages (`fail` when any ticket did not publish; a
sweep that read no board or published nothing throws, and Candybar records the
empty answer as a failure). The workflow has no Schedule Trigger. For every board the [routing table](#routing) claims, it
lists the tickets Plane created in the lookback window (default 6 h, newest
first, at most 3 pages of 100 per board), asks `BLOODBANK_EVENTS` which of them
already have a `bloodbank.repo.task.created` fact (a throwaway ordered consumer
on that one subject from the window start, so the server filters and nothing
durable is left), and publishes the missing ones. Each recovered ticket leaves on
the **Recovered** output (the workflow pushes *Recovered missed ticket
&lt;key&gt;* to ntfy `lifecycle`); one summary item per sweep leaves on **Report**
(counts, the window, and any board skipped, errored, truncated or unchecked).

- **Same fact as the webhook.** The ticket is read with
  `expand=state,labels,assignees`, trimmed to the webhook's field set, wrapped as
  an `issue.created` delivery and sent through `classifyPlaneWebhook` — the
  webhook's own normalizer — and the same publish path. The only difference in
  the fact is `data.trigger_source`: `plane-reconcile` instead of
  `plane-webhook`. Its `time` is the ticket's `created_at`, as a webhook-born
  creation's now is.
- **Idempotent.** A creation fact's event id is
  `uuid5(plane.ticket.created:<board>:<ticket>)` whichever path publishes it,
  and it is also sent as `Nats-Msg-Id`, so a late webhook racing the sweep
  inside the stream's 2-minute duplicate window is dropped by JetStream. Outside
  the window, the sweep finds the fact already on the bus and publishes nothing;
  and because Ticket Grooming derives its command id from the causing event id,
  even a duplicate fact would re-dispatch the identical command the gateway
  already journaled.
- **Skipped, and reported:** archived boards, boards Plane no longer lists,
  routes with no workspace slug, drafts, tickets already closed (a ticket
  created and closed during the outage needs no grooming), and tickets younger
  than the settle time (2 min: their webhook may still be in flight).
- **Gentle on the API key.** Plane throttles per key (60/min) and this key is
  the chip's too: requests are paced (250 ms) and the sweep stops while the key
  still has 10 requests left this minute. A cut-short sweep is `partial: true`
  and the board order rotates every 10 minutes, so the next sweep starts
  elsewhere. A full sweep of 30 boards is ~32 requests and ~10 s.
- **Capped per sweep (0.7.1).** A sweep publishes at most 20 creations
  (*Max Recoveries per Sweep*), oldest first so the ticket closest to leaving the
  window goes first; the rest are reported as `deferred` / `deferred_tickets`
  and, still missing, are published by the next sweeps. A newly enrolled board
  (whose earlier webhooks were unrouted) or a long outage therefore reaches
  grooming and ntfy 20 tickets per 10 minutes, not all at once.
- **One bad ticket does not sink the sweep (0.7.1).** Each candidate is
  normalized and published in its own try/catch; a failure is listed on the
  Report under `failures` (`ticket_key`, `stage`: normalize / route / validate /
  publish, `reason`), the report says `ok: false`, and the rest are published.
  Only when every publish attempted fails (the bus is down) does the execution
  fail.
- A sweep that can read no board at all (expired key, Plane down) fails the
  execution; one bad board is reported and the rest carry on.

**Proven live on 2026-09-23 (0.7.0).** n8n was stopped with `pm2 stop n8n`
(06:25:35Z) and `px backlog create` made 33GOD-69 a second later; Plane logged
that delivery as HTTP 502 with `retry_count 0`, and `BLOODBANK_EVENTS` held no
creation fact for it. After `pm2 start n8n`, sweep execution 241079 (06:33)
recovered it: fact `310f012f…` at stream seq 4027260, `Nats-Msg-Id` equal to
the event id, `trigger_source: plane-reconcile`, `time` = the ticket's
`created_at`. Ticket Grooming execution 241080 dispatched it (`invoked: true`,
`33god-pm`) and ntfy got *Recovered missed ticket 33GOD-69*. The next sweep
(241087, 06:43) reported `already_on_bus: 10, recovered: 0`, and the stream
still held exactly one creation fact for the ticket. A webhook-born creation
published the same day (33GOD-70, `9fb9af41…`) carries the same
`uuid5(plane.ticket.created:<board>:<ticket>)` id and `Nats-Msg-Id`.

**Proven live on 2026-09-23 (0.7.1).** Sweep execution 241148 (07:43) ran the
0.7.1 node: `ok: true`, 30 of 30 boards checked, `max_recoveries: 20`,
`deferred: 0`. FLUME-16, 17, 19, 21 and 22 (created 2026-09-22 15:40–18:25Z,
before the sweep existed) were recovered once by driving the node's own
`execute()` with a 20 h lookback: a dry run over all 30 boards found exactly
those five missing (FLUME-18 and 20 are Done and were skipped as closed), and
the real run published them at stream seq 4029445–4029449, each with
`Nats-Msg-Id` equal to its event id and `trigger_source: plane-reconcile`.
Ticket Grooming executions 241143–241147 skipped each one `no_route` (flume has
no agent). Four `labels` updates at 07:46 (seq 4030030–4030033) are the first
update facts published without a `Nats-Msg-Id`; update facts before the deploy
(e.g. seq 4028630–4028631) carried one.

Keep the lookback inside Ticket Grooming's catch-up window (24 h), or a
recovered fact is acked without grooming. The Plane API key is the n8n Header
Auth credential *Plane API (33GOD + AutomaticAI)* (`X-API-Key`).

### Secrets

`op://` references resolve through `op read` (the `~/.local/bin/op` wrapper)
behind an in-process cache: one hour TTL, concurrent misses share one read, and
a failed read serves the last good value. A signature mismatch against a cached
secret forces one re-read (at most every five minutes per reference), so a
rotated secret recovers without a restart.

## 33GOD Agent Fleet

Publishes one `bloodbank.agent.invocation.start` command addressed to the fleet
agent that owns a ticket's board, on the same schema-validated transport as
everything else on the bus.

| Operation | What the agent is asked to do |
| --- | --- |
| **Groom Ticket** | Enrich one new ticket in place — labels, module, priority, cycle, exposure label, a description someone who just walked in could act on — then stamp the completion label. It is told not to split the ticket or change its state. |
| **Delegate Ticket** | Pick up a groomed ticket in Todo: re-read it live first and stop if it is no longer in Todo, is In Progress or another worker holds it; then judge its acceptance criteria, delegate the work to a worker agent, and move it to In Progress with a start date. |
| **Invoke Agent** | Send your own prompt to the agent that owns the board. |
| **Report Lane Failure** | The lanes' error path (0.8.0): publish `bloodbank.workflow.task.failed` for a failed lane execution. See [Report Lane Failure](#report-lane-failure). |

**Outputs.** Output 0, **Dispatched**, carries one item per published command.
Output 1, **Skipped**, carries every item that was not dispatched, with a
machine-readable `code` and a readable `reason`:

| `code` | Meaning |
| --- | --- |
| `provider_event_guard` | `data.provider_event_type` is not one of Only When Provider Event Is — or is absent while the guard is set (the guard is strict) |
| `phase_guard` | Groom (triage) or Delegate Ticket: the ticket landed outside Only When Phase Is (0.9.0: Groom Ticket gains the guard, default empty; the Krebs Ticket Triage lane sets it to `Todo`) |
| `ineligible` | The owning agent exists but its registry row refuses (explicit `bloodbank.enabled: false`, wrong `gateway_scope`, `target_agent_id` mismatch, no `profile_name`) |
| `invalid_policy` | `bloodbank.enabled` is present but not a YAML boolean |
| `fenced` | The repo's `.project.json` puts execution under Krebs (`execution.mode` other than `legacy`) |
| `no_route` | No agent owns the board |
| `held` | Groom Ticket (triage): the ticket carries a hold label (`lifecycle:needs-input`, `lifecycle:blocked`, `agent:failed`, `lifecycle:human`; the last is the owner holding the ticket by hand). Krebs lifecycle v2, 0.9.0 |
| `already_triaged` | Groom Ticket (triage): the ticket already carries `lifecycle:triaged` |
| `hitl_blocked` | Delegate Ticket: a hold label is present. Delegation is driven by `krebs tick`; this path only refuses safely |
| `not_triaged` | Delegate Ticket: the ticket lacks `lifecycle:triaged` |
| `error` | Only with Continue On Fail: the item errored |

Every skip also publishes **`bloodbank.agent.invocation.skipped`** (schema
`schemas/bloodbank/agent/invocation.skipped.json`): `reason`, `skip_code`,
`operation`, `target_agent_id` (null when nothing was resolved), `matched_by`,
and the same `context` a start command would carry. A failed publish never
drops the item; it is recorded under `skipEvent`. Publish Skip Events turns it
off.

**Mapping.** Repository, Board ID, Ticket Key, Ticket ID, Title, Workspace,
Provider Event Type, Phase (Delegate), Correlation ID and Causation ID are
visible parameters whose defaults are expressions over the incoming envelope
(`={{ $json.data?.repo }}`, `={{ $json.correlationid }}`, `={{ $json.id }}`…),
so a Bloodbank Trigger feeds this node with no mapping at all. Clear one to fall
back to lifting it from the envelope; set one to override it.

**Registry.** There is no registry parameter: the node reads
`HERMES_AGENTS_REGISTRY`, then `HERMES_FLEET_REGISTRY_FILE`, then
`~/.hermes/agents-registry.yaml`. Workflows saved before 0.5.0 keep their
`registryFile`, `onIneligible` and `ticket` values as hidden parameters and they
still apply.

**Board id resolves the agent, not the repo slug.** The board id is the one
identifier a provider webhook always carries, and it is what tells a
multi-tenant Plane which workspace to answer as. A board with no `plane` entry in
the registry falls back to `<repo>-pm` by convention, so a project works with no
code change.

**An ineligible project is a green skip.** Eligibility mirrors hermes-gateway's
own four conditions — `profile_name`, `bloodbank.enabled`, `gateway_scope: fleet`
and a matching `target_agent_id`. No key means enabled: an absent
`bloodbank.enabled` is eligible, explicit `false` is not, and anything else
present is `invalid_policy`. A failing condition sends the item to Skipped
rather than failing the execution, so one shared trigger over every project's
tickets does not turn the switched-off ones red. The Krebs fence is checked
after eligibility; a missing or unreadable `.project.json` is legacy.

**One thread per ticket, one command per event.** Correlation comes from the
incoming envelope; without one it is `uuid5(url_ns, "plane:<board>:<ticket id>")`
— the same derivation the Plane ingress uses, so the command joins the fact
that caused it. Idempotency is separate: the command id is
`uuid5(url_ns, "agent.invocation.start:<operation>:<agent>:<causing event id>")`,
so a redelivered trigger event (and a Plane retry, whose event id is itself
deterministic) republishes the same `command_id` and `idempotency_key`. The
command's `time` is the causing event's `time` (**Observed At**, default
`={{ $json.time }}`), which makes the whole rebuilt envelope byte-identical.
That matters because the hermes gateway journals a command under its
`command_id` *and a sha256 of the entire envelope*: an identical replay is
recognised as the command it already has (still running: nak and retry later;
finished: re-publish the journaled started/terminal events and ack, no second
turn), while the same `command_id` with a different digest — which a wall-clock
`time` used to produce — is terminally rejected as a collision. Commands are also
published with `Nats-Msg-Id: <command_id>`, so `BLOODBANK_COMMANDS` drops a
republished duplicate inside its 2-minute duplicate window before the gateway
even sees it.

### Report Lane Failure

The error path of the ticket lifecycle lanes. A lane run that dies used to leave
an ntfy push and an n8n execution; now it is also a **validated bus fact**,
`bloodbank.workflow.task.failed` (schema `schemas/bloodbank/workflow/task.failed.json`,
an additive revision of the type the free-provider scout already emits: the four
required fields `workflow`, `run_id`, `stage`, `reason` keep their meaning, every
new field is optional and typed).

Wire it in *Lifecycle Lane Errors* after **Execution Lookup**. The input item is
the lookup (the n8n API execution with data, or `{error}` when the lookup
failed). An empty input (no lookup item at all) still yields one report, built
from the error payload alone.

| Parameter | Default | Meaning |
| --- | --- | --- |
| Operation | | `reportLaneFailure` |
| Error Payload (`errorPayload`, json) | none: set it, normally to `={{ $('Lane Failed').first().json }}` | The Error Trigger item: `{execution, workflow}`, or `{trigger}` when the trigger itself failed. It has no default on purpose: n8n drops a parameter equal to its default from the saved workflow, so the export would not say where the item comes from. The wiring test requires it to be set explicitly |
| Lane Map (`laneMap`, json) | the four lane ids -> `ticket-grooming`, `ticket-delegation`, `ticket-delegation-groomed`, `ticket-pickup-chip` | n8n workflow id -> lane slug, which becomes `data.workflow`. An unlisted workflow still reports, as its slugified name |
| Service Name (`service`) | `n8n-lifecycle-lane-errors` | Recorded as the event's `service` (a separate parameter from the dispatch operations' `n8n-agent-fleet`) |

**Outputs.** 0 **Dispatched** is *Published*; 1 **Skipped** is *Not Published*
(the publish or schema validation failed; the item carries `publishError`).
Every item on either output carries `event` (the finished envelope) and
`page` (`{title, message, click, priority, tags}`), so a downstream ntfy node
pages from it even when the bus is what broke. It **never throws**: a malformed
or partial payload, or a parameter expression that fails to resolve (including
the registry path and the connection), degrades to unknown fields and still
reports.

**What it works out.** The lane (by workflow id); the ticket, from the trigger
item of the failed run (`onTicketCreated`, `onTicketTransitioned`,
`onGroomingCompleted` + the live labels of *Read Ticket*), or on the pickup chip
from line 1 of the error stack (`... failed for KEY (board <uuid>)` — a sweep
carries ~98 tickets, so the message is useless), matched to the sweep item by
`ticketKey` or `ticketId` (a UUID is reported as `ticket_id`, never as
`ticket_key`, and gets no browse link), with the repo taken from the owner's
registry row when the lane carries none; the error class
(`rate_limited`, `auth_failed`, `not_found`, `no_route`, `ineligible`,
`invalid_payload`, `upstream_unavailable`, `timeout`, `bus_unavailable`,
`node_error`, `unknown`) from the HTTP status and text (without a status:
"Bad gateway" is 502, "Gateway timeout" 504, "Service unavailable" 503; a JS
property access such as `(reading 'status 500')` is never a status), with the
upstream (`plane`: every lane Plane read uses the shared n8n credential, so
`credential_scope` is `fleet_shared`; `nats`) and any `Retry-After` (delta-seconds,
or an HTTP-date turned into seconds from now; a date's day or year is never
read as seconds); the owner,
by `target_agent_id` (groomed lane) or `resolveFleetAgentForBoard` over the
registry, with that row's `company_identity` and `gateway_consumer` (absent =
`null`, i.e. not enrolled); and the recovery:

| Lane | `recovery.action` |
| --- | --- |
| Grooming, ticket created in Todo | `retry_or_requeue` |
| Grooming, ticket created in Backlog | `retry_execution` only: bouncing Backlog -> Todo would promote it |
| Delegation, Delegation — Groomed | `retry_or_requeue` (`px move REF Backlog -m why && px move REF Todo`) |
| Pickup chip | `none`: the hourly sweep heals it; `severity: low` (every other lane is `page`) |

`recovery.hint` carries the exact `POST <n8n>/api/v1/executions/<id>/retry` (works
only while the run data exists, about 7 hours) and the `px` commands. An
`auth_failed` on a known credential is `rotate_credential` (`enroll_identity`
when the credential is the employee's and the owner is not enrolled), except a
403 whose body names membership, permission or the workspace: the key may be
fine and its user simply not let in, so that is `fix_route` with a hint naming
both (add the user to the board, or rotate a revoked key). A
`no_route`/`ineligible` is `fix_route`.

**Ids and ordering.** `id` = `uuid5("workflow.task.failed:<workflow_id>:<execution_id>")`,
also sent as `Nats-Msg-Id`, so a redelivered error-workflow run is one message.
`correlationid` is the trigger envelope's (else the ticket's), `causationid` is
the trigger envelope's id, and `ordering_key` is `task:<repo|board>:<ticket_id>`,
else `workflow:<workflow_id>:<execution_id>`. A failure inside the trigger has no
execution; its `run_id` is `trigger-<hash>`, stable for an hour.

**Nothing secret.** `reason` is capped at 500 characters; every string is
redacted exactly once (so a redacted value never grows): `op://` references,
the whole credential of an `Authorization:` header, `Bearer`/`Basic` values,
JWTs, any `*token`/`*secret`/`password`/`passwd`/api-key/`session` key's value
(`key=v`, `key: v`, and `x-api-key v` / `password v`), `user:pass@` in any
scheme's URL, vendor-prefixed keys, and long token-like strings. That last
backstop does not apply to slug-shaped fields (`data.workflow`, `data.stage`,
`lane.workflow_name`, `context.reason`, `target_agent_id`), so an unmapped
workflow keeps a useful slug. The stack is read, never copied; `redacted: true`
is constant; the registry is projected down to the company identity and gateway
consumer, never a credential reference.

**No identity stamp on commands.** Groom Ticket and Delegate Ticket commands
carry nothing read from the owner's `company_identity` (0.8.0 stamped
`data.context.employee`; 0.8.1 removed it). The Hermes gateway journals each
command under `command_id` plus a sha256 of the whole envelope and terminally
rejects a same-id redelivery whose digest differs (TERM, a log line, no event).
A stamp read from the registry at dispatch time turned an enrollment,
suspension or handle change between delivery and redelivery into exactly that:
the redelivery was dropped silently, and a journaled command whose own message
was lost could no longer be re-driven. The owner's identity is reported on
`bloodbank.workflow.task.failed` instead.

### The lifecycle lane

**Current authority (Krebs lifecycle v2):** Todo entry starts triage through
**Ticket Triage** (`6wAGA5pdrmHLyhs2`), guarded to `Todo`. Only `krebs tick`,
on Candybar's `krebs-tick` schedule, dispatches implementation. Both legacy
**Ticket Delegation** (`8mmqdMwQYA28ZwUj`) and **Ticket Delegation — Groomed in
Todo** (`l0J53w0TsS5PwETk`) are inactive and must stay off. Do not requeue or
replay their historical backlog. Their lingering consumers are **pull** durables;
missing `push_bound` is not a pull-health failure. See the
[BB-41 retirement procedure](../../ops/live/bb41-consumer-retirement.md) for
exact identities, evidence gates and independently reviewed live steps.

The table and handshake below describe the **historical pre-Krebs topology**,
not authorization to restore delegation or move tickets to trigger it. Current
lifecycle rules are in `krebs/docs/lifecycle.md` and `krebs/spec/lifecycle.v2.yaml`.
Workflow exports live in
[delonet-n8n-workflows](https://github.com/delorenj/delonet-n8n-workflows),
synced every 15 minutes (`workflows/<name>--<id>.json`).

| Workflow (id) | Starts on | Does | Pushes to ntfy `lifecycle` |
| --- | --- | --- | --- |
| **Plane → Bloodbank** (`iMw484J1ZCqKME2C`) | Plane webhook | Verifies, normalizes and publishes the `bloodbank.repo.*` fact (see [Plane ingress](#plane-ingress)) | **Unrouted** → *Unrouted — Once a Day* → *Unrouted Board*: a board no enrolled project claims, at most once per board per 24 h |
| **Plane Ingress Reconcile** (`U4hYm3BYPPeZNDHQ`) | Every 10 minutes (minute 3, 13, …), fired by the Candybar `plane-ingress-reconcile` through webhook *Candybar Tick* | **Reconcile Missed Tickets** publishes the `repo.task.created` fact of any ticket a routed board created in the last 6 h that never reached the bus (see [Reconcile missed tickets](#reconcile-missed-tickets)) | **Recovered** → *Recovered Ticket*: one push per recovered ticket |
| **Ticket Grooming** (`6wAGA5pdrmHLyhs2`) | `plane.ticket.created` | **Groom Ticket** commands the board's agent to enrich the ticket and stamp `lifecycle:triaged` | **Dispatched** → *Triage Started*; **Skipped** → *Triage Skipped*, every skip |
| **Ticket Delegation** (`8mmqdMwQYA28ZwUj`) | `plane.ticket.transitioned` | **Delegate Ticket** (phase guard `Todo,unstarted`) commands the agent to pick the ticket up and delegate it | **Dispatched** → *Delegation Started*; **Skipped** → *Notable Skip?* → *Delegation Skipped* |
| **Ticket Delegation — Groomed in Todo** (`l0J53w0TsS5PwETk`) | `agent.invocation.completed` with `data.context.reason = ticket-grooming` and `data.context.phase = Todo` (a grooming turn that finished on a ticket *created* in Todo) | **Read Ticket** reads the live issue (`?expand=state,labels`); **Groomed in Todo?** goes on only if its state name is exactly `Todo` and it carries `lifecycle:triaged`, else stops quietly; **Delegate Ticket** (phase guard `Todo`, no provider guard, cause = the completion event) | Same as Ticket Delegation, tagged `groomed-in-todo` |
| **Lifecycle Lane Errors** (`72y5JKBSJqYIjIEv`) | n8n *Error Trigger*: the lane named it as its `settings.errorWorkflow` and one of its executions failed (Ticket Grooming, Ticket Delegation, Groomed in Todo and the Pickup Chip name it; a chip failure is `severity: low`, priority 2) | **Execution Lookup** reads the failed execution with `includeData` from the n8n API (credential *n8n API (lane error lookup)*), continuing on failure; the Fleet node's **Report Lane Failure** (0.8.0; formerly the Code node *Describe Failure*) publishes `bloodbank.workflow.task.failed` and builds the page; **Page Lifecycle** sends it from both outputs. It must stay **active**: n8n refuses to run an inactive error workflow | **Lane failed: <ticket>** (priority 4, tags `warning,lane-error,<lane>`): workflow, failing node, error class, owner and identity, the recovery (`POST .../retry`, `px move` requeue), and a link to the ticket |
| **Ticket Pickup Chip** (`wWXgCZiiIBWaRRzE`) | One trigger, *Invocation Lifecycle*, on `agent.invocation.started`, `.completed`, `.failed` with `data.context.reason` in `ticket-grooming,ticket-delegation`; plus *Stale Chip Sweep*, a webhook (`candybar/ticket-pickup-chip-sweep`) the Candybar `ticket-pickup-chip-sweep` (`bloodbank/.candybars/`) POSTs at :51 every hour; the workflow has no Schedule Trigger, and answers Candybar from *Sweep — Answer Candybar* only after the chip chain finished (`swept N ended ticket(s): M still chipped, K chip(s) removed`; an error answers empty, which Candybar records as a failure) | Adds the board's `agent:working` label while the agent's turn runs and removes it when the turn ends, unless the ticket was claimed meanwhile; the sweep removes any chip left on a ticket whose last turn ended. Plane calls are throttled (batches of 3 every 300 ms: an unthrottled sweep fired ~90 requests at once and Plane's Postgres answered 500 "too many clients"); *Chip — Needs Write* drops chip-free tickets before the activity read; a transient Plane failure (429, 5xx, network) on a **swept** ticket skips only that ticket, which the next sweep retries, unless at least half the sweep is failing. A live turn's failure still fails the run | none; failures go through Lifecycle Lane Errors |

**The handshake.** Grooming finishes by labelling the ticket
`lifecycle:triaged`. Delegation needs that label and the ticket in Todo, and
there are two ways a groomed ticket gets there:

- **Promoted.** A ticket created in Backlog is groomed there, and a person later
  moves it into Todo. That transition is what *Ticket Delegation* picks up.
  Grooming is automatic, promotion is the human decision, and Delegate Ticket
  grooms a ticket itself when the label is missing rather than delegating
  unreviewed work.
- **Born in Todo.** A ticket created straight into Todo never transitions, so
  *Ticket Delegation* never sees it (105 such tickets were triaged and never
  delegated in the 30 days before this lane existed; 33GOD-61). *Ticket
  Delegation — Groomed in Todo* starts on the grooming turn's own
  `agent.invocation.completed` instead. The gateway echoes the command's
  `data.context` on it, so the trigger's data filter keeps only
  `reason = ticket-grooming` with `phase = Todo`. That echoed phase is what
  the ticket had when grooming was *dispatched* and can be stale (PJAN-202 was
  claimed In Progress mid-grooming and its completion still said Todo), so
  the lane re-reads the ticket from Plane and delegates only when its state
  name is exactly `Todo` now and it carries `lifecycle:triaged` (a grooming
  pass that stopped to ask a question does not add it). Anything else stops
  without a publish or a page. Plane 404/410 drops the item with the
  execution green, and any other Plane failure, or an unexpanded answer, fails
  the execution.
- **Requeued by hand.** Neither lane backfills. Each durable starts at the
  stream tip, and a failed lane execution is acked and never redelivered (the
  groomed lane's Plane read retries 5 times, 5 s apart, before it fails). So a
  ticket stuck in Todo stays stuck: it was born in Todo before this lane
  existed, or its lane execution failed, as HEYMA-12's did on a Plane 429 on
  2026-11-05 (n8n execution 632616). Requeue it deliberately, one ticket and one
  board at a time: `px move <REF> Backlog -m "<why>"` then `px move <REF> Todo`.
  The second move is a `plane.ticket.transitioned` into Todo, so *Ticket
  Delegation* picks it up, and Delegate Ticket grooms it first if
  `lifecycle:triaged` is missing. Re-read the ticket
  before requeuing: an old Todo ticket is often already delivered, and closing
  it with evidence is cheaper than delegating it.
  A failed lane run is paged by *Lifecycle Lane Errors* (naming the ticket and
  giving this command) and is a bus fact, `bloodbank.workflow.task.failed`
  (see [Report Lane Failure](#report-lane-failure)), so a drop no longer has to
  be noticed.

The groomed lane's Delegate Ticket maps a Bloodbank-shaped item built from the
completion: `data.*` comes from `data.context`, `data.phase` is the *live*
state, and `data.labels` holds the live label names, which is what picks the
owner on a shared board (the completion carries no labels).
`id`/`time`/`correlationid` are the completion's, so the command id is
`uuid5(delegateTicket, agent, completion id)` and a redelivered completion
dedupes at the gateway. The provider guard is empty because it is strict and
a completion is not a provider event. It cannot trigger itself: its own turn
completes with `reason = ticket-delegation`. Its trigger has its own durable,
`n8n-l0J53w0TsS5PwETk-8b302a2c-5f47-5294-88de-9fbd52b2822b`, beside the
Pickup Chip's on the same subject. `BLOODBANK_EVENTS` uses limits retention,
so each durable sees every event and neither takes events from the other.
Both lanes send the same delegation prompt, and its first step is a live
re-read: if the ticket is no longer in Todo, is In Progress, or another worker
holds it, the agent stops and says so. That also covers the rare ticket both
lanes fire for (born in Todo, then moved out of Todo and back in during the
grooming turn).

**Finding: `unstarted` in the transition lane's phase guard never matches.**
`Todo,unstarted` reads as "the Todo state or anything in the unstarted group",
but the item carries only the state *name* (`data.phase`), and the guard
compares names. `unstarted` only matches a state literally named
`unstarted`, so in practice the guard is `Todo`. That workflow is unchanged
and the dead entry is harmless. Remove it, or add a group field to the fact,
if a board ever names its ready lane something other than Todo.

**No skip is silent.** Every item a Fleet node does not dispatch leaves on
**Skipped** with its `code` and `reason` (see [33GOD Agent Fleet](#33god-agent-fleet)),
and — with Publish Skip Events on in every Fleet lane — is also published as
**`bloodbank.agent.invocation.skipped`**, so Candystore holds the durable record
and anything on the bus can react to it. The ntfy push is the page on top of that
record. Grooming pages every skip. Delegation pages every skip except
`phase_guard` and `provider_event_guard`: a transition into anything other than
Todo is routine, so it is published but does not page. An unrouted Plane board is
different: nothing reaches the bus for it, so the *Unrouted Board* push is its
only signal, and it names the board to add to a project's `.project.json`. It
pages once per board per 24 hours: *Unrouted — Once a Day* keeps the last page
time per board in workflow static data and marks later deliveries
`notify: false`, which end on *Unrouted — Muted* (the webhook answers with the
last node's item, so the muted path must still end on one).

**A failed push never fails a lane.** Every ntfy node runs with On Error =
Continue, so the execution stays green and the failure is visible only as an
`error` on that node's output — check there first when pages stop arriving. The
pushes authenticate as the ntfy user `n8n` (credential *Ntfy account (n8n
token)*), which sits on ntfy's `service` tier and so has its own request limit.
Until 2026-09-22 it had no tier and shared a per-IP limit with the Bloodbank
ntfy router, which answered most lane pushes with 429.

**The chip is stateless.** Everything it needs rides on the gateway's echoed
`data.context` (`workspace`, `board_id`, `ticket_id`, `ticket_key`, `reason`):
no static data and no board map. It resolves `agent:working` by name on each
board and skips boards without one; boards listed in the n8n env var
`KREBS_FENCED_BOARDS` (a JSON array of board ids) are Krebs's to chip. Its four
Plane calls (List Labels, Read Issue, Read Activity, Write Labels) run with On
Error = Continue, and the Code node after each checks the result: 404 or 410
means the ticket or board was deleted while the turn was running, so there is
nothing to chip and the item is dropped with the execution green (only a remove
waits on Read Activity; an add ignores it). Any other failure (an
expired Plane token, a 5xx) fails the execution with the ticket key in the
message.

**The chip never strips a claim made during the turn.** `agent:working` is
also pilot's claim marker, and a ticket can be claimed while the turn that
chipped it is still running: a worker's `px claim` (moves it to In Progress and
assigns the caller), or the delegation turn's own move to In Progress, which its
prompt calls the claim. The chip is already on, so that claim changes no label,
and before 0.7.0 the turn's remove at the end took the claim marker off with it.
Now every remove, live or swept, first reads the ticket's activity (*Chip — Read
Activity*: newest 100 rows; *Chip — Read Issue* expands the state) back to the
last time `agent:working` went on — the chip's own add at turn start, or a
claim's — and leaves the label if, since then, the ticket moved into *In
Progress* or gained an assignee. The gateway's terminal events carry no turn
start time, so the label's own add is the turn start as Plane recorded it. With
no record of the add in that page, the current state decides: a ticket In
Progress keeps its chip. Grooming turns neither move a ticket into In Progress
nor assign it, so their chip still comes off at the end.

Only *In Progress* counts as a claim state, matched by name, case-insensitively:
it is what `px claim` targets (`resolveState('In Progress', 'started')`), what
every `role.yaml` maps its started lane to, and the move the delegation prompt
calls the claim. Plane's `started` group also holds each board's blocked lane
(*Needs Attention* or *Awaiting Decision*) and its review lanes. The delegation
prompt parks a ticket it cannot delegate in the blocked lane; that ticket is
waiting on a person, so its chip comes off at the turn end, and the sweep, which
runs the same check, is not kept off it either. (0.7.0 counted every
`started`-group state, so a parked ticket kept `agent:working` for good.) A board
with no *In Progress* state (TIKT's pipeline lanes) gets no state evidence;
`px claim` there still assigns the caller, and that counts.

*Proven live on 2026-09-23 (0.7.0):* 33GOD-70's grooming turn started at
06:44:30Z (chip on at :31); `px claim 33GOD-70` ran at 06:49:34 while the turn
was still going (state → In Progress, assignee Jarad, no label row); the turn
completed at 06:51:14 and chip execution 241097 planned no write, so the ticket
kept `agent:working`. Replayed on that execution's own inputs, the pre-0.7.0
Plan Write takes the label off. 33GOD-71, never claimed: chip execution 241111
removed the label 0.6 s after its turn completed.

*Proven live on 2026-09-23 (In Progress only, chip version f02e25d3):* two
grooming turns ran at once from 07:19:52Z. 33GOD-72 was moved to *Needs
Attention* with `px move` at 07:20:00 while its turn ran, as a delegation turn
parks a blocked ticket. Its turn completed at 07:24:55.87, and chip execution
241134 removed `agent:working` at 07:24:56.47 (the ticket stayed in Needs
Attention). Replayed on 241134's own inputs, 0.7.0's Plan Write plans no write:
that is the chip it used to strand. 33GOD-73 was `px claim`ed at 07:20:15 (In
Progress plus assignee Jarad). Its turn completed at 07:27:37.71 and chip
execution 241137 planned no write, so the label stayed. Replayed with only the
state row, and again with only the assignee row, the fixed code still keeps it.

**The chip is ordered and swept.** Started and ended arrive on ONE trigger, so
they share one durable and one queue: a turn's `started` execution always
finishes before its `completed` one starts, even when both land in the same
catch-up burst after a restart (two triggers would be two durables with no
order between them, and the add could land after the remove). *Stale Chip
Sweep* runs hourly at minute 51 (pinned; left unset, n8n picks a random minute
on every activation): it asks Candystore for the gateway's invocation events of
the last 48 h, and for every ticket whose latest one is a `completed`/`failed`
at least 10 minutes old it sends that event down the chip line as a remove. The
line only writes when `agent:working` is actually still on the ticket **and the
ticket has not changed since that turn ended** (its `updated_at` is no later
than the ending event's `time` plus 5 s). `agent:working` is also pilot's claim
marker (`px claim` adds it, `px close` removes it) and the label cannot say who
put it there, so a ticket a worker claimed after the PM's turn keeps it; so does
any ticket edited since, and any ticket whose times cannot be read. The live
lane is unchanged: it removes at the real turn end. The sweep is the net under a
failed chip write (a Plane 5xx), an outage longer than the catch-up window, or
an expired durable; a chip that got stuck on a ticket someone then edited has to
come off by hand. Candystore is read at `$CANDYSTORE_URL`
(default `http://127.0.0.1:8683`; the public host sits behind Google OIDC).

## Branding

`src/icons/` holds the icon masters, drawn from the Bloodbank mark at the
repository root. They are the single source of truth. n8n resolves a `file:`
icon next to the `.node.js` that declares it, so `npm run build` fans the
masters out into every compiled node directory and fails the build when a node
declares an icon that no master satisfies. Edit the master, never the copy
under `dist/`.

| Asset | Shipped as | Use |
| --- | --- | --- |
| `src/icons/bloodbank.svg` · `bloodbank.dark.svg` | `dist/nodes/{Bloodbank,BloodbankTrigger}/` | Publisher and trigger canvas icon |
| `src/icons/planeBloodbank.svg` · `planeBloodbank.dark.svg` | `dist/nodes/PlaneBloodbank/` | Plane ingress canvas icon |
| `assets/bloodbank.png` | package tarball | README and package listing |

Palette sampled from the source mark: `#C4222C` blood red and `#8E141C` deep
red on light canvases, lifted to `#D2242F`/`#9C1820` on dark ones; `#FAF8F7`
off-white for the orbit, pulse, and nodes; `#23252C` ink where those marks fall
outside the drop on a light canvas.

## Development and verification

    npm ci
    npm test
    npm run test:live
    npm run deploy              # installs only when the build differs; restarts n8n
    npm run deploy -- --check   # exit 3 when the installed copy is not this build
    npm run deploy -- --force   # reinstall and restart regardless

The deploy identifies a build by a content hash of `dist/` plus
`package.json`, not by its version string, and verifies the installed copy
against it. It copies with `rsync --checksum`: `npm pack` stamps every file with
the same fixed mtime, so a size-and-mtime comparison skips same-length edits.

Two programs run this package, each from its own copy, and both must hold the
same build:

| Reader | Copy | How it changes |
| --- | --- | --- |
| n8n (Plane ingress, Ticket Triage, workflow nodes) | `~/.n8n/nodes/node_modules/n8n-nodes-bloodbank` | `npm run deploy`; takes effect when n8n relaunches |
| Krebs (`krebs tick`: routing and the delegation prompt) | `dist/` in the shared checkout, `~/code/33GOD/bloodbank/integrations/n8n-nodes-bloodbank` | `npm run build` there; takes effect on the next tick |

`dist/` is not in Git, so updating the checkout alone changes neither. Run
`npm run deploy -- --check` from a worktree of `origin/main` to compare both
copies with main without changing either (from the shared checkout, the check's
own build replaces the Krebs copy). To adopt a build, update the shared checkout
and run `npm run deploy` there: it builds the Krebs copy first and then installs
the n8n one. To roll back, revert the commit on main and do the same.

The restart is a relaunch, never `pm2 restart`: `pm2 delete n8n`, then `pm2
start ~/.n8n/ecosystem.config.js` from an empty environment, then `pm2 save`
twice. `pm2 restart` / `reload --update-env` merge the calling shell's whole
environment (every exported key and token) into n8n and write it to
`dump.pm2` in plaintext; `filter_env` applies only to a fresh start. The
ecosystem runs `~/.n8n/n8n-launch`, which unsets credential-shaped variables
and loads only the DeLoSecrets service-account token, so n8n resolves its
`op://` references at runtime and holds no other secret in its environment.

npm test covers schema generation and the shared option shape, trigger and
publisher configuration, canonical envelopes, fail-closed invocation routing,
fleet eligibility / skips / skip events / fences / idempotent command ids,
the Groomed in Todo lane as exported to delonet-n8n-workflows (trigger filter,
own durable, live gate, Fleet mapping, no self-trigger; it reads the export at
`N8N_WORKFLOWS_DIR`, default `~/code/delonet-n8n-workflows/workflows`, and skips
when there is none), the lifecycle lane's wiring as exported (skip and unrouted pushes, the
once-a-day unrouted gate, the reconcile schedule and push, the chip's single
ordered trigger, its Code nodes, its deleted-ticket guards, the claim-during-turn
check and the stale-chip sweep), the reconcile sweep (window, settle, paging
bounds, archived/closed/draft skips, rate-limit reserve and rotation, a recovered
fact identical to the webhook's, `Nats-Msg-Id` only on facts with a stable key,
per-sweep cap, one failed publish reported without sinking the sweep, dry run),
update keys that tell apart the rows of one Plane save, durable trigger delivery
(consumer naming and config, create/update/resume, one-at-a-time ack after the
execution, catch-up window, close semantics) against a fake transport,
byte-identical re-dispatch and the command `Nats-Msg-Id`,
Plane creation/transition/comment normalization against the full schemas,
schema-declared provider aliases, merged board routing, the secret cache,
data filters, JetStream replay and generated samples, and the node icon
contract. npm run test:live proves multi-event subscriptions, command
queue competition, and synchronous command replies against the live NATS
service.
