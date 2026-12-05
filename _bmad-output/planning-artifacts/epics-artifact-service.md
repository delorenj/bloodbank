---
stepsCompleted: ['validate-prerequisites', 'design-epics', 'create-stories', 'final-validation']
inputDocuments:
  - _bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md
  - 33GOD/_bmad-output/planning-artifacts/initiatives.md (I-16)
project: Bloodbank
initiative: I-16
---

# Bloodbank - Epic Breakdown: artifact-service (I-16)

## Overview

I-16 makes the command the only way an artifact comes to exist: producers send
`bloodbank.cmd.project.artifact.create`, one service (`services/artifact-service`) is the only
writer of artifact storage, and destinations consume the `project.artifact.published` fact. This
breakdown has one epic per I-16 phase. The design is fixed in
`architecture-artifact-service/ARCHITECTURE-SPINE.md` (AD-1..AD-21); stories cite its decision ids.

**Belsky level.** The asker's level is "my publish.py run". The level above is every artifact
producer and every artifact destination. A story is only done when it leaves the producer or
destination side working for the whole level, not for one caller.

**Working rules for every story (bmad-loop applies these):**

- **Load the `artifact-service` skill first** (`~/code/skillex/all-skills/artifact-service/SKILL.md`): the one-door rule, hard invariants and the live construction status. It exists already; story 1.1 verifies and extends it rather than creating it.
- Service tests run as `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider`, with no nats-py or boto3 installed. Runtime imports live only in `artifact_service/adapters/`. Client tests (`~/code/skillex/all-skills/artifacts/scripts`, `python3 -m pytest`) are a `[verify]` command in `.bmad-loop/policy.toml` too, so a client story is gated like a service story.
- Contract changes pass `mise run smoketest:schemas`.
- Never write a credential into a file; use `op://DeLoSecrets/...` refs. Never call `/usr/bin/op`.
- Commit only the story's own paths (`git commit -- <paths>`), then `git pull --rebase --autostash && git push` to main. End the message with `Co-Authored-By: Claude Code <noreply@anthropic.com>`. `bmad-loop` commits only the bloodbank repo and runs in the loop clone (`~/code/bloodbank-loop`, `docs/bmad-loop.md`); a story that changes another repo (skillex, 33god-platform, holocene, tolt, waybill) commits and pushes that repo itself with `git -C <repo> commit -- <paths>`, and `git unpushed` must be clean before the story is done.
- **Live proofs run from the shared checkout.** The systemd units run from `~/code/33GOD/bloodbank`. A story's live proof happens after its code is pushed and the shared checkout is updated with `git pull --rebase --autostash`; the transcript is pasted in the story file. A story that mutates shared infrastructure (stream retention, MinIO users or policies, R2 tokens) first saves the "before" state (policy JSON, `/jsz` stream config) next to the story file, so rollback is a copy, not a memory.
- **Soak gates are not stories.** A criterion that needs elapsed time (24 hours, 7 days) cannot finish inside a loop session. Each is listed under "Soak gates" at the end of this file and is checked by the owner (or a Candybar check) before the next epic starts; the story that builds the mechanism is done when the mechanism is tested and live.
- The Definition of Done of every story includes: committed and pushed to main; live proof (stated per story) captured as command output in the story file; the `artifact-service` skill (`~/code/skillex/all-skills/artifact-service/SKILL.md`) and the Atlas record (`33god-platform/components/artifact-service.yaml`) updated when behavior or status changed.

## Requirements Inventory

### Functional Requirements

- FR1: One command `bloodbank.project.artifact.create` creates an artifact of kind page, file, folder, video or gallery (AD-1, AD-4).
- FR2: The service is the only writer of MinIO `projects`/`share` and R2 `video`, and the only emitter of `project.artifact.published` with basis `artifact_service` (AD-2).
- FR3: Every command is answered on `bloodbank.rpy.project.artifact.create` with a terminal state published, duplicate, superseded, rejected or failed (AD-7).
- FR4: Idempotency: the same command or the same content never creates a second artifact; the key is the published-id formula (AD-5).
- FR5: Large bytes travel by content-addressed staging refs and are re-hashed by the service (AD-8).
- FR6: `publish.py` and `video.py` keep their CLIs and receipts, return the deterministic URL immediately, spool before the network and report `pending` on timeout (AD-13).
- FR7: Content policy (credential names, key material, share link lint) is enforced only in the service (AD-14).
- FR8: Destinations consume the fact; the vault sink writes `Projects/<Name>/<YYYY-MM-DD>/<name>` (AD-16).
- FR9: Deletion is a command and a fact (AD-17).
- FR10: Storage writes are locked to the service credential; the sidecar and every script publisher go through the command (AD-18).
- FR11: Parity legs and metrics show command, storage, fact and sink agreeing (AD-20).
- FR12: A skill (`artifact-service`) defines how the system works from the first epic on; the Atlas component record tracks its status.

### NonFunctional Requirements

- NFR1: A crash at any step never produces a duplicate artifact or a lost fact (AD-11).
- NFR2: A 7-day service outage loses no command (AD-9).
- NFR3: No secrets, absolute paths or share URLs in any envelope (AD-19).
- NFR4: Clients stay stdlib-only python and run on macOS system python (AD-13).
- NFR5: Rollback per phase is a flag or a revert, documented in the spine.

### Additional Requirements

- Metrics labels never carry ids (AD-20).
- Retention ladder: spool > staging 10d > stream 7d (AD-9).
- Repo law: services talk only over the bus (AD-21).

### FR Coverage Map

| FR | Epic |
| --- | --- |
| FR1, FR3, FR4, FR12 (skill stub in 1.1, finalized in 1.7; atlas in 1.7) | Epic 1 |
| FR2 (minio-projects), FR6 (inline) | Epic 1 |
| FR5, FR7, FR6 (full), share | Epic 2 |
| FR1 (video, gallery), FR2 (r2-video) | Epic 3 |
| FR8 | Epic 4 |
| FR9, FR10, FR11, FR2 (everyone), private host | Epic 5 |

## Epic List

1. Epic 1: Command contract and service skeleton (phase 1)
2. Epic 2: Claim check and default-on publish.py (phase 2)
3. Epic 3: Video and galleries through the service (phase 3)
4. Epic 4: Vault sink from the published fact (phase 4)
5. Epic 5: Every producer on the command, storage locked (phase 5)


## Epic 1: Command contract and service skeleton

Goal: the contract exists and is enforced, the service stores inline page/file/folder artifacts
to MinIO `projects`, and a real `publish.py` run behind `ARTIFACTS_VIA_SERVICE=1` goes through it
end to end. Rollback: unset the flag, stop the unit, set `max_age` back to 1d (if it was raised).
The `artifact-service` skill exists from story 1.1, so every later session in this epic reads the
rules first.

### Story 1.1: Contract

As a producer author, I want one validated command, reply and fact shape, so that every producer
and the service agree on bytes, location and ids before any code moves.

**Acceptance Criteria:**

1. **Given** `schemas/bloodbank/project/artifact.create.json`, **When** a command or reply envelope is validated, **Then** `kind: command` uses `$defs.command_data` and `kind: reply` uses `$defs.reply_data` (AD-3), both `additionalProperties: false`, with inline-xor-ref files, the 512 KiB serialized limit, and file paths with no control characters, no newline and at most 512 chars enforced. `audience: private` and the video/gallery fields are refused until their stories ship.
2. **Given** `artifact.published.json`, **When** `producer`/`service` are `artifact-service` and `origin.basis` is `artifact_service`, **Then** it validates; **And** basis `artifact_service` with a different producer, or without a uuid `causationid`, fails (AD-6). `origin.tool` accepts `artifact-sidecar`; existing fixtures still pass unchanged.
3. **Given** `validate.py`, **When** `project.artifact.create` is checked, **Then** `artifact` is an allowed entity and `create` a command action; `assert_project_invariants` applies (`ordering_key project:<slug>`, `schema_version` 1); the validator recomputes `idempotency_key` per AD-5 including the share-token refinement and rejects a mismatch; `project_artifact_published_ids` gains the share-token term and the legacy (non-share) ids it returns are unchanged for every existing fixture.
4. **Given** `bin/bb-emit`, **When** `--kind command --type bloodbank.project.artifact.create` runs, **Then** it derives `idempotency_key` with the AD-5 formula (special case like `system.multiplexer.resume`), and `bb emit --check` prints the right type, subject, schemaref and dataschema.
5. **Given** fixtures for a command (inline, ref, share), every reply state and the new fact, **When** `mise run smoketest:schemas` and `smoketest:project-artifact-contracts` run, **Then** positive and negative probes (absolute path, `..`, newline in a path, both inline and ref, oversize, host mismatch, share URL or token in a reply or fact, `audience private` before 5.1) pass.
6. **Given** `docs/event-naming.md`, **Then** it documents the command, reply, state machine, the AD-5 key and head rule, and the `Bb-Resend` header (AD-12).
7. **Given** `~/code/skillex/all-skills/artifact-service/SKILL.md` (created here from the spine, marked "under construction"), **Then** it states the one door, the one writer, the flag, the hard rules (no direct storage writes, no secrets, command shape), points at the spine and epics, and is Skillex-registered; and I-16 in `33GOD/_bmad-output/planning-artifacts/initiatives.md` links the spine and epics.

**Technical notes:** `schemas/bloodbank/project/artifact.create.json`, `schemas/bloodbank/project/artifact.published.json`, `services/agent-hooks/core/validate.py` (allowlists ~146-190, `project_artifact_published_ids` ~516, `assert_project_invariants` ~875), `bin/bb-emit`, `ops/smoketest/smoketest-project-artifact-contracts.py`, `services/agent-hooks/tests/fixtures/`, `docs/event-naming.md`, the skill and initiatives files.

**Tests:** fixture-driven positive and negative cases in `services/agent-hooks/tests`; the two smoketests.

**Definition of Done:** the tests above green; `bb emit --check` output pasted in the story; committed and pushed to main (bloodbank, skillex, 33GOD); live proof: `bb emit --check --type bloodbank.project.artifact.create` succeeds on the live checkout.

### Story 1.2: Ledger, outbox and pipeline

As the platform, I want the processing pipeline with its ledger and outbox proven against fake
ports, so that crash and replay behavior is correct before any real byte or bus is involved.

**Acceptance Criteria:**

1. **Given** a valid command and fake ports, **When** the pipeline runs, **Then** it follows AD-10: validate, ledger, location head, materialize, policy, write, verify, prune, one sqlite transaction (ledger plus outbox), reply, ack, then the outbox fact.
2. **Given** a redelivered command with a final ledger row, **Then** the stored reply is resent (same `command_id`); **Given** the same key as the location head and the same meta digest, **Then** `duplicate`; **Given** the same key as an older head (A, B, A) or after a delete tombstone, **Then** it is applied and answered `published`, never `duplicate` (AD-5).
3. **Given** a first-attempt command, **Then** it is never `superseded` whatever its `requested_at`; **Given** a `Bb-Resend` command older than the location watermark and not in the ledger, **Then** `superseded` (AD-12).
4. **Given** injected crashes between each step (before commit, after commit before reply, after reply before ack, after outbox write before fact), **Then** no duplicate objects and exactly one fact result.
5. **Given** a transient error, **Then** the command naks with backoff; at `max_deliver` 20 the service replies `failed` and writes a dead-letter row with ids and error only (no inline bytes, no share token) (AD-10).
6. **Given** a `failed` row, **When** the same `command_id` is delivered again, **Then** the pipeline re-runs; a `rejected` reply is ledgered when `command_id` parses (AD-7).
7. **Given** a redelivery of a `command_id` that is in flight in this process, **Then** no second run starts; location processing is serial and a second location proceeds in parallel (AD-12).
8. **Given** the sqlite file, **Then** it lives at `~/.local/state/artifact-service/state.sqlite3` (0600, WAL) with `ledger`, `location` (head key, head meta digest, watermark, tombstone, share token hash only), `outbox`, `dead_letter`.

**Technical notes:** `services/artifact-service/{pyproject.toml,artifact_service/{contract,ledger,pipeline}.py,tests/}`; no nats-py or boto3 import anywhere under `tests/`.

**Tests:** pipeline tests with in-memory fakes for each crash point, ordering, head/tombstone cases, supersede, failed-not-sticky, in-flight, dead letter.

**Definition of Done:** tests green under plain `python3`; committed and pushed to main; no live proof for this story (it is pure logic); the audit of crash points is pasted as a table in the story.

### Story 1.3: Bus runtime and retention

As the platform, I want the service consuming commands from the live bus with a unit and a status
CLI (fake storage), so that the door is proven before real storage moves.

**Acceptance Criteria:**

1. **Given** the live stream, **Then** the durable `bloodbank-artifact-service` filters `bloodbank.cmd.project.artifact.create` only (JetStream workqueue streams reject overlapping consumer filters; verified against `/jsz` before creation), pull, explicit ack, `ack_wait` 120s, `max_deliver` 20 with backoff, and both lanes send `+WPI` progress (AD-12).
2. **Given** the 10 existing durables on `BLOODBANK_COMMANDS` (hermes-gateway x4, candybar-executor-invoke, candybar-steward, milkshake-farm-invoice, milkshake-mercury-hook, pilot-harvest-worker, zellij-sentinel), **When** audited, **Then** each is listed with whether it can act on a command up to 7 days old and whether it is idempotent or has a staleness guard; **And** `max_age` is raised to 7d (file and live, verified through `/jsz`) only when every row is safe or guarded; otherwise `max_age` stays 1d and the table records why (AD-9).
3. **Given** replies on `bloodbank.rpy.>` in the same workqueue stream, **Then** the stream size and message count before and after one day of replies are recorded and `artifact_service_stream_bytes` is exported (AD-9, AD-20).
4. **Given** `ops/systemd/artifact-service/bloodbank-artifact-service.service`, **Then** it is a template (op:// refs resolved by `op run`, no plaintext) and `python3 -m artifact_service --status` and `--dead-letters` work.
5. **Given** the unit running with a fake-storage flag, **Then** one command sent with `bb emit` gets a `published` reply on `bloodbank.rpy.project.artifact.create` and an outbox fact visible in `BLOODBANK_EVENTS`.

**Technical notes:** `services/artifact-service/artifact_service/{adapters/nats_bus.py,__main__.py,metrics.py}`, `ops/systemd/artifact-service/`, `compose/nats/streams.json`, `compose/nats/README.md`.

**Tests:** adapter-free tests for consumer config construction and lane scheduling; nats-py stays in `adapters/`.

**Definition of Done:** tests green under plain `python3`; the "before" `/jsz` stream config saved; unit file committed (not yet enabled against real storage); committed and pushed to main; live proof: the fake-storage run of AC5 with the audit table and the stream measurements pasted.

### Story 1.4: Inline store to MinIO

As a producer, I want inline artifacts stored and verified by the service, so that the bytes at
the deterministic URL match what I sent.

**Acceptance Criteria:**

1. **Given** an inline page/file/folder command (`minio-projects`), **When** processed, **Then** objects land at `projects/<slug>/<url_date>/<name>/<path>` with `Content-Type` from `media_type` plus `charset=utf-8` for text types and the same `Cache-Control` value `publish.py` uses today, bytes verbatim, no BOM (AD-10, AD-15).
2. **Given** the write, **Then** every object is anonymously fetched over https and its sha256 matches before the reply; a mismatch retries then `failed`.
3. **Given** a republish with fewer files, **Then** objects at the location that are not in the new manifest are deleted only after verification.
4. **Given** the command, **Then** the fact has `producer`/`service` `artifact-service`, basis `artifact_service`, `causationid = command_id` and an id equal to `idempotency_key` for these kinds (AD-5, AD-6).
5. **Given** the service credential, **Then** a MinIO user `artifact-service` with write on `projects` only exists, its credentials supplied as `op://` refs, and it is not the `delo` alias credential.
6. **Given** a command whose `requested_at` is current and a resend of an older one for the same location, **Then** the live head wins as in 1.2 (smoke with real objects).

**Technical notes:** `artifact_service/adapters/{s3_store.py,https_verify.py}` (boto3), MinIO policy file under `~/docker/stacks/persistence/minio/policies/` (reference only; the saved "before" policy JSON is kept).

**Tests:** fake-S3 verify mismatch, prune-after-verify, header tests.

**Definition of Done:** tests green; committed and pushed to main; live proof: a real inline command stores a small page, the anonymous URL returns the same sha256, and the fact is in Candystore.

### Story 1.5: Policy, hubs and metrics

As a producer, I want the content rules and index pages to behave exactly as today, so that
moving them into the service changes nothing I can see.

**Acceptance Criteria:**

1. **Given** a credential-named file or private-key material, **Then** the reply is `rejected` with `error.code` `credential_file` or `key_material` and nothing is written (AD-14); `REFUSE_FILES` and `KEY_MATERIAL` are moved from `publish.py`, not copied (the legacy path keeps its own until phase 5).
2. **Given** `options.index` true, **Then** the day and project hub pages are rewritten (best effort, serialized per project) with output identical to today's `publish.py` for the same input (golden fixture), using the hub token credential from an `op://` ref.
3. **Given** the unit is running, **Then** the node-exporter textfile (AD-20) is written every 30 s with state/kind/host labels only.
4. **Given** the service journald output for a processed command, **Then** no share token, inline body or presigned URL appears (AD-19).

**Technical notes:** `artifact_service/{hubs.py,policy.py,metrics.py}` (moved from `~/code/skillex/all-skills/artifacts/scripts/publish.py`).

**Tests:** hub golden test, policy refusal tests, metrics file test, log-scrub test.

**Definition of Done:** tests green; committed and pushed to main; live proof: a real page is published by command, the hub lists it exactly as the legacy path renders it, and a command with a fake credential file is `rejected` with nothing written.

### Story 1.6: publish.py via service

As a person publishing an artifact, I want `publish.py` to send the command behind a flag and
keep the same receipt, so that nothing changes for me and the service starts doing the work.

**Acceptance Criteria:**

1. **Given** `ARTIFACTS_VIA_SERVICE=1` and inline-sized input, **When** `publish.py <path> --name N --project P` runs, **Then** it builds the command (AD-4, AD-5), writes the spool entry (0600) before any network call, SUBs to the reply subject, sends with `bus.py` (HPUB, `Nats-Msg-Id = command_id`) and waits up to 20 s for the reply whose `causationid` equals its `command_id` (AD-13).
2. **Given** a `published` or `duplicate` reply, **Then** the receipt has `ok:true`, `state`, `command_id`, `entry_url`, and the last stdout line is the URL; the spool entry is removed. On the service path the client emits no `project.artifact.published` and uploads nothing to `projects`.
3. **Given** no reply in time, **Then** the receipt is `state: pending`, `ok:true`, the same deterministic URL, exit 0, and the spool entry stays.
4. **Given** a `rejected` or `failed` reply, **Then** `ok:false`, exit 1, with `error`; a retryable `failed` keeps the spool entry.
5. **Given** the next run or `bus.py --replay`, **Then** spooled commands that are due (`min(10 min x 2^sends, 24 h)` since `last_sent_at`, `--replay` ignores the backoff) are resent with the `Bb-Resend` header; `bus.py --pending` lists them with URLs; a run with 50 pending commands and the service down publishes each at most once per backoff period.
6. **Given** a `.rejected/` spool entry, **Then** every later run prints one stderr line naming it and the error (AD-13).
7. **Given** input too large to inline, **Then** the tool exits with a clear message that points to the legacy path (staging arrives in epic 2); with the flag unset, behavior is byte-for-byte the legacy path; `--dry-run` sends, stages and spools nothing and prints today's plan.
8. **Given** the client, **Then** it carries no content-policy code for the service path (AD-14), is stdlib-only and imports on macOS system python.

**Technical notes:** `~/code/skillex/all-skills/artifacts/scripts/{publish.py,bus.py}`, spool at `${XDG_STATE_HOME:-~/.local/state}/artifacts/command-spool/`. Commit in the skillex repo.

**Tests:** client tests with a fake bus (published, duplicate, timeout to pending, rejected, retryable failed, resend backoff, foreign reply ignored, resend after restart); legacy-path regression test with the flag unset; included in `.bmad-loop/policy.toml` verify.

**Definition of Done:** tests green; committed and pushed (skillex repo, plus the bloodbank verify-command change) to main; live proof: `ARTIFACTS_VIA_SERVICE=1 publish.py` of a real page returns `state: published` and the URL serves the bytes.

### Story 1.7: Live proof and finalized skill

As the platform owner, I want the end-to-end run proven live and the rules updated to what was
built, so that the design stays on rails while the later epics build on it.

**Acceptance Criteria:**

1. **Given** the unit running against real MinIO and NATS, **When** `ARTIFACTS_VIA_SERVICE=1 publish.py` runs a real artifact (page and a multi-file folder), **Then** one command, one reply, one fact appear, and the replay of the same command yields `duplicate` with no second fact.
2. **Given** the service stopped, **When** `publish.py` runs, **Then** the receipt is `pending`; **When** the service starts, **Then** the command completes, the reply and fact appear and the spool resend resolves without a second artifact (crash/replay live).
3. **Given** `ops/live/artifact-parity.py`, **Then** a new `command` leg reports 0 findings: every ledger row is terminal, `published` rows have their fact in Candystore, `.rejected` and stale pending commands are counted.
4. **Given** the `artifact-service` skill, **Then** it is updated to the built behavior: how to check a command (`bb emit --check`, ledger, reply), failure modes, the resend backoff, rollback.
5. **Given** the Atlas record `33god-platform/components/artifact-service.yaml`, **Then** its status is `partial` and the factory/atlas gates pass.

**Technical notes:** `ops/live/artifact-parity.py`, `~/code/skillex/all-skills/artifact-service/SKILL.md`, `33god-platform/components/artifact-service.yaml`.

**Tests:** parity leg unit test with fixture ledger and fact lists.

**Definition of Done:** the live transcript (command id, reply, fact id, URL sha256, kill-and-restart sequence) pasted in the story; committed and pushed to main in every touched repo (`git unpushed` clean); the flag stays opt-in.

## Epic 2: Claim check and default-on publish.py

Goal: any size of artifact (folders, binaries, share) flows through the command by staged refs
and `publish.py` uses the service by default; every scripted publisher keeps working. Rollback:
`ARTIFACTS_VIA_SERVICE=0`.

### Story 2.1: Staging bucket and ref reads

As the service, I want to read staged blobs by `sha256:` ref and verify them, so that commands
stay small and bytes are never trusted unchecked.

**Acceptance Criteria:**

1. **Given** MinIO bucket `artifact-staging` (private, ILM expiry 10 days, key `sha256/<hex>`, unversioned), **Then** anonymous access is denied (curl returns 403) and the ILM rule is read back via `mc ilm rule ls`.
2. **Given** a command with `ref`, **When** processed, **Then** the service reads the blob, re-hashes it, rejects a mismatch (`digest_mismatch`, permanent) and replies `failed` with `retryable: true` for a missing blob (`staged_blob_missing`) (AD-8).
3. **Given** staged and inline files in one command, **Then** both materialize into the same artifact.
4. **Given** the service credential, **Then** it can read staging and write `projects`, and the least-privilege policy is recorded.
5. **Given** a staged blob that disappears between the read of file 1 and file 2, **Then** the command is `failed`/retryable with nothing partially published.

**Technical notes:** `artifact_service/adapters/s3_store.py`, `artifact_service/pipeline.py`, policy JSON for `~/docker/stacks/persistence/minio/policies/` (reference only), ILM via `mc`.

**Tests:** fake-store tests for digest mismatch, missing blob, mixed inline and ref, vanishing blob.

**Definition of Done:** tests green; bucket and ILM created and recorded; committed and pushed to main; live proof: a command with one ref blob (3 MiB) publishes and the anonymous sha matches.

### Story 2.2: Client staging and spool

As a producer, I want the client to stage large blobs and keep them until the terminal reply,
so that a long outage never loses an artifact.

**Acceptance Criteria:**

1. **Given** files that do not fit the 512 KiB serialized limit (base64 growth counted), **Then** the client inlines smallest-first and stages the rest with `mc` (multipart) to `artifact-staging/sha256/<hex>` and sends refs (AD-8).
2. **Given** a blob already in staging, **Then** the client skips the PUT only when HEAD shows it was staged less than 24 hours ago.
3. **Given** the spool entry, **Then** it holds the command and copies of the blobs until a terminal reply; **every resend runs the staging step again first**, so a resend after the 7-day stream window re-stages before it publishes (AD-9).
4. **Given** a retryable `failed` (`staged_blob_missing`), **Then** the client re-stages and resends the same `command_id` and the service re-runs it (failed is not sticky).
5. **Given** staging unreachable, **Then** the receipt is `pending` with the URL and the spool keeps everything.
6. **Given** the Mac, **Then** staging uses the existing `delo` alias until story 5.4 and stdlib python only; the spool disk use is capped with a clear error above a configured size.

**Technical notes:** `~/code/skillex/all-skills/artifacts/scripts/{publish.py,bus.py}`. Commit in the skillex repo.

**Tests:** fake-mc tests (stage, skip fresh, restage stale, missing-blob resend, unreachable staging, restage-on-resend).

**Definition of Done:** tests green; committed and pushed to main; live proof: a real folder of more than 5 MiB publishes through staging from big-chungus and a 200 MiB blob stages from the Mac, and the spool entry is removed after the reply.

### Story 2.3: Share through the service

As someone sharing an artifact externally, I want `--share` to go through the command with the
token and link lint handled by the service, so that bearer links stay out of the event stream.

**Acceptance Criteria:**

1. **Given** `publish.py --share`, **Then** audience is `external`, host `minio-share`, and `share_token` appears only in `command.data.artifact.share_token` and the client's 0600 spool file (AD-19); `--share-token` is honored.
2. **Given** the reply and the fact, **Then** neither carries `entry_url` or the token, only `share_token_sha256`; the client prints the URL from the token it holds; the ledger, location row, dead-letter rows and journald output hold the token hash only.
3. **Given** the same bytes shared under a new token, **Then** a new artifact is created (AD-5 refinement), and republishing under the same token and bytes is `duplicate`.
4. **Given** content with internal links, **Then** the service replies `rejected` (`internal_link`) unless `options.allow_link` names them (AD-14); external video is `rejected`.
5. **Given** the command fixtures and the validator, **Then** a share URL anywhere in a reply or fact is refused.

**Technical notes:** `artifact_service/{policy.py,pipeline.py}`, `~/code/skillex/all-skills/artifacts/scripts/publish.py`, `schemas/bloodbank/project/artifact.create.json`.

**Tests:** share token, supersede-by-token, link-lint, validator negative probes, token-not-in-ledger/log scan.

**Definition of Done:** tests green; committed and pushed to main; live proof: a real `--share` publish serves the page at `share/<token>/<name>/` and neither the reply nor the fact (read back from the stream), the sqlite file nor the service journal contains the token.

### Story 2.4: Caller compatibility sweep

As the owner of every script that shells `publish.py`, I want proof, before the default flips,
that each caller parses the new receipt, so that no producer is broken by the switch.

**Acceptance Criteria:**

1. **Given** `ARTIFACTS_VIA_SERVICE=1` set explicitly (the default is still 0), **Then** each caller (`33god-platform/scripts/atlas.py`, `atlas-drift.sh`, `factory-forge.sh`, `waybill/waybill/publish.py`, skillex `asks-ledger/scripts/asks.py`, `holocene apps/api/src/reviews.ts`, `tolt/tools/owner-desk/build.mjs`, `green-in-between native/tools/qa/match_live.py` and `android_novice.py`) is shown by a dry or real run to parse the new receipt (extra `state`/`command_id` keys, last-line URL, `pending` with exit 0) without change, or a fix is committed in the owning repo.
2. **Given** a caller that treats a non-`published` state as failure, **Then** it is fixed to accept `duplicate` and `pending`.
3. **Given** `bus.py --pending`, **Then** it lists spooled commands with URLs and ages.
4. **Given** the service is down, **Then** every caller still gets a URL and exit 0 (`pending`).

**Technical notes:** the nine callers above (each in its own repo), `~/code/skillex/all-skills/artifacts/{SKILL.md,scripts/}`.

**Tests:** a receipt-compatibility test that runs each caller's parsing path against a pending, published and duplicate receipt.

**Definition of Done:** the per-caller proof table in the story; committed and pushed to main in every touched repo (`git unpushed` clean); live proof: atlas and factory publishers run once against the live service.

### Story 2.5: Default on

As the platform owner, I want `publish.py` to use the service by default, so that the legacy path
stops being the normal route.

**Acceptance Criteria:**

1. **Given** the flag default is 1 for `publish.py`, **Then** `ARTIFACTS_VIA_SERVICE=0` still selects the legacy path, and `publish.py --version` prints the client contract version.
2. **Given** the parity `command` leg, **Then** it is wired into the existing Candybar run (`--alert`) so a non-zero leg pages.
3. **Given** the Macs, **Then** their skillex copy is updated and each is shown to publish through the service (receipt `state` field) before the story closes.

**Technical notes:** `~/code/skillex/all-skills/artifacts/{SKILL.md,scripts/publish.py}`, `ops/live/artifact-parity.py`.

**Tests:** flag default tests.

**Definition of Done:** tests green; committed and pushed to main; live proof: a default-flag publish from big-chungus and from a Mac shows `state: published`. The 24-hour zero-findings soak is a gate (below), not part of this story.

## Epic 3: Video and galleries through the service

Goal: `video.py` and galleries go through the command; the service owns transcoding and R2.
Rollback: `ARTIFACTS_VIA_SERVICE=0` for video.py. `video.py` flipped to the service by default at the epic 3 gate (`bus.via_service(default=True)`, like `publish.py` in 2.5), after the live proof of a video and a gallery to https://v.delo.sh.

### Story 3.1: Video contract

As a video producer, I want video and gallery options in the contract, so that tokens, posters
and captions are part of the command and not side channels.

**Acceptance Criteria:**

1. **Given** the schema, **Then** `artifact.video` and `artifact.items[]` (AD-4a) are added additively and validate for kind video and gallery only; before this story they were refused.
2. **Given** a video command, **Then** the source is always a `ref` (never inline), the token is explicit with `token_source` existing|minted|explicit, and a reply carries `url_changed`.
3. **Given** external video, **Then** it is rejected at the schema level.
4. **Given** fixtures and the idempotency formula, **Then** the key covers the source sha and options, and the fact id covers the outputs.

**Technical notes:** `schemas/bloodbank/project/artifact.create.json`, `validate.py`, fixtures, `docs/event-naming.md`.

**Tests:** positive and negative fixtures; smoketests.

**Definition of Done:** `mise run smoketest:schemas` green; committed and pushed to main; live proof: `bb emit --check` of a video command succeeds.

### Story 3.2: Service video encode

As the platform, I want the service to probe, encode and package video on a heavy lane, so that
agents are never slowed by an encode.

**Acceptance Criteria:**

1. **Given** a video command, **Then** the heavy lane (concurrency 1, run under `heavy`) probes, encodes, makes poster and captions and builds the player page (logic moved from `video.py`); an `accepted` reply is sent first and `+WPI` progress acks keep the delivery alive (AD-12).
2. **Given** a source ref of several GB, **Then** the service checks free disk before materializing, works in a temp dir, and removes it on success, failure and crash recovery.
3. **Given** a file ffprobe or ffmpeg rejects, **Then** the reply is `rejected` (deterministic, not retried 20 times) (AD-10).
4. **Given** a failure mid-encode, **Then** redelivery resumes idempotently.

**Technical notes:** `artifact_service/video.py` (from `~/code/skillex/all-skills/artifacts/scripts/video.py`), heavy lane in `pipeline.py`.

**Tests:** fake-ffmpeg lane tests (accepted then published; mid-encode crash; bad media; low disk).

**Definition of Done:** tests green; committed and pushed to main; live proof: a short real clip is encoded by the service into a local output directory and the player page plays it (no R2 write yet).

### Story 3.3: R2 publish and token authority

As the platform, I want the service to be the only R2 writer with the final say on tokens, so that
one name has one URL.

**Acceptance Criteria:**

1. **Given** an encoded video, **Then** the service uploads to R2 `video/<token>/<name>` and purges the Cloudflare cache (logic moved from `video.py`), with credentials as `op://` refs resolved at unit start (AD-19).
2. **Given** the name already has a token in R2, **Then** the service keeps it and the reply says `url_changed` if the client sent another; the concurrent first publish of one name from two machines is decided by the same rule and recorded (spine open question 3).
3. **Given** a video fact, **Then** host is `r2-video` and the manifest covers the outputs.
4. **Given** a redelivery after a partial upload, **Then** no duplicate R2 objects (content-hashed media).

**Technical notes:** `artifact_service/adapters/r2_store.py`, `pipeline.py`.

**Tests:** fake-R2 tests (token reuse, `url_changed`, partial-upload redelivery, purge call).

**Definition of Done:** tests green; committed and pushed to main; live proof: a short real clip published by command appears at `https://v.delo.sh/<token>/<name>`.

### Story 3.4: Galleries

As someone comparing video samples, I want galleries through the service, so that multi-item
pages get one token and one fact.

**Acceptance Criteria:**

1. **Given** `artifact.items[]`, **Then** the service publishes each item and the gallery page (labels, Pick button) under one token.
2. **Given** a republish with a changed item, **Then** the gallery page updates and the old item is pruned after verify.
3. **Given** the fact, **Then** it describes the gallery as one artifact of kind gallery with the item manifest.

**Technical notes:** `artifact_service/video.py` gallery builder from `video.py --gallery`.

**Tests:** gallery build and prune tests.

**Definition of Done:** tests green; committed and pushed to main; live proof: a two-item gallery loads and Pick copies the choice.

### Story 3.5: video.py thin client

As a video producer, I want `video.py` to keep its CLI and become a thin client, so that the
service is the only R2 writer.

**Acceptance Criteria:**

1. **Given** the flag, **Then** `video.py` resolves the token read-only from R2 or mints one, stages the source, sends the command and prints the deterministic URL immediately (AD-13).
2. **Given** a 30-minute budget, **Then** it waits for the terminal reply (an `accepted` reply does not end the wait); on timeout the receipt is `pending`, the URL is the same.
3. **Given** `url_changed`, **Then** the receipt shows the final URL.
4. **Given** `--list`, **Then** it keeps working read-only; `--delete` still uses the legacy path until story 5.3.
5. **Given** `publish.py <video>`, **Then** it hands off to `video.py` as before.

**Technical notes:** `~/code/skillex/all-skills/artifacts/scripts/video.py`. Commit in the skillex repo.

**Tests:** fake-bus client tests; receipt tests.

**Definition of Done:** tests green; committed and pushed to main; live proof: `ARTIFACTS_VIA_SERVICE=1 video.py clip.mp4` publishes through the service and the player page plays.

## Epic 4: Vault sink from the published fact

Goal: every published artifact lands in the DeLoDocs vault from the fact alone. Rollback:
disable the new projector durable.

### Story 4.1: Projector consumes published

As the vault owner, I want the projector to write artifacts from `project.artifact.published`,
so that vault content no longer depends on the sidecar.

**Acceptance Criteria:**

1. **Given** a durable on `bloodbank.evt.project.artifact.published`, **Then** for `minio-projects` files are fetched by anonymous https GET, sha-checked against the manifest and written under `<mapped Projects/<Name>>/<YYYY-MM-DD>/<name>/` (AD-16).
2. **Given** the date, **Then** it is `url_date`, else `published_at` in America/New_York.
3. **Given** the existing mapping, hold and no-clobber `-<sha8>` rules, **Then** they apply unchanged; unmapped projects hold and never drop; the sink never deletes.
4. **Given** a replayed fact, **Then** no duplicate is written.
5. **Given** the old `artifact.created` durable still running (until story 5.2), **Then** no vault path is written twice by the two inputs (the no-clobber rule decides).

**Technical notes:** `services/artifact-vault-projector/main.py`, its tests and unit.

**Tests:** projector tests with a fake HTTP fetcher; mapping, hold, no-clobber, replay and two-input cases.

**Definition of Done:** tests green; committed and pushed to main; live proof: a real publish produces the folder in the vault.

### Story 4.2: Pointer notes

As a vault reader, I want a pointer note for artifacts whose bytes the vault does not hold, so
that every artifact is findable.

**Acceptance Criteria:**

1. **Given** `r2-video`, `minio-share` (no URL, `share_token_sha256` only) or an artifact over 64 MiB, **Then** only a `<name>.md` pointer note is written (title, kind, host, date, entry URL when public).
2. **Given** `minio-projects` files, **Then** the pointer note is also written next to them.
3. **Given** a share artifact, **Then** no token or share URL appears in the vault.

**Technical notes:** `services/artifact-vault-projector/main.py`.

**Tests:** note content tests per host; share leak test.

**Definition of Done:** tests green; committed and pushed to main; live proof: a video and a share publish each produce a note.

### Story 4.3: Backfill and live proof

As the vault owner, I want historical facts projected and the parity leg rebased, so that the
vault is complete and its gap is measured.

**Acceptance Criteria:**

1. **Given** the existing `project.artifact.published` facts, **When** an explicit backfill runs, **Then** it first prints a dry-run count, is bounded per run (file and byte caps) and rate-limited so DeLoDocs' Syncthing is not flooded, missing vault entries appear, and re-running writes nothing.
2. **Given** `artifact-parity.py`, **Then** the `vault` leg counts published facts with no projection and reads 0.
3. **Given** a live publish through the service, **Then** the vault entry appears within 60 s.

**Technical notes:** `services/artifact-vault-projector/`, `ops/live/artifact-parity.py`.

**Tests:** backfill idempotency and cap tests; parity leg test.

**Definition of Done:** tests green; committed and pushed to main; live proof: parity `vault` leg 0 and one end-to-end publish observed in the vault.

## Epic 5: Every producer on the command, storage locked

Goal: nothing writes storage but the service; every producer uses the command. Rollback:
restore saved MinIO policy JSON and R2 token (saved before each step), `git revert` client and
sidecar commits. Story 5.5 changes shared credentials. It runs inside the normal epic loop
(owner decision 2026-12-04: "don't wait for me on 5-5, just run it"); its safety comes from
saving the MinIO policy JSON and R2 token before any change and proving the service and every
machine still publish after it, not from an operator watching.

### Story 5.1: Private host

As the platform, I want a private artifact host, so that the sidecar's captures (BMAD docs, notes)
never land in the anonymous-GET `projects` bucket.

**Acceptance Criteria:**

1. **Given** audience `private`, **Then** the schema accepts it for page/file/folder, host is `minio-private`, the bucket `artifact-private` has no anonymous access, no hubs are written, and the fact's host enum includes it (readers that hard-code the enum are audited and fixed or recorded).
2. **Given** a private command, **Then** the service stores and verifies through an authenticated GET (not anonymous) and the reply carries no URL.
3. **Given** the vault sink (AD-16), **Then** it fetches `minio-private` with its own read-only credential (`op://` ref) and writes the pointer note without a URL.
4. **Given** a direct anonymous GET of a private object, **Then** it returns 403.

**Technical notes:** `schemas/bloodbank/project/{artifact.create,artifact.published}.json`, `validate.py`, `artifact_service/pipeline.py` and `adapters/s3_store.py`, `services/artifact-vault-projector/`.

**Tests:** contract probes, private-store tests, sink private-fetch test.

**Definition of Done:** tests green; bucket created and recorded; committed and pushed to main; live proof: a private page is stored, the vault note appears, and the anonymous GET is 403.

### Story 5.2: Sidecar sends commands

As the platform, I want the sidecar to send `artifact.create` instead of emitting
`artifact.created`, so that inferred artifacts go through the same door.

**Acceptance Criteria:**

1. **Given** an inferred artifact, **Then** the sidecar sends the command with `origin.tool artifact-sidecar`, audience `private`, `causationid` = the source agent event id, and stops emitting `project.artifact.created`.
2. **Given** the outbox and holds, **Then** they now track commands awaiting a terminal reply.
3. **Given** an agent write that `publish.py` already published, **Then** the sidecar does not send a second command for the same bytes (dedupe by content sha against the agent's own publish command).
4. **Given** the vault, **Then** sidecar captures still reach it through the published fact and the parity `vault` leg stays 0.
5. **Given** `artifact-parity.py`, **Then** the `sidecar` leg compares captures to commands.

**Technical notes:** `services/artifact-sidecar/`, `ops/systemd/artifact-sidecar/artifact-sidecar.service`, `ops/live/artifact-parity.py`.

**Tests:** sidecar tests with a fake bus (command sent, hold on missing reply, no created event, publish.py dedupe).

**Definition of Done:** tests green; committed and pushed to main; live proof: a real agent write becomes a command, a reply, a fact and a vault note.

### Story 5.3: Delete through the service

As a producer, I want deletion as a command and a fact, so that locking storage does not
break `video.py --delete`.

**Acceptance Criteria:**

1. **Given** `bloodbank.project.artifact.delete` and `bloodbank.project.artifact.deleted` (allowlists updated, schemas, fixtures), **Then** they validate per AD-17.
2. **Given** a delete command, **Then** the service removes the objects (and purges the Cloudflare cache for r2-video), sets the location tombstone, emits the fact and replies.
3. **Given** the same content republished after a delete, **Then** it is applied, not `duplicate` (AD-5).
4. **Given** `video.py --delete`, **Then** it sends the command (thin client).
5. **Given** the vault sink, **Then** it does not delete (AD-16); a delete leaves the vault copy.

**Technical notes:** `schemas/bloodbank/project/`, `validate.py`, `artifact_service/pipeline.py`, `video.py`.

**Tests:** delete pipeline, tombstone and idempotency tests.

**Definition of Done:** tests green; committed and pushed to main; live proof: a test artifact is created then deleted by command and its URL returns 404.

### Story 5.4: Scoped credentials and inventory

As the owner, I want every direct writer found and every machine on a scoped credential before
anything is locked, so that the lock cannot break an unrelated tool.

**Acceptance Criteria:**

1. **Given** the `delo` alias is the MinIO root credential and serves other buckets, **Then** an inventory lists every writer that uses it against `projects`, `share` or R2 `video` (known: `33god-platform/aperture/scripts/update-ship-board.sh` writes `projects/33god/<uuid>/g33-ship-board` in place; also check `recordings`, `holocene-auto` users, cron/Candybar jobs, `backfill_events.py`) and each is migrated to a command or given a documented scoped grant.
2. **Given** a scoped MinIO user (stage and read only) and an R2 read token, **Then** each agent machine (big-chungus and every Mac) has a new alias (`ARTIFACTS_MC_ALIAS`) using it, delivered through the existing credential path for that machine (op:// on big-chungus, the Bitwarden DeLoSecrets folder for the Macs), and a real publish from each is shown through the scoped alias.
3. **Given** the service credential, **Then** it is shown to be a separate MinIO user that does not depend on the agent alias or on root, and the service's R2 writer and Cloudflare purge credentials are their own too: a bucket-`video` R2 token and a zone Cache Purge token minted for the service, replacing the five refs that today point at the shared item "Cloudflare R2 - video bucket (v.delo.sh)" that agents' `video.py` also reads (`deferred-work.md` DW-32).
4. **Given** the spike, **Then** a direct `mc cp` with the scoped alias into `projects` returns AccessDenied, and root's ability to bypass policy is recorded (spine open question 2).
5. **Given** each machine, **Then** `publish.py --version` shows a client at or above the contract version the lock needs.
6. **Given** the saved "before" policy JSON and R2 token metadata, **Then** they are stored next to the story file.

**Technical notes:** `~/docker/stacks/persistence/minio/policies/`, `~/code/skillex/all-skills/artifacts/scripts/`, `33god-platform/aperture/scripts/update-ship-board.sh`, Atlas component notes mentioning `delo/`.

**Tests:** client alias-selection tests; inventory script output.

**Definition of Done:** the inventory table and the AccessDenied transcript pasted; committed and pushed to main in every touched repo; live proof: a publish from each machine succeeds through the scoped alias and the old `delo` writers are migrated or granted.

### Story 5.5: Lock writes, retire legacy

As the owner, I want direct writes refused, so that the service is provably the only writer.

**Acceptance Criteria:**

1. **Given** the story 5.4 inventory is empty, **Then** root and the old `delo` write path are removed from agent machines for `projects`, `share` and `video` (other buckets keep what they need), and the cutover timestamp is recorded for the parity audit.
2. **Given** agent machines, **Then** a direct `mc cp` into `projects` or `share` returns AccessDenied, shown in the story (AD-18).
3. **Given** the agent machines, **Then** both big-chungus and the Macs publish successfully through the command after the lock, and the service itself still writes (shown, not assumed).
4. **Given** the legacy upload path in `publish.py`/`video.py`, `ARTIFACTS_VIA_SERVICE` and `ARTIFACTS_BUS`, **Then** they are removed, and the saved MinIO policy JSON is kept for rollback.
5. **Given** root keys, **Then** they live only in DeLoSecrets.

**Technical notes:** `~/docker/stacks/persistence/minio/policies/`, `~/code/skillex/all-skills/artifacts/scripts/`, the artifacts and artifact-service skills.

**Tests:** client tests prove no storage write code remains.

**Definition of Done:** saved policy JSON path recorded before the first change; the AccessDenied transcript and the service-still-writes transcript; if any post-lock publish fails, restore the saved policy in the same session and record why; committed and pushed to main in every touched repo; live proof: a publish from each machine succeeds after the lock.

### Story 5.6: Parity and live status

As the owner, I want parity rebased on commands and the zero-streak measured, so that done is
measured and the Atlas shows live.

**Acceptance Criteria:**

1. **Given** `artifact-parity.py`, **Then** the `published` leg is an audit (a storage location newer than the cutover timestamp with no ledger row means a direct write; pre-ledger and legacy-layout locations are ignored), `sidecar` is rebased on commands, and `artifact_parity_zero_streak_days` is exported.
2. **Given** the zero-streak metric, **Then** a Candybar check alerts when the streak resets.
3. **Given** the Atlas record, **Then** `artifact-service.yaml` status flips to `live` only when the soak gate (below) is met, a scripted check (`artifact_parity_zero_streak_days >= 7`) is what flips it, the artifacts skill and the `artifact-service` skill drop their "under construction" notes at that moment, and I-16 is marked complete in `initiatives.md`.

**Technical notes:** `ops/live/artifact-parity.py`, `33god-platform/components/artifact-service.yaml`, initiatives doc.

**Tests:** parity unit tests; zero-streak test; audit cutoff test.

**Definition of Done:** tests green; committed and pushed to main; live proof: the metric is exported and the alert rule loads. The 7-day streak itself is a gate (below).

## Soak gates (owner or Candybar, not loop stories)

| After | Gate | Checked by |
| --- | --- | --- |
| Story 1.7 | the `command` parity leg reads 0 and one real day of opt-in publishes shows no `rejected`/`failed` the owner did not cause | owner |
| Story 2.5 | the `command` leg reads 0 for 24 hours of normal default-on use before epic 3 starts | `artifact_parity_missing{leg="command"}` |
| Story 5.5 | one week on the scoped alias with no AccessDenied from a legitimate tool (journald, Loki, owner) before 5.6 closes | owner |
| Story 5.6 | `artifact_parity_zero_streak_days >= 7` on every leg; then the Atlas flips to `live` and I-16 closes | scripted check in 5.6 |
