# BB-53 emitter contract and owner adoption boundary

These are source contracts, not evidence that any emitter is deployed. The
schema-derived [inventory](../../sdk/bb53/inventory.json) is the finite mapping
of all 28 facts (including all audio variants, the command and the ASM edge).
Each row includes exact type/subject/kind, payload meaning, schema path, revision,
SHA-256 and Python/TypeScript export. The separate [exact constants list](../../sdk/bb53/type-constants.json)
is an audit input, not a legacy-name alias table.

## Mapping decisions

All observed bare `audio.*`, `reporting.memory.analyzed`, `repo.*`, `crank.*`,
`system.*`, `project.*` and `agent.*` inputs acquire the `bloodbank.` vendor
prefix. The audio command has **type** `bloodbank.audio.task.start` and **subject**
`bloodbank.cmd.audio.task.start`; a transport marker never belongs in the type.
Hindsight retain/recall/consolidation/refresh_mental_model/delete become,
respectively, `memory.record.retained`, `memory.query.recalled`,
`memory.bank.consolidated`, `memory.mental_model.refreshed`,
`memory.record.deleted`, prefixed `bloodbank.`. These are completed operations,
not commands or inferred activity from analysis reports. No content/query text
travels with them. The memory provider lives in actor/source, not the address.
The ASM fact is `bloodbank.agent.state.transitioned`, an actual returned arbiter
edge (`from_state != to_state`), including stale/gone proposals accepted by it.
BB-51 must preserve authoritative transition identity; this adds no new arbiter.
The existing Lua arbiter returns `from="none"` on a cold session. That sentinel
is allowed **only as `from_state`**, not as a destination or a synonym for
`unknown`. A repeated signal that changes no state emits no edge; self-edges
are refused. Tests execute the real `core.asm._SCRIPT` on an owned disposable
UNIX-socket Redis with TCP disabled; no default Redis or producer is touched.

## Wax source compatibility and required adoption

None of the 12 scoped Wax contracts claims direct compatibility with today's
emitter bytes. Each schema's `x-bb53-adoption` annotation, copied into the
inventory, identifies the read-only source call site and required transformation.
Current Wax already uses canonical types/subjects, but its envelope uses an HTTPS
`dataschema`; adoption must select the registered Apicurio reference and add
`data.schema_version=1` while retaining its existing `data.project="wax"`.
This is coordinated producer/consumer work, not a deployment performed here.

| Facts (prefix `bloodbank.audio.`) | Retained source meaning and required sanitized transformation |
| --- | --- |
| `task.start`, `task.requested` | Existing `item_id`, `ep_slug`, `attempt`; requested keeps its command ID, subject, idempotency key and `invoked_by`. Remove **all `argv`**. The adopting command consumer must resolve the executable/arguments from the owner-local pass registry; this is not a claim that today's consumer can execute an argv-free command. Do not invent `task_id` or `pass_revision`. |
| `task.started` | Retain attempt, observed `pass_version` and command ID; remove argv. |
| `task.completed`, `task.failed`, `task.skipped` | Retain observed attempt, pass version, command ID, duration and changed field names; failed retains reason code/return code, never stderr. Source post-execution skipped events carry no reason in their emitted payload; do not invent one. Pre-run capability/routing skips currently emit no task event and are not claimed as covered. |
| `file.recorded` | Two explicit, mutually exclusive source shapes: registration retains `item_id`, bytes and origin (drop orig_name/path); a return-to-pending transition retains item/from/to/cause (drop evidence). Registration includes manually supplied files and is not proof a recording occurred. |
| `file.sent` | Item entered ledger `archived`, not generic network handoff or playback. Retain item/from/to/cause; drop evidence. |
| `file.closed` | Item entered ledger `complete`, not writer-close. Retain item/from/to/cause; drop evidence. Neither file transition fabricates a file/session ID, media type or mandatory hash absent from the event. |
| `session.started` | Existing capture ID and nullable start time plus observed encoding parameters; remove local `device_source`. |
| `session.ended` | Existing capture ID, duration (nullable), bytes and segment counts; remove local inbox path and content-bearing canonical name. |
| `status.updated` | Existing stream/inbox machine transition, generation and nullable pending count; drop free-form evidence, preserve unknown from/cause/pending values. |

Retained identifiers, reason/cause codes and field names must be sanitized opaque
tokens; a matching character pattern is not proof an arbitrary source value is
nonsecret. No raw argv, stderr, journal/evidence prose, device identity, filename,
path or user content is made safe by relabeling it. The synthetic
`ops/fixtures/bb53-wax-source.json` freezes 13 source-shaped payload variants
(including both `file.recorded` branches) with source file hashes/line references;
its private-looking values are invented test strings, not captured user content.
Tests validate the explicit sanitized projection through canonical and generated
Python boundaries and reject the untransformed private fields. No Wax module,
outbox, publisher, filesystem reader or command runner is imported or executed.

## Mapping separation

No existing fact is reused: audio enrichment is not transcription or harvest;
`task.failed` is not the final-budget `task.exhausted`; the publish fact
`project.artifact.published` has its own contract in
[event-naming.md §11.4](../event-naming.md) and is not in this inventory. A dead-letter fact
requires a durable dead-letter row, not inference that an archive drop was stored. A
malformed message may have no usable id or type, so those two fields are null then;
`error` names fields and error classes, never values from the message.
Attention is not an ASM transition or permission grant. Existing schemas and
addresses stay byte-for-byte unchanged.

## Monitoring counting units and unknowns

`system.service.failed` represents **distinct source failure observations**.
Each member names host, host boot, user manager and UID (explicit null if unknown),
unit/cgroup (explicit null if not evidenced), observed result, process exit code,
status or signal and observed NRestarts (all explicit null when unavailable).
Do not infer 0 from missing evidence. `exit_status` is an observed numeric exit
status for `exit_code=exited`; `signal` is an observed signal for killed/dumped.
NRestarts is diagnostic metadata, never a represented count or dedup key.
`coverage.basis=failed_executions` requires per-execution evidence (invocation or
source execution identity). **OnFailure alone uses
`terminal_failed_state_notifications`**, which may miss intermediate crash-loop
executions and must be reported as partial against execution-based ground truth.
Duplicate callbacks and multiple journal lines describing one execution retain
one `source_record_id` for the observation. An unknown result stays null.

`system.service.restarted` requires an observed completed restart/invocation;
a sampled NRestarts delta is not sufficient evidence. Its coverage basis is
`observed_restarts`. No restart is performed by this repository change.
MONI-3 failure (and the scoped restart contract) remains `manager="user"`.
OOM attribution instead admits `manager="user"`, `"system"`, or explicit null
when unknown; `manager_uid` must be null for system/unknown scope. User-manager
UID may itself be null if not evidenced. Known attribution is preserved, not
erased to pass a privacy filter.

`system.service.oom_killed` admits **confirmed** actions only:

- `killer=kernel`, `kill_unit=kernel_victim`: one evidenced victim-process kill,
  identified by the authoritative kill record/action, not each diagnostic line.
  Distinct explicitly evidenced victim kills can be distinct observations; an
  unproven list of victims cannot multiply one observed action.
- `killer=oomd`, `kill_unit=oomd_cgroup`: one confirmed cgroup kill action,
  regardless of log lines or number of victims; PID/RSS are null (no singular
  victim implied). `unit`/`cgroup` may be null if unattributed. They must not be
  reconstructed from PID recycling or timing. Kernel PID/RSS may be populated
  only when that action's source evidence actually records them; null is not 0.
- Pressure notices, selection/attempt messages, dispatching SIGKILL and missing
  processes alone are not confirmation. They cannot enter this contract as
  `confirmed=true`. The publisher owns evidentiary classification before emission.

Failure and OOM audit rows are separate counters. One evidenced OOM followed by
OnFailure contributes 1 to each row, once after replay. **Never add those rows
as incident count.** `incident_id` and `incident_evidence` are both null unless
the source establishes their association (e.g. the same explicit execution/OOM
result). Correlation or timestamp proximity alone is not source evidence.
These are source-local labels, not global incident IDs: the audit example
persists `[host, boot_id, manager, manager_uid]` and associates matching labels
and evidence **only within that exact partition**. Different hosts, boots or
manager scopes never join merely because opaque strings coincide.

## Windows, identity and durable replay obligations

Normative numeric bounds: windows are half-open `[start,end)`, positive and at
most **300 seconds**; each emitted batch contains **1–100** observations;
`count == len(distinct observation_id)`; initial mode contains exactly one.
First immediate A is durably claimed into an initial batch. A later summary may
contain B/C, **never A again**. A/B/C plus duplicate delivery A totals 3.
Windows partition source occurrence time, not publication time. An observation
at end belongs in the next window. Split >100 members into disjoint chunks.
Monitoring timestamps (envelope time, source window and occurrence time) use
RFC3339 with **0–6 fractional digits**, compared at exact microsecond precision;
extra digits are rejected, never silently truncated at the 300-second or
end-exclusive boundary. Valid timezone offsets denote instants as usual.

Identity functions are available in `core/service_observation.py`:

- observation UUID5 `NAMESPACE_URL` over compact JSON array
  `[type, host, boot_id, manager, manager_uid, source_record_id]`;
- batch/envelope UUID5 over `[type, sorted(observation_ids)]`.

Before hashing, parse the boot UUID to its lowercase hyphenated spelling and
normalize an integral UID to an integer (range 0–4294967294); booleans,
nonintegral numbers and strings are not UIDs. Equivalent UUID case / `1000`
versus `1000.0` inputs therefore produce the same observation identity. The wire
boundary requires canonical lowercase boot UUIDs and JSON **integer-encoded**
UIDs (or null), rejecting integral float encodings too. It does not rewrite
immutable envelope bytes. Source readers must canonicalize before persisting
the outbox; replays reload those bytes, not re-encode them with a new identity.

The source record ID names the authoritative observation, not a callback, line
index, poll, NRestarts value, publisher UUID or timestamp-only guess. Keep source
cursor and boot identity from the journal; source boot differs from publisher
restart. Required bounded evidence strings/cursors are opaque or redacted.

Publishers MUST transactionally persist cursor, per-observation membership,
initial-vs-summary claim, and exact serialized outbox batch **before publishing**.
A retry reloads the saved envelope bytes, including time, source window, mode,
coverage, context and membership; it never re-batches A or refreshes the timestamp.
Consumers persist batch bytes and observation IDs before acknowledgement, and
reject conflicting retries or overlapping batch membership. NATS duplicate
windows alone do not establish deduplication. The SQLite audit fixture exercises
this obligation offline, not a production publisher or waybill implementation.

The replay horizon is **86400 s (24 h)**; durable dedup/membership retention is
**604800 s (7 d)** after the later of source occurrence and first acceptance.
Never evict unacknowledged outbox state. Publishers resume from the durable
journal cursor after process restart. A host reboot changes `boot_id` but not
old saved batches; retain old-boot cursors/memberships for the horizon, and begin
a separate source partition for the new boot. No PID-only identities survive
reboot. Persist partial windows and claims; do not recount after a window closes.
Late records within 24 h enter a new disjoint batch using their original
occurrence window with `late_records` populated. Older records and unavailable
cursors require explicit gap/partial coverage, never silent zero or backfill.
A journal gap sets `journal_gap=true` and a bounded reason; uncertain overlap is
held/reconciled against durable membership, not counted speculatively. The
consumer must retain coverage metadata even for accepted members. A zero-member
gap needs an independent owner health/coverage receipt (not a false positive
count); no zero-count service event is permitted. Absence/idle is not proof of
zero observations. Limits are fixed revision-1 obligations, not optional knobs.

## Privacy

Context is independent of count: **0–5 lines**, each **<=200 characters**.
Before persistence/publication replace raw journal prose with a fixed summary
for an allowed context code (see `_SAFE_CONTEXT`). No raw journal text, command
line, environment, credential, credential-bearing URL, token, user content or
filesystem path is allowed anywhere in monitoring data. The validator refuses
private markers; safe code summaries cannot be substituted with arbitrary prose
merely by claiming `redacted=true`. IDs and error/result tokens must be sanitized
opaque identifiers. An observed systemd cgroup path is permitted solely in the
`cgroup` attribution field (bounded, restricted characters); it is not context
or a general file path. Producers must still inspect their source and sanitize
opaque identifiers: regex guards cannot prove absence of every secret.
Monitoring string checks are field-aware: result/cursor/evidence/identifier
fields accept bounded sanitized tokens, rejecting embedded `key=/home/...`
and `error:/home/...` paths as well as email/credentials. `unit` is validated as
a systemd identifier, so ordinary `app@foo.service` and escaped
`app@foo\x20bar.service` retain their observed identity rather than matching a
blanket email rule. Only the `cgroup` attribution field admits restricted
systemd cgroup paths under user/system/machine slices or init scope; it is not
a general path or free-text escape hatch.

## SDK generation and audit example

Run from repo root:

```
mise run validate:schemas
python3 tools/contracts/generate_bb53.py
python3 tools/contracts/generate_bb53.py --check
python3 ops/smoketest/smoketest-bb53-contracts.py
npx --yes --package typescript@5.9.3 tsc --noEmit --strict sdk/bb53/types.ts sdk/bb53/index.ts sdk/bb53/examples/audit-consumer.ts
```

The full offline suite also requires the `redis-server` executable. Its ASM
probe launches only a disposable UNIX-socket instance with `--port 0`, no
persistence and a private scratch directory, then terminates that owned child.
CI provisions this prerequisite in the source-contract job; no existing Redis
service is started, reconfigured or used.

The wrapper pins `datamodel-code-generator==0.35.0` (Pydantic v2/Python 3.12)
and `json-schema-to-typescript@15.0.4`; commands/flags live in that script.
It bundles **only local** references and rewrites an equivalent `allOf`
intersection because json2ts 15 otherwise drops sibling consts/data. It does not
compile schema types itself or modify canonical schemas. Python model export
names come from titles via `--use-title-as-name`. Generated SDK types are not a
substitute for canonical `validate_envelope`: TypeScript cannot enforce numeric
bounds/conditionals and Pydantic codegen does not implement every JSON Schema
conditional or cross-field rule. Run canonical validation at trust boundaries.
All 28 SDK models are imported and exercised; TypeScript fixture statically
asserts each exact type/kind/subject and payload is typed (not `any`).
`sdk/bb53/examples/audit_consumer.py` loads the exact constants, imports generated
models, validates canonical envelopes and counts distinct persistent memberships.
No network, journal reader or deployment is hidden in the example.

## Pending downstream receipt (AC2)

**Not run / not established:** next waybill audit, deployed emitter revisions,
source-activity observation window and live archive arrival. Only offline
fixture evidence exists here; historical ticket census is not a live receipt.
The owner gate must collect for every inventory producer/family: deployed
revision and adoption timestamp, exact UTC half-open observation window,
ground-truth distinct IDs plus coverage gaps, exact `waybill audit` invocation
and saved output, deduplicated represented counts and declared/legacy-name
results. Idle or unadopted producers stay pending. No schema declaration may
hide old-name drift, missing traffic, partial coverage or transport loss.

Owner work remains with Wax/audio and reporting/Hindsight/repo/crank producers,
MONI-3 (failure), MONI-4 (OOM), BB-47 (attention), BB-51 (ASM), and the dead-letter
producer (Candystore, CANDYS-79). This work authorizes no live
emission, backfill, host change, installation, timer, restart, registry upload,
package publication, archive repair or waybill implementation.
