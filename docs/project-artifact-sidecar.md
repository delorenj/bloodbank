# Project Artifact Sidecar — Design

**Status:** live (deployed 2026-10-17). Two `systemd --user` units run from
the canonical checkout: `bloodbank-artifact-vault-projector.service`
(enabled first) and `bloodbank-artifact-sidecar.service`, rendered by
`ops/systemd/render-install.py --install`. The sidecar unit has a drop-in
(`~/.config/systemd/user/bloodbank-artifact-sidecar.service.d/env.conf`) with
`ARTIFACT_SIDECAR_CAPTURE_ROOTS=%h/code` and
`ARTIFACT_SIDECAR_BACKFILL_SINCE=2026-10-16T18:17:21Z` (the moment the
sidecar was requested; applied once, when the durable was created). The
vault mapping lives in `~/.config/bloodbank/artifact-vault-mapping.json`
(`bb`->Projects/Bloodbank, `33god`->Projects/33GOD,
`greeninbetween`->Projects/green-in-between, `holocene`->Projects/Holocene,
`flume`->Projects/Flume, `james-brennan`->Projects/james-brennan; add a row per
approved project). First backfill:
8 `bloodbank.project.artifact.created` events (6 greeninbetween, 2
holocene), all projected to `Projects/<dir>/2026-10-16/`; Candystore
ingests them (`bloodbank.evt.>`). Capture gaps still open: Hermes cwd was not the project until the
hermes-agent session-cwd fix is running (events from before it hold),
`reply_text` is never present on real turn events, Bash/heredoc and Edit
writes, attribution by file rather than cwd. Closed since: `project.activity.recorded`
reports (second durable, see Discovery) and Hermes `write_file` inputs at
`data.payload.tool_input` (fallback in `discovery.tool_arguments`). Until the
other gaps close, the writes seen are Claude/opencode/Hermes full-file
writes inside a `_bmad-output/` tree (or carrying a delivery marker), plus
activity reports.
Two live-only bugs found at deploy (no-candidate events were nak'd and
starved the consumer; a subdirectory cwd was held because git's relative
common-dir was resolved against the toplevel) are fixed and tested. The
`ops/live/artifact-live-probe.py` script was a **synthetic** integration
check; story 5.2 retired it (it waits for a `created` event the sidecar no
longer emits). The live check is now `ops/live/artifact-sidecar-command-proof.py`.

## Story 5.2: the sidecar sends commands

The sidecar no longer emits `bloodbank.project.artifact.created`. Every attributed capture is
a durable outbox row holding a validated `bloodbank.project.artifact.create` COMMAND
(`bloodbank.cmd.project.artifact.create`, stream BLOODBANK_COMMANDS):

- `data.artifact.audience` is `private` (host `minio-private`, never the anonymous-GET `projects`
  bucket), `data.origin.tool` is `artifact-sidecar`, envelope `causationid` is the source agent event
  id, `correlationid` the source's when it is a uuid. Files travel inline (`utf8`, or `base64`
  for non-UTF-8 bytes); a capture that does not fit one command (`PROJECT_ARTIFACT_CREATE_MAX_BYTES`,
  512 KiB serialized) is a durable hold, because the sidecar does not stage. No absolute path is in the data.
- `command_id` = envelope `id` = `Nats-Msg-Id`, minted once; `idempotency_key` from the validator's helper;
  `ordering_key` `project:<slug>`; `delivery single_consumer`. The name is the sanitised project-relative
  logical path plus `-<artifact_id[:8]>` so a revision supersedes the same location.
- The terminal reply is awaited on a core NATS subscription to `bloodbank.rpy.project.artifact.create`
  (`published|duplicate|superseded|rejected` close the row; `accepted` is ignored; `failed` keeps it
  awaiting). A resend is the status query. 20 bounded attempts, then `--status` exits nonzero until
  `--retry-outbox`.
- Dedupe against the agent's own `publish.py` run: first sends wait `ARTIFACT_SIDECAR_PUBLISH_DEDUPE_S`
  (300 s); if the capture's primary file sha was seen in another client's command (core subscription to
  `bloodbank.cmd.project.artifact.create`) or in a `project.artifact.published` fact (third durable
  `<durable>-published`, DeliverPolicy.NEW) the row becomes `deduped` and nothing is sent.
- No durable is declared on BLOODBANK_COMMANDS; replies and the command feed are core subscriptions.
- The vault copy now arrives through the `published` fact the service emits. The projector keeps its
  `created` input (history), and `ops/live/artifact-parity.py` `sidecar` leg compares captures to
  commands and to the service ledger.
- Rollback: `git revert` the sidecar commits. Outbox rows from before the migration are marked `legacy`
  once and never published. The reverted drain sends every row with an empty `published_at`, which
  includes `deduped` rows; to keep them suppressed, first run
  `UPDATE outbox SET published_at = replied_at WHERE reply_state = 'deduped'` on the sidecar db.

The sections below that describe `artifact.created` are the pre-5.2 contract, kept for the projector's
surviving input and for history.

## Contract (legacy `created`, no longer emitted)

`bloodbank.project.artifact.created` /
`bloodbank.evt.project.artifact.created` — schema-first:
`schemas/bloodbank/project/artifact.created.json`, entity `artifact`
registered in the validator allowlist, invariants in
`assert_project_invariants` (docs/event-naming.md §11.4 artifact block).

Payload carries **references, not bytes, not paths**:

- `project`: `{slug, name}` copied from the canonical pjangler registry.
- `artifact`: stable `artifact_id` (uuid5 of slug + logical path),
  monotonically increasing `revision`, `title`, `media_type`, `sha256`,
  `bytes`, `content: {storage: content-addressed, ref: sha256:<hex>}`, and
  optional `render` twin (different digest; same logical artifact).
- `origin`: `detected_by`, `basis` (`agent_tool_write` |
  `conversation_reply_mermaid` | `conversation_reply_delivered` |
  `project_activity_report` | `operator_resolution`), `qualification_reason`, `source_event
  {type,id,time}` — envelope `causationid == source_event.id` enforced —
  `session {producer,cli,thread_id,invocation_id}`, and `created_at` (the
  SOURCE event's time; the projector dates by this so backfill lands on the
  true day).

Invariants (stdlib, fail-loud): content.ref == `sha256:`+sibling sha; render
digest differs; causation binding; basis allowlist; RFC3339 created_at;
no-absolute-path hygiene across all of `data`.

## Sibling contract: `bloodbank.project.artifact.published`

The sidecar only sees what an agent wrote or said. Pages published on
purpose with the `artifacts` skill (`publish.py` to MinIO
`s3.delo.sh/projects/<project>/<date>/<name>/` or the share bucket,
`video.py` to R2 behind `v.delo.sh`) never pass through it, so
`artifact.created` never described them: 387 dated MinIO artifacts in 30 days
left no event. `bloodbank.project.artifact.published` /
`bloodbank.evt.project.artifact.published` is that missing fact, emitted by
the publisher itself (`producer` `artifacts-skill`, `service` `artifacts`).

Why a separate event rather than another `basis` on `created`: `created`
carries a content-addressed `content.ref`, a revision and a causation edge to
the agent event whose bytes were captured, none of which a publish has; a
publish has an `entry_url` and a file manifest, which `created` has no field
for. Keeping them apart keeps both payloads closed (`additionalProperties:
false`) and lets a consumer ask "what was published" without inventing
capture provenance. The sidecar stays untouched.

Payload: `project {slug,name}`, `artifact {artifact_id, name, title?, kind
(page|file|folder|video|gallery), host (minio-projects|minio-share|r2-video),
url_date?, entry_url?, share_token_sha256?, files[], file_count, bytes_total,
manifest_sha256}`, `origin {basis (skill_publish|skill_backfill), tool,
machine, agent?, published_at}`. A share link is a bearer secret, so a
`minio-share` publish carries `share_token_sha256` and never a URL. Identity
is uuid5 over the published location (and, for the event id, the manifest
digest), so an identical republish is the same event and dedupes at both
JetStream and Candystore. Full invariants: docs/event-naming.md §11.4. Schema:
`schemas/bloodbank/project/artifact.published.json`; tests:
`services/agent-hooks/tests/test_project_artifact_published.py`.

## Durability and delivery contracts (the parts reviews care about)

- **Atomic state:** artifact head + processed-source ledger + outbox row
  commit in ONE sqlite transaction. A crash can never strand an artifact row
  whose event was never enqueued (the old two-step commit could).
- **Never "done" until the service says so:** the pipeline reports
  `enqueued`; a command row is sent through the awaited JetStream publish and
  stays awaiting until the artifact-service's terminal reply. Startup catch-up
  drains through the REAL transport. `Nats-Msg-Id` = `command_id`, so
  server-side dedupe collapses outbox replays.
- **Retries:** outbox retries on the idle timer (not only on incoming
  events), exponential backoff (2s base, 1h cap), bounded at 20 attempts;
  exhausted rows keep `--status` exit nonzero until the operator runs
  `--retry-outbox`.
- **Replay safety:** a replayed OLD source event after a newer revision is a
  no-op via the processed-source ledger (never a reverted revision); same
  bytes at head is a duplicate; new bytes revision+1.
- **Delivery policy:** NEW durables are created with `DeliverPolicy.NEW`
  (no seven-day vault dump). Backfill over retained history is the explicit
  `ARTIFACT_SIDECAR_BACKFILL=1` / `ARTIFACT_VAULT_BACKFILL=1` operator
  choice at first start. `ARTIFACT_SIDECAR_BACKFILL_SINCE=<RFC3339 with
  zone>` is the bounded form (`DeliverPolicy.BY_START_TIME`; wins over
  `BACKFILL=1`). Like every delivery policy it applies ONLY when the durable
  is first created and is ignored (logged as `bound`) once it exists.
- **Two durables, one process:** tool/turn events stay on
  `bloodbank-artifact-sidecar` (filter subjects untouched). Activity reports
  ride a SECOND durable, `bloodbank-artifact-sidecar-activity`
  (`ARTIFACT_SIDECAR_ACTIVITY_DURABLE`, `""` disables), filtered to
  `bloodbank.evt.project.activity.recorded`, with its own first-creation
  delivery policy (`ARTIFACT_SIDECAR_ACTIVITY_BACKFILL[_SINCE]`, each falling
  back to the primary setting, so the drop-in's `BACKFILL_SINCE` covers it).
  Chosen over editing the live durable's filter subjects because a changed
  filter does not backfill the new subject (the cursor is already past it)
  and it puts the proven consumer at risk. Both consumers share one state db,
  one registry and one outbox; outbox drains are serialized in-process.
- **Enablement order matters:** with NEW delivery, enable the PROJECTOR's
  durable before artifact events start flowing (or accept skipping them);
  sidecar-first then projector requires the projector backfill opt-in.

## Attribution

- Registry containment (deepest repo_path wins) **then git-identity
  disambiguation**: a linked worktree (e.g. `…/33GOD/bloodbank-artifact-sidecar`)
  attributes to the repo its git common-dir belongs to (bloodbank), never the
  33god umbrella it physically sits inside; a directory whose repository
  belongs to no enrolled project is held, never guessed.
- Holds are durable rows keyed by `hold_id` = sha256(source_event_id,
  logical_path, sha256) — provenance is kept (same bytes from two sources
  are two holds). Resolve with `--hold-resolve <hold_id> <slug>`, publish
  with `--hold-publish <hold_id>`.

## Discovery (narrow, structural — no ambient scraping)

- `agent_tool_write`: tool.completed with path + FULL inline content AND an
  EXPLICIT user-facing signal — a producer delivery marker
  (`data.delivered` / `data.user_facing` truthy, or non-empty
  `data.deliverables` / `data.attachments`) or a path inside a
  project-configured producer output tree. Defaults cover both BMAD
  spellings in this fleet (`_bmad_output/` — what Bloodbank actually uses —
  and `_bmad-output/`), user-facing media extensions only;
  `evidence/`, `logs/`, `scratch/`, `tmp/` components are excluded under
  those trees even if an operator widens the globs (process exhaust, not
  deliverables). Generic README/config/docs writes with no signal do NOT
  qualify — they are process. Binary extensions (png/jpeg/gif/webp/pdf)
  NEVER qualify from inline string content; genuine binaries arrive only
  through delivered-file capture (below). Denied content locations (.env,
  config/, secrets/, scratch/, .git/, …) are refused before persistence,
  inline or not, judged on the project-relative path.
- `conversation_reply_mermaid`: the fenced mermaid blocks of a reply,
  identity scoped thread+turn-wise and named by block digest — two turns in
  one thread discussing the same diagram chain revisions on one artifact;
  different threads are different artifacts.
- `conversation_reply_delivered`: reply text AND explicitly delivered local
  files, ONLY when the producer marked the turn user-facing (same marker
  set). Delivered local files arrive as `MEDIA:<absolute path>` tokens in
  reply_text or `path`/`file` entries in `deliverables`/`attachments`, and
  are read through the strict capture policy (artifact_lib.read_file_bounded):
  denylist fragments first, then containment under OPERATOR-ALLOWLISTED
  output roots (`ARTIFACT_SIDECAR_CAPTURE_ROOTS`, empty by default — opt-in
  only), lexical symlink refusal on every component, O_NOFOLLOW open,
  regular-file check, size bound, digest from the actual read bytes. This
  is the ONLY path to genuine binary artifacts (PNG/PDF): real bytes from
  disk, never an inline string. No remote fetch of any kind; `.hermes` is
  denylisted even when rooted (the agent cache is not a delivery source).
  Text deliverables (SVG/mermaid/markdown) delivered by path work the same
  way. The Hermes adapter (`services/agent-hooks/clients/hermes.py`)
  promotes `delivered`/`user_facing`/`deliverables`/`attachments` from the
  native payload when present. Policy 2026-12-04 (replaces the 2026-10-17
  blanket `delivered: true` on every completed Hermes reply, which made ~87%
  of all artifacts chat replies and parked ~1,400 as unattributable holds):
  Hermes reply TEXT is conversation, never an artifact on its own. What a
  completed, non-subagent Hermes turn does deliver is files: its
  `MEDIA:<absolute path>` tokens become `data.deliverables`, and those files
  are captured from disk under the capture roots. Reply text is captured only
  on an explicit native `delivered`/`user_facing` marker (`deliverables`
  alone names files, not the text). Holds left by the old policy are closed
  with `main.py --hold-dismiss-replies --apply` (records kept, never published).
- `project_activity_report`: a `bloodbank.project.activity.recorded` event
  (the activity-report skill; `data.report.{title,raw,markdown,html}`). The
  report names its own project, so there is NO cwd attribution: the slug in
  `data.project.slug` is looked up in the pjangler registry (not enrolled =>
  observable `skipped`, nothing persisted, no hold — a hold would also lose
  the html twin). The report **markdown is the canonical artifact** and the
  report's self-contained **html is the `artifact.render` twin** (projected as
  `activity-<audience>-<window.end YYYYMMDDTHHMMZ>.md` and
  `….render.html`); a report lacking markdown falls back to html, then to raw
  text. **Identity** is project + audience + `window.start`
  (`inline/activity/<audience>/<start>`): re-emitting the same window with
  different bytes is revision+1 on one artifact id, a different window or
  audience is a different artifact (a `cap_24h` window slides with the run
  clock, so a re-run later is a different window; `previous_report` windows
  start at the previous end and re-render onto the same id). Duplicate
  detection compares the canonical markdown digest only: a re-render that
  changes only the html is not a new revision. `generator.dry_run=true`
  (nothing pushed to the portal — every report today) is recorded in the
  qualification reason but does not disqualify. Consumed on its own
  durable, see below.
- `operator_resolution`: an operator mapped a held capture to a project.
- Hermes write shape: `agent_tool_write` reads the tool inputs from
  `data.arguments` and, when that is absent or empty, from
  `data.payload.tool_input` (real Hermes `write_file` events before the
  adapter promoted them carried only the latter). The delivery gate,
  attribution and denylist apply unchanged.
- There is no ambient repo-wide markdown/config sweep under any basis; a
  prompt merely mentioning a diagram never authorizes reading files — the
  output reference is a positive signal only together with the delivery
  marker.

## Vault projection safety

- Projector validates the FULL canonical schema + invariants BEFORE any
  store read or write; malformed envelopes are durable dead-letter holds
  (never acked-and-lost, never retried forever). Unmapped slugs are durable
  holds with `--holds` / `--hold-resolve-map` CLIs — never a RAM set, never
  a guessed shadow directory.
- A mapped project dir must already exist: the projector creates only
  `<date>/` folders and files beneath it. A missing (or symlinked) project
  dir is a durable `missing-target` hold, logged as a WARNING at startup and
  per event, and `--status` exits nonzero listing `missing_targets`. Restore
  the dir or remap the slug, then `--hold-retry` (or `--hold-resolve-map`).
  Why: on 2026-11-14 the vault's `Projects/` was moved to `Ideas/Projects/`
  and the old mkdir-everything walk regrew a shadow `Projects/` at the vault
  root for four days (516 files) before anyone noticed.
- Held slugs resolve themselves (`services/artifact-vault-projector/resolver.py`).
  The first `unmapped` or `missing-target` hold of a slug, and the startup
  sweep over every slug already waiting (parents before children), asks the
  resolver where the slug belongs. Evidence is deterministic: registry name
  and repo, `renamed_from` both ways, parent/child repos, folders other slugs
  map to, acronyms (`tolt` == `TowerOfLostThings`), notes titled like the
  project, the git history of registered repos naming an unregistered slug
  (the rename trail the registry missed: `tower-of-dumb-things`), and a moved
  folder for a missing target. Jev (`typesafe/jev`, key via `jev-secrets`)
  then picks a scored folder, `create:` a new leaf (registered projects only,
  never beside a candidate scoring >= 0.6, so `infra` never gets
  `Projects/Infra` next to `Projects/Infrastructure`), or `hold`. Jev alone must reach
  0.65; Jev agreeing with the top evidence 0.4; without Jev only an
  unambiguous match (>= 0.9, runner-up < 0.6) is taken. Applying writes the
  mapping file atomically (validated, `$` keys kept) and re-projects the held
  envelopes. Every decision is a row in `resolutions` (`--resolutions`). A
  held decision is not re-asked until its evidence changes (fingerprint) and
  not re-examined within `ARTIFACT_VAULT_RESOLVE_COOLDOWN_S` (900). Dry run:
  `main.py --resolve [SLUG..]` (each slug against the current vault);
  `--apply [--force]` applies. `ARTIFACT_VAULT_RESOLVE=auto|advise|off`
  (default `auto`). Several slugs may share one folder.
- Reorganizing the vault: `main.py --move-folder SRC DST` (vault-relative)
  merges SRC into DST (creating the DST leaf if needed). Identical files are
  dropped, different ones get `-<sha8>`, nothing is overwritten. Every slug
  mapped to SRC is remapped to DST (recorded in `resolutions` as
  `decider=operator`), projection rows follow their files, and markdown
  links / path wikilinks into the moved files are rewritten vault-wide
  (`--no-relink` to skip; links to targets that do not exist are never
  touched). `--hold-resolve-map` also records an operator row. The running
  projector reloads the mapping file when it changes (an invalid file is
  logged and the last good mapping stays live), so neither needs a restart.
  First use, 2026-11-18: `DeloDocs`->`ObsOps`, `DeLoNET Company` +
  `delo.sh`->`DeLoNET`, `HeyMa Satellite` + `TalkyTonny`->`tonnybox`.
- VaultWriter walks project/date components via directory fds with
  O_NOFOLLOW (planted symlinks refused, not followed); files land via
  O_EXCL tmp + fsync + atomic no-clobber hard link; directories fsynced. A
  competing human writer can never be overwritten at any race: conflicts
  get a deterministic `-<sha8>` suffix, and the ACTUAL chosen path is
  recorded in the projection state.
- Source AND render digests + declared lengths are verified pre-write; a
  missing render blob is a retryable error (never half-projected); the
  render file extension comes from its own media type (mermaid source
  `.mmd`, svg render `.render.svg`).
- Crash between file and DB record replays to the identical deterministic
  path — no duplicate.
- Timezone America/New_York via `ARTIFACT_VAULT_TZ`; mapping `bb` →
  `Projects/Bloodbank` is explicit operator config (ops/systemd/
  artifact-vault-projector/vault-mapping.json); no other mapping is guessed.

## Content store

Refs are strict lowercase-hex sha256 (traversal/uppercase/non-hex refused
before any filesystem op); fd-based walks with O_NOFOLLOW; bounded reads;
preexisting blobs digest-verified (corrupt bytes refused, never trusted);
no-clobber link writes with dir fsync; store dirs 0700, blobs 0600; state
dbs chmod 0600.

## What this implementation does NOT do (concrete limits + gaps)

- **Binary capture is delivered-file only**: genuine PNG/PDF bytes are read
  exclusively from explicitly delivered local paths under operator
  roots (`ARTIFACT_SIDECAR_CAPTURE_ROOTS`, opt-in). There is still NO
  blob-reference producer adapter (tool.completed carrying a
  content-addressed ref with no local read) — the delivered-file adapter
  reads local disk; a remote/blob path does not exist.
- **Delivered-file capture is off until the operator roots it**: with no
  `ARTIFACT_SIDECAR_CAPTURE_ROOTS`, MEDIA: tokens and deliverable paths are
  refused (observable skipped dispositions), never silently dropped.
- **No mermaid RENDERING**: a render twin travels only when a real producer
  supplies one.
- The vault projector consumes two inputs, `bloodbank.evt.project.artifact.created`
  and `bloodbank.evt.project.artifact.published`. The sidecar consumes tool/turn
  events, plus non-sidecar `artifact.create` commands and `published` facts for
  dedupe only (its own `origin.tool` is ignored); no loop.
- Registry refresh is bounded-periodic in the sidecar runtime
  (`ARTIFACT_SIDECAR_REGISTRY_REFRESH_S`, default 300s, last-good kept on
  failure). Registry payloads are validated (slugs, repo_paths) at load.
- **Production hook path not verified by any test here**: the synthetic
  probe covers the bus contract; the real
  agent-hooks → bus → sidecar chain needs the parent's live check. (The
  canonical Hermes adapter → publisher → sidecar → projector chain IS
  covered offline by EndToEndHermesTests against the exact native
  shell_hooks payload shape.)

## Files

```
schemas/bloodbank/project/artifact.created.json     schema
services/agent-hooks/core/validate.py               artifact entity + invariants
services/agent-hooks/clients/hermes.py              native payload promotion (tool_input/result, markers)
services/artifact-sidecar/testdata/                 REAL Candystore events (hermes write_file without
                                                    arguments; james-brennan activity report)
docs/event-naming.md                                §7 entity row, §11.1 bucket, §11.4 block
docs/project-artifact-sidecar.md                    this document
services/artifact-sidecar/artifact_lib.py           store, path safety, registry, git identity,
                                                    bounded delivered-file reads
services/artifact-sidecar/discovery.py              adapters (structural, deterministic; explicit
                                                    delivery gate; delivered-file capture)
services/artifact-sidecar/sidecar.py                state, pipeline, atomic outbox, holds
services/artifact-sidecar/main.py                   runtime + CLI (status/hold-*/retry-outbox)
services/artifact-sidecar/test_sidecar.py           adversarial + contract + e2e tests (offline)
services/artifact-sidecar/test_broker.py            isolated-broker runtime tests (docker nats)
services/artifact-vault-projector/main.py           projector runtime (explicit mapping, holds, resolver runtime)
services/artifact-vault-projector/resolver.py       held-slug resolver (evidence + Jev policy)
services/artifact-vault-projector/vault_moves.py    --move-folder: merge folders, rewrite links
ops/smoketest/smoketest-project-artifact-contracts.py  mise task (chained)
ops/fixtures/project-contracts.v1.json              artifact fixture
ops/systemd/artifact-sidecar/*.service              template (not installed)
ops/systemd/artifact-vault-projector/*.service + vault-mapping.json
ops/systemd/render-install.py                       renderer/installer (--dry-run default, no
                                                    install without --install; verifies the
                                                    interpreter imports nats+jsonschema and
                                                    rewrites repo/python paths)
ops/live/artifact-live-probe.py                     RETIRED by story 5.2 (waits for `created`)
ops/live/artifact-sidecar-command-proof.py          live proof: capture -> command -> reply -> fact -> vault
```

## Test commands

```
python3 services/artifact-sidecar/test_sidecar.py    # offline
python3 services/artifact-vault-projector/test_resolver.py  # 24 resolver tests, offline
python3 services/artifact-sidecar/test_broker.py    # isolated docker nats
mise run smoketest:project-artifact-contracts       # same suite as mise task
python3 ops/systemd/render-install.py --dry-run     # render + verify units, print only
```
