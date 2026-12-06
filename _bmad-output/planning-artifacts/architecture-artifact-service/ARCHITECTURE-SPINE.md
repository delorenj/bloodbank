---
name: 'artifact-service (I-16 command-first artifacts)'
type: architecture-spine
purpose: build-substrate
altitude: initiative
paradigm: 'command-sourced single writer: one command door, one writer service with an idempotency ledger and a transactional outbox, destinations as fact consumers (claim check for large bytes)'
scope: 'Every artifact producer (artifacts skill publish.py/video.py, artifact-sidecar, every script that shells publish.py) and every artifact destination (MinIO projects/share, R2 video, DeLoDocs vault, later sinks). Governs epics 1-5 in ../epics-artifact-service.md.'
status: final
created: '2026-12-04'
updated: '2026-12-04'
binds: [I-16, epic-1, epic-2, epic-3, epic-4, epic-5]
sources:
  - 33GOD/_bmad-output/planning-artifacts/initiatives.md (I-16)
  - schemas/bloodbank/project/artifact.published.json
  - services/agent-hooks/core/validate.py (assert_project_invariants, project_artifact_published_ids)
  - docs/event-naming.md (sections 3, 4, 5, 11)
  - compose/nats/streams.json + live /jsz 2026-12-04
  - ~/code/skillex/all-skills/artifacts/{SKILL.md,scripts/publish.py,video.py,bus.py}
  - services/artifact-sidecar, services/artifact-vault-projector, ops/live/artifact-parity.py
  - 33god-platform/components/artifact-service.yaml (Atlas record, status planned)
companions:
  - ../epics-artifact-service.md
  - ../../implementation-artifacts/sprint-status.yaml
  - ~/code/skillex/all-skills/artifact-service/SKILL.md (authoritative rules while under construction)
---

# Architecture Spine: artifact-service (I-16)

**Belsky level.** The asker's level is "my publish.py run"; this spine builds for the level
above it: every producer that makes an artifact and every destination that receives one. A new
producer only learns the command. A new destination only subscribes to the fact.

## Rails

Load the `artifact-service` skill (`~/code/skillex/all-skills/artifact-service/SKILL.md`, visible in every bloodbank session and in the loop clone) before touching anything under I-16. It is authoritative for the one-door rule, the hard invariants and which producer path is live right now (its "Construction status" table). `bmad-build-auto` sessions and reviewers load it first; this spine holds the design, the skill holds the rules.

## Design Paradigm

**Command-sourced single writer.** An artifact exists because a command asked for it. One
service owns artifact storage; it keeps an idempotency ledger and a transactional outbox, and it
announces each result as a fact. Large bytes travel by **claim check**: they are staged
content-addressed, and the command carries only `sha256:<hex>` references.

```mermaid
flowchart LR
  subgraph Producers
    P1[publish.py / video.py<br/>thin client + spool]
    P2[artifact-sidecar]
    P3[scripts that shell publish.py]
  end
  ST[(MinIO artifact-staging<br/>sha256/&lt;hex&gt;, private, 10d)]
  CMD{{bloodbank.cmd.project.artifact.create<br/>BLOODBANK_COMMANDS 7d}}
  SVC[artifact-service<br/>ledger + outbox]
  RPY{{bloodbank.rpy.project.artifact.create}}
  S1[(MinIO projects / share)]
  S2[(R2 video)]
  EVT{{bloodbank.evt.project.artifact.published}}
  V[artifact-vault-projector<br/>DeLoDocs vault]
  CS[Candystore]
  PAR[artifact-parity]
  P1 & P2 & P3 -->|stage bytes over 512 KiB| ST
  P1 & P2 & P3 -->|command| CMD --> SVC
  ST -->|read + re-hash| SVC
  SVC -->|only writer| S1 & S2
  SVC --> RPY --> P1 & P2
  SVC -->|outbox| EVT --> V & CS
  PAR -.reads ledger, storage, Candystore.-> SVC
```

Dependency rule (also AD-21): producers depend on the bus and the staging bucket only; the
service depends on the bus, staging and storage; sinks depend on the fact only. No arrow points
back into a producer, and none points from a sink to the service.

## Invariants & Rules

### AD-1: One door [ADOPTED]

- **Binds:** every producer, all epics
- **Prevents:** a second ingress (direct `mc`/R2 writes, events inferred after the fact) that lets storage and events drift.
- **Rule:** The only way to create an artifact is the command type `bloodbank.project.artifact.create` (kind `command`, subject `bloodbank.cmd.project.artifact.create`, `delivery: single_consumer`). It is answered on `bloodbank.rpy.project.artifact.create`. Deletion is the sibling command `bloodbank.project.artifact.delete` (AD-17). No producer writes storage or emits `project.artifact.published` itself once its migration story ships.

### AD-2: One writer [ADOPTED]

- **Binds:** epic-1..5, `services/artifact-service`
- **Prevents:** two writers of one location, and facts emitted for bytes nobody verified.
- **Rule:** `services/artifact-service` (systemd user unit `bloodbank-artifact-service.service`, JetStream durable `bloodbank-artifact-service`) is the only holder of write credentials for MinIO `projects` and `share` and R2 `video`, and the only emitter of `project.artifact.published` with `origin.basis = artifact_service`. Every other component reads storage or consumes the fact.

### AD-3: One schema file covers the command and its reply

- **Binds:** epic-1 contract, validator
- **Prevents:** a reply schema that `validate_envelope` never loads. `_schema_path_for` resolves by `type` only, and a reply has the same `type` as its command.
- **Rule:** `schemas/bloodbank/project/artifact.create.json` (and later `artifact.delete.json`) holds `$defs.command_data` and `$defs.reply_data` and selects between them with `if kind == "command"` / `if kind == "reply"`. `_schema_path_for` is not changed. `kind: reply` requires only the base fields plus `actor` (section 11), as today.

### AD-4: Command data shape

- **Binds:** every producer, the service, `bb emit --check`
- **Prevents:** producers and the service disagreeing on host, location or bytes.
- **Rule:** `data` is `additionalProperties: false` at every level:

  ```text
  schema_version: 1
  project:  {slug (event slug [a-z0-9-], <=64), name}
  artifact: {name [a-z0-9][a-z0-9._-]* <=200, kind page|file|folder|video|gallery,
             audience internal|external, title?, entry (relative path; page/file/folder),
             url_date YYYY-MM-DD (iff host minio-projects),
             share_token hex16-64 (iff host minio-share),
             manifest_sha256 (request manifest, AD-5), files[1..2000]}
  files[]:  {path (relative, no '..', no abs path, no control characters, no newline, <=512 chars), sha256, bytes, media_type,
             EXACTLY ONE OF inline {encoding utf8|base64, data} | ref "sha256:<sha256>"}
  options:  {index: bool (default true), allow_link: [str]}          # --no-index, --allow-link
  video:    {...}  # epic 3 only (AD-4a below); refused before epic 3 ships
  origin:   {tool publish.py|video.py|artifact-sidecar, machine, agent?{cli,session_id,agent_name},
             requested_at RFC3339}
  ```

  **Host is derived, never sent:** audience `external` means `minio-share` (page/file/folder only; external video is `rejected`). Audience `private` (epic 5, story 5.1; used by the sidecar for captures) means `minio-private`: bucket `artifact-private`, no anonymous access, page/file/folder only, no hubs, readable only with a credential. Internal video/gallery means `r2-video`. Everything else means `minio-projects`. Before story 5.1 ships, `audience: private` is refused by the schema. **AD-4a:** epic 3 adds `artifact.video {title, description, poster ref|at_seconds, captions ref, indexable, token, token_source existing|minted|explicit, burn_title}` and `artifact.items[]` for galleries, both additively.

### AD-5: Idempotency key = the published-id formula

- **Binds:** client, service, validator, `bb-emit`
- **Prevents:** a replayed or resent command creating a second artifact, or a second key formula drifting from the fact's.
- **Rule:** `idempotency_key = uuid5(6f1b0c4e-3d2a-5b8e-9c71-a0b1c2d3e4f5, "<host>|<slug>|<url_date or ''>|<name>[|<share_token_sha256>]|<request manifest_sha256>")`. The manifest is sha256 over the sorted lines `"<path> <sha256>\n"`. This is `project_artifact_published_ids` with one refinement: a `minio-share` location appends `share_token_sha256`, in both the key and the fact's `artifact_id`/`id`. Without it, the same bytes shared under a new token would dedupe to the old token and the new URL would be empty. The validator recomputes the key. `bb-emit` derives it for this type the same way it already derives `system.multiplexer.resume`. `command_id` = envelope `id` = `Nats-Msg-Id`: a uuid4 minted once at spool time and identical on every resend. The service stores page/file/folder bytes verbatim (AD-10), so for those kinds `idempotency_key == published event id`. For video and gallery the fact id covers the outputs, and the ledger maps key to fact ids.

  **`duplicate` is judged against the location's current head, not against history.** The location row (AD-12) stores `head_key` (the idempotency key currently live), `head_meta_sha256` (sha256 over `entry`, `title`, every `media_type` and `options.index`) and a `deleted` tombstone flag. A command is `duplicate` only when its key equals `head_key`, its meta digest equals `head_meta_sha256` and the location is not deleted. Same key with a different meta digest is applied (Content-Type, entry link and hubs are rewritten; the fact id is unchanged, so consumers dedupe it). A key that equals an *older* head (publish A, then B, then A again, or A again after a delete) is applied and answered `published`, never `duplicate`: otherwise the receipt would say duplicate while the URL serves B. Known limit: the fact id cannot tell A-again from the first A, so Candystore's ON CONFLICT dedupe swallows that second fact; parity treats object mtime newer than the fact as a republish (Deferred).

### AD-6: Envelope linkage

- **Binds:** command, reply, fact
- **Prevents:** broken causation chains and project-invariant failures on non-event kinds.
- **Rule:** `assert_project_invariants` runs on every project-domain kind, so the command, the reply and the fact all carry `ordering_key: project:<slug>` and `data.schema_version: 1`. Command: `correlationid` = `$BLOODBANK_CORRELATION_ID` or `command_id`; `causationid` = `$BLOODBANK_CAUSATION_ID` or null (the sidecar uses its source agent event id). Reply: `causationid = command_id`, the command's `correlationid` and the command's `actor`. Fact: `causationid = command_id` and the command's `correlationid`. Its `producer` and `service` are `artifact-service`, `actor.agent_id` is `bloodbank.service.artifact-service`, `origin.basis` is `artifact_service`, and `origin.tool`, `machine` and `agent` are copied from the command's `origin`. The validator enforces that `basis artifact_service` holds exactly when `producer == artifact-service` and `causationid` is a uuid.

### AD-7: Reply states

- **Binds:** service, every client
- **Prevents:** clients guessing what a silence or a partial answer means.
- **Rule:** `reply_data.state` ∈ `accepted` (interim, heavy lane only) | `published` | `duplicate` | `superseded` | `rejected` | `failed`. Every state except `accepted` is terminal. A reply carries `command_id`, `idempotency_key`, `state`, `artifact {artifact_id, host, kind, name, url_date?, entry_url?, share_token_sha256?, file_count, bytes_total, manifest_sha256}`, `event_ids[]` (published/duplicate), `indexes {date_index_url, project_index_url}?` (minio-projects with index on), `url_changed?` (video), and `error {code, message, retryable}` (rejected/failed). `rejected` is permanent: contract, digest mismatch or policy. `failed` is retryable by resending: a staged blob is missing, or retries are exhausted. **`failed` is not sticky in the ledger**: a resend of the same `command_id` after a `failed` re-runs the pipeline instead of replaying the stored reply (only `published`, `duplicate`, `superseded` and `rejected` rows are final). Without this, a re-staged blob could never rescue a command. A `minio-share` reply never carries `entry_url` or the token.

### AD-8: Size limit and claim check

- **Binds:** client, service, staging bucket
- **Prevents:** commands over NATS `max_payload` (1 MiB live), bytes on the bus disk, and trusting unverified staged bytes.
- **Rule:** A serialized command is at most 512 KiB (the validator checks the length). The client inlines files smallest-first while the command stays under the limit and stages the rest. Staging is MinIO bucket `artifact-staging`, key `sha256/<hex>`, no anonymous access, with an ILM rule that expires objects after 10 days. `ref` must equal `"sha256:" + sha256`. The service re-hashes every byte it reads, inline or staged, and rejects a mismatch. Staged objects are never artifacts, never public, and never deleted by the service; ILM is the only reaper. A client re-uploads a blob unless HEAD shows it was staged less than 24 h ago, because a skipped PUT does not refresh the expiry clock.

### AD-9: Retention ladder

- **Binds:** BLOODBANK_COMMANDS, staging ILM, client spool
- **Prevents:** a command losing its bytes or itself during a long outage.
- **Rule:** The **client spool is the delivery guarantee**; stream retention is a convenience that shortens outages. `BLOODBANK_COMMANDS.max_age = 7d` (was 1d) in `compose/nats/streams.json`, applied live **only after the story 1.3 consumer audit passes** (10 existing durables, none consumes `bloodbank.rpy.>`): a stale `agent.invocation.start`, `cron.candybar.invoke`, `billing.*` or `system.multiplexer.resume` acting up to 7 days late is a worse failure than a resend. Any such consumer needs a staleness guard (skip when envelope `time` is older than 24 h) before the raise; if a guard cannot land, `max_age` stays 1d and the spool alone carries artifacts (nothing else changes). Staging expiry is 10d, longer than 7d, so any command still in the stream has its blobs. The client spool holds the command and copies of its blobs until a **terminal** reply, and every resend re-runs the staging step (AD-8) first. Expected order: spool (unbounded) > staging (10d) > stream (7d). **Replies share this workqueue stream** (`bloodbank.rpy.>`) and nothing acks them, so they stay until `max_age`: at 7d the stream holds up to 7 days of replies (about 2 KiB each; metric `artifact_service_stream_bytes` and story 1.3 measure it). That is accepted, not free. **As built (story 1.3 audit 2026-12-04, DW-57 2026-12-06):** every live durable (11, including this service) declares a staleness bound or an exemption (`compose/nats/streams.json` `retention_audit.staleness`, contract `docs/command-staleness.md`). The three hermes-gateway lanes, the candybar executor and steward, pilot's harvest start and the sentinel refuse a command past their own bound and answer `expired`; cancel, mercury-hook, harvest publish and artifact-service are exempt for stated reasons (artifact-service: replay is idempotent and ordered by producer intent, so a week-old create republishes exactly what its client still wants). `max_age` is 7d live and in `streams.json`, so the ladder reads spool > staging (10d) > stream (7d).

### AD-10: Service processing order

- **Binds:** `services/artifact-service`
- **Prevents:** a reply or fact for bytes that are not stored and verified, and a fact without a durable record.
- **Rule:** validate (`assert_contract` + JSON Schema; a `rejected` reply is also written to the ledger when `command_id` parses) → ledger (same `command_id` with a final row: resend the stored reply; a `failed` row re-runs) → location head (AD-5 `duplicate` rule; AD-12 `superseded`) → materialize (decode or fetch, then re-hash) → policy (AD-14) → write objects (boto3, `Content-Type` with `charset=utf-8` for text types; bytes verbatim, no BOM) → verify anonymously over https (sha256 per object) → prune objects at the location that are not in the new manifest → rewrite the day and project hubs (best effort, serialized per project) → **one sqlite transaction**: ledger row with the reply, plus an outbox row with the fact → publish the reply → ack → the outbox publishes the fact (`Nats-Msg-Id = event id`, retried until acked). A transient storage or verify error naks with backoff. When `max_deliver` is exhausted, the service replies `failed` and writes a dead-letter row holding ids, location hash and error only (no inline bytes, no share token). A deterministic media failure (ffprobe or ffmpeg rejects the file) is `rejected`, never retried 20 times.

### AD-11: Crash and replay

- **Binds:** service state
- **Prevents:** duplicate artifacts, or lost facts, after a crash at any step.
- **Rule:** Every step before the commit is idempotent for a given key: the same objects and keys are rewritten. Redelivery after the commit answers from the ledger. Facts are emitted only from the outbox. A `published` reply means the bytes are verified and the fact is durable in the outbox, not necessarily on the bus yet.

### AD-12: Order and concurrency

- **Binds:** service
- **Prevents:** an old redelivery or a late resend overwriting newer bytes, and racing hub rewrites.
- **Rule:** Commands for one location (`host|slug|url_date|name[|token_sha256]`; the ordering location of an `r2-video` command is `r2-video|<name>`, with no slug, because its URL `<token>/<name>` does not depend on the project, while the wire ids and the fact keep the slug) apply in JetStream stream-sequence order. `origin.requested_at` is consulted only for a command the client marked as a late send (NATS header `Bb-Resend: <n>`, set on every send that is not the first attempt of the run that built it): when its `requested_at` is older than the location's watermark and it is not in the ledger, it is answered `superseded` and not applied. A first-attempt command is never superseded, so a Mac clock running behind cannot swallow the owner's publish. The watermark stores `share_token_sha256`, never the token. Processing is serial per location, and hub rewrites are serial per project. **As built:** the location row keeps `head_seq` (the highest stream sequence applied or answered `duplicate`); under the location lock a delivery whose sequence is below it is answered `superseded` (it lost the race for the lock, or is an old redelivery), because a worker pool alone does not preserve stream order. A delivery without a sequence is unordered by it. Workers send `+WPI` while waiting on a location or project lock and between prune deletes. Lanes: fast (page/file/folder, concurrency 4) and heavy (video/gallery, concurrency 1, transcode under `heavy`, `+WPI` progress acks plus one `accepted` reply). Consumer: pull, explicit ack, `ack_wait` 120s, `max_deliver` 20 with backoff. **Both lanes send `+WPI` progress acks** (a 2000-file folder takes longer than 120 s), and a redelivery of a `command_id` that is in flight in this process is acked-away at once without work, so a slow command is never processed twice in parallel.

### AD-13: Thin client contract

- **Binds:** publish.py, video.py, bus.py, every script that shells them
- **Prevents:** breaking callers that parse the receipt, and losing a publish when the bus or service is down.
- **Rule:** The CLIs and flags are unchanged. Flow: build the command → write the spool entry (mode 0600; command + blob copies under `${XDG_STATE_HOME}/artifacts/command-spool/`) → stage refs → SUB to the reply subject (one subject carries every client's replies, so the client keeps only the reply whose `causationid` equals its `command_id`) → PUB the command (HPUB, `Nats-Msg-Id = command_id`, wait for PubAck) → wait for the terminal reply (20 s for page/file/folder, 30 min for video/gallery) → receipt. The receipt keeps `ok`, `entry_url` and the URL as the last stdout line, and adds `state` (published|duplicate|pending|rejected|failed) and `command_id`. `ok` is true for published, duplicate and pending. Exit 1 only on rejected or failed, or on a local error before the spool write. Every run, and `bus.py --replay`, resends spooled commands that are due: the spool entry records `last_sent_at` and `sends`, and a command is due after `min(10 min x 2^sends, 24 h)` (`--replay` ignores the backoff). Without the backoff every `publish.py` run during a long outage would re-publish every pending command into the stream, because the stream's duplicate window is 120 s. The resend is the status query. The spool entry is dropped on `published`, `duplicate`, `superseded` and `rejected`; a `rejected` entry moves to `.rejected/` and **every later run prints one stderr line per `.rejected` entry** (a policy refusal that arrives after `pending` would otherwise leave a printed URL that never exists); a retryable `failed` keeps the entry. On the service path the client never emits `project.artifact.published` itself and never uploads to `projects`/`share`/`video`. `--dry-run` sends, stages and spools nothing. `bus.py --pending` lists them with their URLs. The URL is computed at send: minio-projects and share from the command; r2-video from the token the client resolved read-only from R2 or minted (AD-4a). The service has authority on a token conflict and the receipt marks `url_changed`. One flag, `ARTIFACTS_VIA_SERVICE`, selects the path per tool until phase 5 deletes the legacy path.

### AD-14: Content policy lives only in the service

- **Binds:** service, clients
- **Prevents:** two copies of the refusal rules drifting (credential names, private-key material, share internal-link lint).
- **Rule:** The service enforces `REFUSE_FILES`, `KEY_MATERIAL` and, for share, the internal-link lint with `options.allow_link`. These move from publish.py into `services/artifact-service`. Refusal is `rejected` with `error.code` ∈ `credential_file | key_material | internal_link | ...`. Clients carry no copy. The only checks a client still makes are local: the path exists and the flags are valid.

### AD-15: Storage layout unchanged [ADOPTED]

- **Binds:** service, parity, every consumer of URLs
- **Prevents:** link rot and a second URL scheme.
- **Rule:** `projects/<slug>/<url_date>/<name>/<path>`, `share/<token>/<name>/<path>`, R2 `video/<token>/<name>` plus content-hashed media, hubs `index-<hub token>.html`. The project path segment is `data.project.slug` (the live bucket has no prefix containing `.` or `_`). Legacy `<project>/<uuid>/` trees are untouched.

### AD-16: Destinations consume the fact

- **Binds:** artifact-vault-projector (epic 4), any later sink
- **Prevents:** a sink coupling to producers or to the service, and a sink that silently drops artifacts.
- **Rule:** The vault sink is a durable on `bloodbank.evt.project.artifact.published` in `services/artifact-vault-projector`. It never calls the service. For `minio-projects` it fetches files by anonymous https GET and sha-checks them against the fact manifest, then writes `<mapped Projects/<Name>>/<YYYY-MM-DD>/<name>/...` plus a `<name>.md` pointer note. `r2-video`, `minio-share` (no URL, `share_token_sha256` only) and artifacts over 64 MiB get the pointer note only. `minio-private` (epic 5) is fetched with the sink's own read-only credential (`op://` ref) and written like `minio-projects`; the pointer note carries no URL. The date is `url_date`, else `published_at` in America/New_York. The existing mapping, hold, no-clobber and deterministic `-<sha8>` rules apply unchanged. The sink never deletes.

### AD-17: Every storage mutation is a fact

- **Binds:** service, contract (section 8 allowlists)
- **Prevents:** deletes that bypass the door once writes are locked (`video.py --delete` breaks otherwise).
- **Rule:** `bloodbank.project.artifact.delete` (command, location plus `command_id`) leads to `bloodbank.project.artifact.deleted` (fact). This adds `delete` to COMMAND_ACTIONS and `deleted` to EVENT_ACTIONS. The service deletes the objects, purges the Cloudflare cache for r2-video, sets the location's `deleted` tombstone (so the same content republished later is applied, not `duplicate`), then emits the fact. A delete is ordered against creates by the same watermark rule as AD-12. `video.py --delete` becomes a thin client of it (epic 5).

### AD-18: Storage writes locked to the service

- **Binds:** epic-5, MinIO, R2, every agent machine
- **Prevents:** a direct write that parity would only detect later.
- **Rule:** Agent-machine credentials can stage (`artifact-staging` Put/Head) and read, but cannot write or delete in `projects`/`share`/`artifact-private`, and hold only an R2 read token for `video`. A direct `mc cp` into `projects` returns AccessDenied, and that refusal is the acceptance proof. Root and admin keys live only in DeLoSecrets (break-glass). **Fact found 2026-12-04:** the `delo` mc alias on big-chungus is the MinIO root credential and also serves other buckets (`recordings`, `holocene-auto`, the legacy `projects/<project>/<uuid>/` ship board written by `33god-platform/aperture/scripts/update-ship-board.sh`). So the lock is a **new scoped alias** (`ARTIFACTS_MC_ALIAS`, already honored by publish.py) for artifact tooling, and removing root from an agent machine is only allowed after story 5.4's inventory shows every remaining `delo` writer migrated or given an explicit scoped grant. Rollout order is fixed: scoped user created, each machine's alias switched and proven by a real publish, the service's own credential proven separate (it must never be the agent alias), only then root removed from agents; the policy JSON saved before each step.

### AD-19: Secrets and hygiene

- **Binds:** service unit, contract
- **Prevents:** credentials or bearer links leaking into files, events or logs.
- **Rule:** Every credential (MinIO artifact-service user, R2 token, Cloudflare purge token, hub token) is an `op://DeLoSecrets/...` ref resolved at unit start (`op run`), never written to disk in plaintext. Commands, replies and facts carry no absolute path, no presigned URL and no share URL. The share token appears in exactly one field, `command.data.artifact.share_token` (plus the client's 0600 spool file). The ledger, watermark, dead-letter rows, metrics and the service's journald logs hold `share_token_sha256` or nothing; the service never logs a command body. Candystore ingests no `cmd`/`rpy` subjects, and none is added.

### AD-20: Observability

- **Binds:** service, artifact-parity
- **Prevents:** a silent backlog, and high-cardinality labels.
- **Rule:** The service writes a node-exporter textfile (`~/.local/state/node-exporter-textfile/artifact-service.prom`) every 30 s: `artifact_service_commands_total` (labels: state, kind, host), `artifact_service_command_seconds_sum` and `_count` (label: kind), `artifact_service_outbox_pending`, `artifact_service_dead_letters`, `artifact_service_stream_bytes` (BLOODBANK_COMMANDS size, read from the stream info), `artifact_service_last_success_timestamp`. Labels are never ids. Logs go to journald and from there to Loki. Parity legs are in the Observability section below.

### AD-21: Dependency direction

- **Binds:** all components
- **Prevents:** cycles and hidden RPC.
- **Rule:** producer → (bus, staging); service → (bus, staging, storage); sink → fact. The service never reads Candystore, never calls a producer or a sink, and exposes no query API: a resend is the query. Services are reached only over the bus (repo law).

## Failure Modes: What the Client Sees

| Failure | Service behavior | Client receipt |
| --- | --- | --- |
| Bus down at send | none | `pending` (spooled), URL printed, exit 0; resent on the next run or `--replay` |
| Service down | command waits in the stream for up to 7d (7d, AD-9; then the spool alone) | `pending` after timeout; spool resends until a terminal reply |
| MinIO down at staging | none | blobs stay in the spool, `pending`; re-staged on resend |
| Staged blob missing or expired | `failed` (retryable, `staged_blob_missing`), ack | spool re-stages and resends |
| Digest mismatch, contract, policy | `rejected` (permanent), ack | `ok:false`, exit 1 (or `.rejected` spool entry when it surfaced on a later run) |
| Storage or verify transient error | nak with backoff, up to 20 deliveries, then `failed` and a dead-letter row | `pending` while retrying, then `failed` |
| Crash after commit, before reply or ack | redelivery answered from the ledger | the stored reply |
| Older resend after a newer publish to the same location | `superseded` (only for a `Bb-Resend`-marked late send), nothing written | `state: superseded`, URL shows the newer bytes |
| Resend after a retryable `failed` (blob re-staged) | pipeline re-runs (failed is not sticky) | the new terminal reply |
| Policy refusal arrives after the client printed `pending` | `rejected`, ack | spool entry moves to `.rejected/`; every later run prints a stderr warning; parity `command` leg counts it |
| Service down for days while runs continue | commands wait; the client resends on a backoff, not every run | `pending`, spool intact |
| Same bytes, same location | `duplicate` | `ok:true`, same URL |
| Events stream down | outbox retries the fact; the reply still says `published` | unaffected |

## Sinks

The DeLoDocs vault (AD-16) is the first. A new destination is a new durable on
`project.artifact.published`, owned by its own component, and must follow AD-16's shape: no
producer or service call, verify bytes against the manifest, hold rather than drop, never delete.

## Producer Migration

| Order | Producer | Change | Epic |
| --- | --- | --- | --- |
| 1 | `publish.py` (page/file/folder, inline) | thin client behind `ARTIFACTS_VIA_SERVICE=1` | 1 |
| 2 | `publish.py` (folders, binaries, share) | claim check, default on | 2 |
| 3 | `video.py`, `--gallery` | thin client; transcode moves into the service | 3 |
| 4 | artifact-sidecar | sends `artifact.create` (audience `private`, host `minio-private`) instead of emitting `artifact.created` | 5 (stories 5.1, 5.2) |
| 5 | scripts that shell publish.py (atlas.py, atlas-drift.sh, factory-forge.sh, waybill, asks-ledger, holocene reviews.ts, tolt owner-desk, gib qa) | none needed; compatibility proven per caller (story 2.4) | 2 |
| 5b | direct `mc` writers found by inventory (`aperture/scripts/update-ship-board.sh` overwrites `projects/33god/<uuid>/g33-ship-board` in place) | migrate to `publish.py` with a fixed `--name`/`--date`, or a documented scoped grant on that one prefix | 5 (story 5.4) |
| 6 | everyone | storage lock; legacy path and `ARTIFACTS_BUS` removed | 5 |

## Security

- Bucket lock (AD-18), proven by a refused write rather than by a dashboard.
- No secrets, absolute paths or share URLs in any envelope (AD-19). The share token appears once, on the operational stream only.
- Hub URLs (which carry the hub token) travel only in replies, on the operational stream.
- Staging is private. ILM expiry bounds how long rejected bytes (for example an accidental key file) live there to 10 days.

## Observability

- **Metrics:** AD-20.
- **Parity legs** (`ops/live/artifact-parity.py`): `command` (epic 1: every ledger row has a terminal state; `published` rows have their fact in Candystore; spooled or pending commands older than grace are counted), `published` (becomes an audit in epic 5: a storage location whose objects are newer than the recorded cutover timestamp and that has no ledger row means a direct write, which should be impossible; locations older than the cutover and the legacy `<project>/<uuid>/` layout are pre-ledger and ignored), `sidecar` (epic 5: holds plus commands awaiting a terminal reply; the `artifact.created` count comparison retires), `vault` (epic 4: published facts with no projection), `hook` (unchanged). The parity script opens the service's sqlite read-only (`mode=ro`, the precedent it already follows for the sidecar), not through any service API. Success means every leg reads 0 for 7 consecutive days after the last producer migrates (`artifact_parity_zero_streak_days`).

## Rollout and Rollback

| Phase / epic | Rollout | Rollback |
| --- | --- | --- |
| 1 contract + skeleton | schemas and validator land (additive); `max_age` set to 7d live once the consumer audit passes; unit installed; `ARTIFACTS_VIA_SERVICE=1` opt-in for publish.py | unset the flag (legacy path untouched); stop the unit; `max_age` back to 1d (safe: the guards are independent of it) |
| 2 claim check, default on | `artifact-staging` + ILM; flag default 1 for publish.py | `ARTIFACTS_VIA_SERVICE=0` (the legacy path stays until phase 5) |
| 3 video + gallery | heavy lane; video.py honors the flag | `ARTIFACTS_VIA_SERVICE=0` for video.py |
| 4 vault sink | new projector durable (DeliverPolicy NEW plus explicit backfill) | disable the durable; facts keep flowing |
| 5 producers + lock | private host, sidecar on commands, delete command, scoped credentials and inventory, then the lock, legacy path deleted, reconciler rebased | restore the saved MinIO policy JSON and R2 token (saved before each step); `git revert` the sidecar and client commits |

## Consistency Conventions

| Concern | Convention |
| --- | --- |
| Naming | service dir `services/artifact-service`, python package `artifact_service`, unit `bloodbank-artifact-service.service`, durable `bloodbank-artifact-service`, staging bucket `artifact-staging`, flag `ARTIFACTS_VIA_SERVICE` |
| Ids | command_id uuid4 (stable across resends); idempotency_key and fact ids uuid5 (AD-5); `Nats-Msg-Id` = envelope `id` |
| Time | `requested_at`/`published_at` RFC 3339 UTC `Z`; `url_date` is the client's local date, fixed at send |
| Errors | reply `error {code, message, retryable}`; codes are snake_case and stable |
| State | sqlite under `~/.local/state/artifact-service/state.sqlite3` (WAL, 0600): `ledger`, `location_watermark`, `outbox`, `dead_letter`; one transaction per command commit |
| Config | env `ARTIFACT_SERVICE_*`; secrets only as `op://` refs (AD-19) |
| Tests | `services/artifact-service/tests`, runnable as `python3 -m pytest tests` with no nats-py/boto3 installed (fakes; runtime imports live in `adapters/`), which is the `.bmad-loop/policy.toml` verify gate |

## Stack

| Name | Version |
| --- | --- |
| Python (service runtime) | 3.14.4 (mise) |
| nats-py | 2.17.0 |
| boto3 | 1.44.18 |
| jsonschema (validator) | 4.26.0 |
| NATS server / JetStream | 2.10.29 |
| MinIO server | RELEASE.2025-09-07T16-13-09Z |
| Client scripts (publish.py, video.py, bus.py) | stdlib python3, macOS system python included |

## Structural Seed

```text
services/artifact-service/
  pyproject.toml              # nats-py, boto3 (runtime only)
  artifact_service/
    contract.py               # build/validate command, reply, fact (imports core.validate)
    ledger.py                 # sqlite: ledger, watermark, outbox, dead_letter
    pipeline.py               # AD-10 order, pure (ports injected)
    policy.py                 # AD-14 refusals (moved from publish.py)
    hubs.py                   # day/project index pages (moved from publish.py)
    video.py                  # epic 3: probe/encode/poster/captions/page (moved from video.py)
    adapters/{nats_bus.py, s3_store.py, https_verify.py}
    metrics.py                # AD-20 textfile
    __main__.py               # run | --status | --dead-letters | --retry
  tests/
ops/systemd/artifact-service/bloodbank-artifact-service.service
schemas/bloodbank/project/artifact.create.json   (+ artifact.delete.json, artifact.deleted.json in epic 5)
```

```mermaid
sequenceDiagram
  participant C as publish.py (client)
  participant SP as client spool
  participant ST as artifact-staging
  participant JS as BLOODBANK_COMMANDS
  participant S as artifact-service
  participant M as MinIO projects
  participant E as BLOODBANK_EVENTS
  C->>SP: write command + blob copies
  C->>ST: PUT sha256/<hex> (refs only)
  C->>JS: PUB cmd (Nats-Msg-Id=command_id)
  C-->>C: print deterministic URL, wait for reply
  JS->>S: deliver
  S->>ST: GET + re-hash
  S->>M: PUT objects, verify over https, prune, hubs
  S->>S: commit ledger + outbox
  S->>JS: reply published (rpy)
  JS-->>C: reply -> receipt ok, drop spool entry
  S->>JS: ack command
  S->>E: fact artifact.published (outbox)
```

Deployment: everything server-side runs on big-chungus (systemd user units, NATS container
`bloodbank-nats`, MinIO behind `s3.delo.sh`). Clients run on big-chungus and the Macs, reaching
NATS over the tailnet (`nats://big-chungus.burro-salmon.ts.net:4222`) and MinIO through the
`delo` mc alias until epic 5 scopes it.

## Non-goals

- No new artifact host, URL scheme, or move of legacy layouts.
- No query or HTTP API on the service; a resend is the status query.
- No Candystore ingestion of commands or replies.
- No Dapr wiring for this service (nats-py direct, as the sidecar does).
- No re-publishing of historical artifacts through the service; backfilled facts stay as they are.
- No HA, multi-node or cross-region service.
- No artifact version browsing beyond what the date layout already gives.
- No transcoding of anything but video and audio (audiogram).
- No deletion of staged blobs by the service (ILM only).
- No client-side content-policy checks (AD-14).

## Deferred

- **Revert fidelity**: an A, B, A republish emits a fact whose id equals the first A's, so Candystore's dedupe drops it. Parity compares object mtime to the fact time. Revisit only if a consumer needs reverts as events.
- **Per-message TTL for commands**: needs NATS 2.11+ (live is 2.10.29); stream-wide `max_age` is enough for now.
- **Folders over 255 files**: the fact manifest stays capped at 255 (existing contract), so for those folders the key and the fact id differ. Accepted; revisit if a producer hits it.
- **Retiring `project.artifact.created`**: it stops being emitted in epic 5; deleting the schema waits until Candystore readers stop querying it.

## Open Questions

1. ~~Sidecar captures would land in the anonymous-GET `projects` bucket.~~ **Resolved in review:** a private host (`audience: private`, `minio-private`, AD-4) ships first as story 5.1; the sidecar never sends a capture to a public host. Open sub-question for 5.1: does any Candystore or projector reader hard-code the `host` enum.
2. The `delo` alias is the MinIO root credential (AD-18), so the lock is a scoped credential plus removing root from agent machines, never a bucket policy alone; story 5.4 proves it with a refused `mc cp`.
3. ~~`video --new`, and a concurrent first publish of one name from two machines, can create two tokens for one name.~~ **Resolved in 3.3 and the epic 3 gate:** one name, one URL. The service decides the token (the ledger binding when its prefix still holds the name, else the sink's newest page for the name, else the token sent) and the reply says `url_changed` when it kept another; `--new` through the service keeps a live name's URL (delete it first to get a new one); a binding whose prefix holds nothing is released, so a name deleted outside the service is rebuilt under the token sent; the duplicate check keys on the wire key minus `video.token`, so a rerun with a freshly minted token answers `duplicate`. The two-machines race binds one token (the loser answers `duplicate`).
4. Raising `BLOODBANK_COMMANDS.max_age` lets the 10 existing durables act on commands up to 7 days old after an outage. Story 1.3 audits them, and the raise landed 2026-12-06 once each was stale-safe or guarded (AD-9, DW-57).
