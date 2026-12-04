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

- Service tests run as `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider`, with no nats-py or boto3 installed. Runtime imports live only in `artifact_service/adapters/`.
- Contract changes pass `mise run smoketest:schemas`.
- Never write a credential into a file; use `op://DeLoSecrets/...` refs. Never call `/usr/bin/op`.
- Commit only the story's own paths (`git commit -- <paths>`), then `git pull --rebase --autostash && git push` to main. End the message with `Co-Authored-By: Claude Code <noreply@anthropic.com>`.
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
| FR1, FR3, FR4, FR12 (skill + atlas) | Epic 1 |
| FR2 (minio-projects), FR6 (inline) | Epic 1 |
| FR5, FR7, FR6 (full), share | Epic 2 |
| FR1 (video, gallery), FR2 (r2-video) | Epic 3 |
| FR8 | Epic 4 |
| FR9, FR10, FR11, FR2 (everyone) | Epic 5 |

## Epic List

1. Epic 1: Command contract and service skeleton (phase 1)
2. Epic 2: Claim check and default-on publish.py (phase 2)
3. Epic 3: Video and galleries through the service (phase 3)
4. Epic 4: Vault sink from the published fact (phase 4)
5. Epic 5: Every producer on the command, storage locked (phase 5)

## Epic 1: Command contract and service skeleton

Goal: the contract exists and is enforced, the service stores inline page/file/folder artifacts
to MinIO `projects`, and a real `publish.py` run behind `ARTIFACTS_VIA_SERVICE=1` goes through it
end to end. Rollback: unset the flag, stop the unit, set `max_age` back to 1d.

### Story 1.1: Contract

As a producer author, I want one validated command, reply and fact shape, so that every producer
and the service agree on bytes, location and ids before any code moves.

**Acceptance Criteria:**

1. **Given** `schemas/bloodbank/project/artifact.create.json`, **When** a command or reply envelope is validated, **Then** `kind: command` uses `$defs.command_data` and `kind: reply` uses `$defs.reply_data` (AD-3), both `additionalProperties: false`, with inline-xor-ref files and the 512 KiB serialized limit enforced.
2. **Given** `artifact.published.json`, **When** `producer`/`service` are `artifact-service` and `origin.basis` is `artifact_service`, **Then** it validates; **And** basis `artifact_service` with a different producer, or without a uuid `causationid`, fails (AD-6). `origin.tool` accepts `artifact-sidecar`; existing fixtures still pass unchanged.
3. **Given** `validate.py`, **When** `project.artifact.create` is checked, **Then** `artifact` is an allowed entity and `create` a command action; `assert_project_invariants` applies (`ordering_key project:<slug>`, `schema_version` 1); the validator recomputes `idempotency_key` per AD-5 including the share-token refinement and rejects a mismatch; `project_artifact_published_ids` gains the share-token term.
4. **Given** `bin/bb-emit`, **When** `--kind command --type bloodbank.project.artifact.create` runs, **Then** it derives `idempotency_key` with the AD-5 formula (special case like `system.multiplexer.resume`), and `bb emit --check` prints the right type, subject, schemaref and dataschema.
5. **Given** fixtures for a command (inline, ref, share), every reply state and the new fact, **When** `mise run smoketest:schemas` and `smoketest:project-artifact-contracts` run, **Then** positive and negative probes (absolute path, `..`, both inline and ref, oversize, host mismatch, share URL in a reply) pass.
6. **Given** `docs/event-naming.md`, **Then** it documents the command, reply, state machine and the AD-5 key.

**Technical notes:** `schemas/bloodbank/project/artifact.create.json`, `schemas/bloodbank/project/artifact.published.json`, `services/agent-hooks/core/validate.py` (allowlists ~146-190, `project_artifact_published_ids` ~516, `assert_project_invariants` ~875), `bin/bb-emit`, `ops/smoketest/smoketest-project-artifact-contracts.py`, `services/agent-hooks/tests/fixtures/`, `docs/event-naming.md`.

**Tests:** fixture-driven positive and negative cases in `services/agent-hooks/tests`; the two smoketests.

**Definition of Done:** the tests above green; `bb emit --check` output pasted in the story; committed and pushed to main; live proof: `bb emit --check --type bloodbank.project.artifact.create` succeeds on the live checkout.

### Story 1.2: Service skeleton

As the platform, I want the artifact-service consumer running with a ledger, outbox and reply
(fake storage), so that the processing order and crash behavior are proven before real bytes move.

**Acceptance Criteria:**

1. **Given** `compose/nats/streams.json`, **When** applied, **Then** `BLOODBANK_COMMANDS.max_age` is 7d live (verified through `/jsz`) and in the file (AD-9).
2. **Given** the 9 other durable consumers on `BLOODBANK_COMMANDS`, **When** audited, **Then** each is listed with whether it can act on a command up to 7 days old and any needing a staleness guard is recorded as an open question or fixed (spine open question 4).
3. **Given** a valid command and fake ports, **When** the pipeline runs, **Then** it follows AD-10: validate, ledger, watermark, materialize, policy, write, verify, prune, one sqlite transaction (ledger plus outbox), reply, ack, then the outbox fact.
4. **Given** a redelivered command, **Then** the stored reply is resent (same `command_id`) or `duplicate` is returned (same key), and an older command at a location is `superseded` (AD-12).
5. **Given** injected crashes between each step (before commit, after commit before reply, after reply before ack, after outbox write before fact), **Then** no duplicate objects and exactly one fact result.
6. **Given** a transient error, **Then** the command naks with backoff; at `max_deliver` 20 the service replies `failed` and writes a dead-letter row (AD-10).
7. **Given** `ops/systemd/artifact-service/bloodbank-artifact-service.service`, **Then** it is a template (op:// refs resolved by `op run`, no plaintext) and `python3 -m artifact_service --status` and `--dead-letters` work.

**Technical notes:** `services/artifact-service/{pyproject.toml,artifact_service/{contract,ledger,pipeline,policy,metrics,__main__}.py,artifact_service/adapters/nats_bus.py,tests/}`; adapters import nats-py only inside `adapters/`; sqlite at `~/.local/state/artifact-service/state.sqlite3` (0600, WAL).

**Tests:** pipeline tests with in-memory fakes covering each crash point, ordering, supersede, dead letter; no nats-py/boto3 import under `tests/` (the `.bmad-loop/policy.toml` verify gate).

**Definition of Done:** tests green under plain `python3`; the unit file committed (not enabled to write storage yet); committed and pushed to main; live proof: with the unit running on a fake-storage flag, one command emitted with `bb emit` gets a `published` reply and an outbox fact visible in `BLOODBANK_EVENTS`, with the audit table pasted.

### Story 1.3: Inline store to MinIO

As a producer, I want inline artifacts stored, verified and indexed by the service, so that the
bytes at the deterministic URL match what I sent.

**Acceptance Criteria:**

1. **Given** an inline page/file/folder command (`minio-projects`), **When** processed, **Then** objects land at `projects/<slug>/<url_date>/<name>/<path>` with `Content-Type` from `media_type` plus `charset=utf-8` for text types, bytes verbatim, no BOM (AD-10, AD-15).
2. **Given** the write, **Then** every object is anonymously fetched over https and its sha256 matches before the reply; a mismatch retries then `failed`.
3. **Given** a republish with fewer files, **Then** objects at the location that are not in the new manifest are deleted only after verification.
4. **Given** `options.index` true, **Then** the day and project hub pages are rewritten (best effort, serialized per project) with output identical to today's `publish.py` for the same input (golden fixture).
5. **Given** the command, **Then** the fact has `producer`/`service` `artifact-service`, basis `artifact_service`, `causationid = command_id` and an id equal to `idempotency_key` for these kinds (AD-5, AD-6).
6. **Given** a credential-named file or private-key material, **Then** the reply is `rejected` with `error.code` `credential_file` or `key_material` and nothing is written (AD-14).
7. **Given** the unit is running, **Then** the node-exporter textfile (AD-20) is written and a MinIO user `artifact-service` with write on `projects` only exists, its credentials supplied as `op://` refs.

**Technical notes:** `artifact_service/{hubs.py,policy.py}` (moved from `~/code/skillex/all-skills/artifacts/scripts/publish.py`), `artifact_service/adapters/{s3_store.py,https_verify.py}` (boto3), `metrics.py`, MinIO policy file under `~/docker/stacks/persistence/minio/policies/` (reference only).

**Tests:** hub golden test; policy refusal tests; fake-S3 verify mismatch test; metrics file test.

**Definition of Done:** tests green; committed and pushed to main; live proof: a real inline command stores a small page, the anonymous URL returns the same sha256, the hub shows it, and the fact is in Candystore.

### Story 1.4: publish.py via service

As a person publishing an artifact, I want `publish.py` to send the command behind a flag and
keep the same receipt, so that nothing changes for me and the service starts doing the work.

**Acceptance Criteria:**

1. **Given** `ARTIFACTS_VIA_SERVICE=1` and inline-sized input, **When** `publish.py <path> --name N --project P` runs, **Then** it builds the command (AD-4, AD-5), writes the spool entry before any network call, sends it with `bus.py` (HPUB, `Nats-Msg-Id = command_id`) and waits up to 20 s for the terminal reply (AD-13).
2. **Given** a `published` or `duplicate` reply, **Then** the receipt has `ok:true`, `state`, `command_id`, `entry_url`, and the last stdout line is the URL; the spool entry is removed.
3. **Given** no reply in time, **Then** the receipt is `state: pending`, `ok:true`, the same deterministic URL, exit 0, and the spool entry stays.
4. **Given** a `rejected` or `failed` reply, **Then** `ok:false`, exit 1, with `error`.
5. **Given** the next run or `bus.py --replay`, **Then** spooled commands older than 10 minutes are resent; `bus.py --pending` lists them.
6. **Given** input too large to inline, **Then** the tool exits with a clear message that points to the legacy path (staging arrives in epic 2); with the flag unset, behavior is byte-for-byte the legacy path.
7. **Given** the client, **Then** it carries no content-policy code for the service path (AD-14), is stdlib-only and imports on macOS system python.

**Technical notes:** `~/code/skillex/all-skills/artifacts/scripts/{publish.py,bus.py}`, spool at `${XDG_STATE_HOME:-~/.local/state}/artifacts/command-spool/`.

**Tests:** client tests with a fake bus (published, duplicate, timeout to pending, rejected, resend after restart); legacy-path regression test with the flag unset.

**Definition of Done:** tests green; committed and pushed (skillex repo and the bloodbank bump) to main; live proof: `ARTIFACTS_VIA_SERVICE=1 publish.py` of a real page returns `state: published` and the URL serves the bytes.

### Story 1.5: Live proof and skill

As the platform owner, I want the end-to-end run proven live and the rules written down, so that
the design stays on rails while the later epics build on it.

**Acceptance Criteria:**

1. **Given** the unit running against real MinIO and NATS, **When** `ARTIFACTS_VIA_SERVICE=1 publish.py` runs a real artifact (page and a multi-file folder), **Then** one command, one reply, one fact appear, and the replay of the same command yields `duplicate` with no second fact.
2. **Given** the service stopped, **When** `publish.py` runs, **Then** the receipt is `pending`; **When** the service starts, **Then** the command completes, the reply and fact appear and the spool resend resolves without a second artifact (crash/replay live).
3. **Given** `ops/live/artifact-parity.py`, **Then** a new `command` leg reports 0 findings: every ledger row is terminal, `published` rows have their fact in Candystore, and stale pending commands are counted.
4. **Given** `~/code/skillex/all-skills/artifact-service/SKILL.md` (created here), **Then** it states the contract, the flag, how to check a command (`bb emit --check`, ledger, reply), failure modes and rollback, and is Skillex-registered.
5. **Given** the Atlas record `33god-platform/components/artifact-service.yaml`, **Then** its status is `partial` and the factory/atlas gates pass; I-16 in `initiatives.md` links the spine and epics.

**Technical notes:** `ops/live/artifact-parity.py`, `~/code/skillex/all-skills/artifact-service/SKILL.md`, `33god-platform/components/artifact-service.yaml`, `33GOD/_bmad-output/planning-artifacts/initiatives.md`.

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

1. **Given** MinIO bucket `artifact-staging` (private, ILM expiry 10 days, key `sha256/<hex>`), **Then** anonymous access is denied (curl returns 403) and the ILM rule is read back via `mc ilm rule ls`.
2. **Given** a command with `ref`, **When** processed, **Then** the service reads the blob, re-hashes it, rejects a mismatch (`digest_mismatch`, permanent) and replies `failed` with `retryable: true` for a missing blob (`staged_blob_missing`) (AD-8).
3. **Given** staged and inline files in one command, **Then** both materialize into the same artifact.
4. **Given** the service credential, **Then** it can read staging and write `projects` but cannot write staging objects it does not need to (least privilege recorded in the policy file).

**Technical notes:** `artifact_service/adapters/s3_store.py`, `artifact_service/pipeline.py`, policy JSON for `~/docker/stacks/persistence/minio/policies/` (reference only), ILM via `mc`.

**Tests:** fake-store tests for digest mismatch, missing blob, mixed inline and ref.

**Definition of Done:** tests green; bucket and ILM created and recorded; committed and pushed to main; live proof: a command with one ref blob (3 MiB) publishes and the anonymous sha matches.

### Story 2.2: Client staging and spool

As a producer, I want the client to stage large blobs and keep them until the terminal reply,
so that a long outage never loses an artifact.

**Acceptance Criteria:**

1. **Given** files that do not fit the 512 KiB limit, **Then** the client inlines smallest-first and stages the rest with `mc` (multipart) to `artifact-staging/sha256/<hex>` and sends refs (AD-8).
2. **Given** a blob already in staging, **Then** the client skips the PUT only when HEAD shows it was staged less than 24 hours ago.
3. **Given** the spool entry, **Then** it holds the command and copies of the blobs until a terminal reply; a resend after the 7-day stream window re-stages and resends (AD-9).
4. **Given** a retryable `failed` (`staged_blob_missing`), **Then** the client re-stages and resends the same `command_id`.
5. **Given** staging unreachable, **Then** the receipt is `pending` with the URL and the spool keeps everything.
6. **Given** the Mac, **Then** staging uses the existing `delo` alias and stdlib python only.

**Technical notes:** `~/code/skillex/all-skills/artifacts/scripts/{publish.py,bus.py}`.

**Tests:** fake-mc tests (stage, skip fresh, restage stale, missing-blob resend, unreachable staging).

**Definition of Done:** tests green; committed and pushed to main; live proof: a real folder of more than 5 MiB publishes through staging and the spool entry is removed after the reply.

### Story 2.3: Share through the service

As someone sharing an artifact externally, I want `--share` to go through the command with the
token and link lint handled by the service, so that bearer links stay out of the event stream.

**Acceptance Criteria:**

1. **Given** `publish.py --share`, **Then** audience is `external`, host `minio-share`, and `share_token` appears only in `command.data.artifact.share_token` (AD-19); `--share-token` is honored.
2. **Given** the reply and the fact, **Then** neither carries `entry_url` or the token, only `share_token_sha256`; the client prints the URL from the token it holds.
3. **Given** the same bytes shared under a new token, **Then** a new artifact is created (AD-5 refinement), and republishing under the same token is `duplicate`.
4. **Given** content with internal links, **Then** the service replies `rejected` (`internal_link`) unless `options.allow_link` names them (AD-14); external video is `rejected`.
5. **Given** the command fixtures and the validator, **Then** a share URL anywhere in a reply or fact is refused.

**Technical notes:** `artifact_service/{policy.py,pipeline.py}`, `~/code/skillex/all-skills/artifacts/scripts/publish.py`, `schemas/bloodbank/project/artifact.create.json`.

**Tests:** share token, supersede-by-token, link-lint, validator negative probes.

**Definition of Done:** tests green; committed and pushed to main; live proof: a real `--share` publish serves the page at `share/<token>/<name>/` and neither the reply nor the fact (read back from the stream) contains the token.

### Story 2.4: Default on and compatibility

As the owner of every script that shells `publish.py`, I want the default flipped with proof
that each caller still works, so that no producer is broken by the switch.

**Acceptance Criteria:**

1. **Given** the flag default is 1 for `publish.py`, **Then** `ARTIFACTS_VIA_SERVICE=0` still selects the legacy path.
2. **Given** each caller (`33god-platform/scripts/atlas.py`, `atlas-drift.sh`, `factory-forge.sh`, `waybill/waybill/publish.py`, skillex `asks-ledger/scripts/asks.py`, `holocene apps/api/src/reviews.ts`, `tolt/tools/owner-desk/build.mjs`, `green-in-between native/tools/qa/match_live.py` and `android_novice.py`), **Then** a dry or real run is shown to parse the new receipt (extra `state`/`command_id` keys, last-line URL) without change, or a fix is committed in the owning repo.
3. **Given** `bus.py --pending`, **Then** it lists spooled commands with URLs and ages.
4. **Given** the service is down, **Then** every caller still gets a URL and exit 0 (`pending`).
5. **Given** the parity `command` leg, **Then** it has read 0 for 24 hours of normal use.

**Technical notes:** the nine callers above, `~/code/skillex/all-skills/artifacts/{SKILL.md,scripts/}`.

**Tests:** a receipt-compatibility test that runs each caller's parsing path against a pending, published and duplicate receipt.

**Definition of Done:** the per-caller proof table in the story; committed and pushed to main in every touched repo; live proof: atlas and factory publishers run once against the live service.

## Epic 3: Video and galleries through the service

Goal: `video.py` and galleries go through the command; the service owns transcoding and R2.
Rollback: `ARTIFACTS_VIA_SERVICE=0` for video.py.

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

### Story 3.2: Service video lane

As the platform, I want the service to transcode and publish video on a heavy lane, so that
agents are never slowed by an encode and the R2 writer is single.

**Acceptance Criteria:**

1. **Given** a video command, **Then** the heavy lane (concurrency 1, `heavy`) probes, encodes, makes poster and captions, uploads to R2 `video/<token>/<name>` and purges the Cloudflare cache (logic moved from `video.py`); an `accepted` reply is sent first and `+WPI` progress acks keep the delivery alive (AD-12).
2. **Given** the name already has a token in R2, **Then** the service keeps it and the reply says `url_changed` if the client sent another (spine open question 3).
3. **Given** the R2 credentials, **Then** they are `op://` refs resolved at unit start (AD-19).
4. **Given** a video fact, **Then** host is `r2-video` and the manifest covers the outputs.
5. **Given** a failure mid-encode, **Then** redelivery resumes idempotently with no duplicate R2 objects.

**Technical notes:** `artifact_service/video.py` (from `~/code/skillex/all-skills/artifacts/scripts/video.py`), `adapters/r2_store.py`, heavy lane in `pipeline.py`.

**Tests:** fake-ffmpeg and fake-R2 lane tests (accepted then published; token reuse; mid-encode crash).

**Definition of Done:** tests green; committed and pushed to main; live proof: a short real clip published by command appears at `https://v.delo.sh/<token>/<name>`.

### Story 3.3: Galleries

As someone comparing video samples, I want galleries through the service, so that multi-item
pages get one token and one fact.

**Acceptance Criteria:**

1. **Given** `artifact.items[]`, **Then** the service publishes each item and the gallery page (labels, Pick button) under one token.
2. **Given** a republish with a changed item, **Then** the gallery page updates and the old item is pruned after verify.
3. **Given** the fact, **Then** it describes the gallery as one artifact of kind gallery with the item manifest.

**Technical notes:** `artifact_service/video.py` gallery builder from `video.py --gallery`.

**Tests:** gallery build and prune tests.

**Definition of Done:** tests green; committed and pushed to main; live proof: a two-item gallery loads and Pick copies the choice.

### Story 3.4: video.py thin client

As a video producer, I want `video.py` to keep its CLI and become a thin client, so that the
service is the only R2 writer.

**Acceptance Criteria:**

1. **Given** the flag, **Then** `video.py` resolves the token read-only from R2 or mints one, stages the source, sends the command and prints the deterministic URL immediately (AD-13).
2. **Given** a 30-minute budget, **Then** it waits for the terminal reply; on timeout the receipt is `pending`, the URL is the same.
3. **Given** `url_changed`, **Then** the receipt shows the final URL.
4. **Given** `--list`, **Then** it keeps working read-only; `--delete` still uses the legacy path until story 5.2.
5. **Given** `publish.py <video>`, **Then** it hands off to `video.py` as before.

**Technical notes:** `~/code/skillex/all-skills/artifacts/scripts/video.py`.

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

**Technical notes:** `services/artifact-vault-projector/main.py`, its tests and unit.

**Tests:** projector tests with a fake HTTP fetcher; mapping, hold, no-clobber and replay cases.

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

1. **Given** the existing `project.artifact.published` facts, **When** an explicit backfill runs (DeliverPolicy new for the durable, then a bounded replay), **Then** missing vault entries appear and re-running writes nothing.
2. **Given** `artifact-parity.py`, **Then** the `vault` leg counts published facts with no projection and reads 0.
3. **Given** a live publish through the service, **Then** the vault entry appears within 60 s.

**Technical notes:** `services/artifact-vault-projector/`, `ops/live/artifact-parity.py`.

**Tests:** backfill idempotency test; parity leg test.

**Definition of Done:** tests green; committed and pushed to main; live proof: parity `vault` leg 0 and one end-to-end publish observed in the vault.

## Epic 5: Every producer on the command, storage locked

Goal: nothing writes storage but the service; every producer uses the command. Rollback:
restore saved MinIO policy JSON and R2 token, `git revert` client and sidecar commits.

### Story 5.1: Sidecar sends commands

As the platform, I want the sidecar to send `artifact.create` instead of emitting
`artifact.created`, so that inferred artifacts go through the same door.

**Acceptance Criteria:**

1. **Given** an inferred artifact, **Then** the sidecar sends the command with `origin.tool artifact-sidecar`, `causationid` = the source agent event id, and stops emitting `project.artifact.created`.
2. **Given** the outbox and holds, **Then** they now track commands awaiting a terminal reply.
3. **Given** the open question on sidecar exposure, **Then** it is answered (projects bucket is anonymous GET) or captures use a private host before this story ships.
4. **Given** `artifact-parity.py`, **Then** the `sidecar` leg compares captures to commands.

**Technical notes:** `services/artifact-sidecar/`, `ops/systemd/artifact-sidecar/artifact-sidecar.service`, `ops/live/artifact-parity.py`.

**Tests:** sidecar tests with fake bus (command sent, hold on missing reply, no created event).

**Definition of Done:** tests green; committed and pushed to main; live proof: a real agent write becomes a command, a reply and a fact.

### Story 5.2: Delete through the service

As a producer, I want deletion as a command and a fact, so that locking storage does not
break `video.py --delete`.

**Acceptance Criteria:**

1. **Given** `bloodbank.project.artifact.delete` and `bloodbank.project.artifact.deleted` (allowlists updated, schemas, fixtures), **Then** they validate per AD-17.
2. **Given** a delete command, **Then** the service removes the objects (and purges the Cloudflare cache for r2-video), emits the fact and replies.
3. **Given** `video.py --delete`, **Then** it sends the command (thin client).
4. **Given** the vault sink, **Then** it does not delete (AD-16); a delete leaves the vault copy.

**Technical notes:** `schemas/bloodbank/project/`, `validate.py`, `artifact_service/pipeline.py`, `video.py`.

**Tests:** delete pipeline and idempotency tests.

**Definition of Done:** tests green; committed and pushed to main; live proof: a test artifact is created then deleted by command and its URL returns 404.

### Story 5.3: Lock writes, retire legacy

As the owner, I want direct writes refused, so that the service is provably the only writer.

**Acceptance Criteria:**

1. **Given** MinIO root may bypass bucket policy (spine open question 2), **Then** a spike result is recorded and the lock design follows it.
2. **Given** scoped agent credentials (stage and read only; R2 read token), **Then** a direct `mc cp` into `projects` or `share` returns AccessDenied, shown in the story (AD-18).
3. **Given** the agent machines, **Then** both big-chungus and the Macs publish successfully through the command after the switch.
4. **Given** the legacy upload path in `publish.py`/`video.py`, `ARTIFACTS_VIA_SERVICE` and `ARTIFACTS_BUS`, **Then** they are removed, and the saved MinIO policy JSON is kept for rollback.
5. **Given** root keys, **Then** they live only in DeLoSecrets.

**Technical notes:** `~/docker/stacks/persistence/minio/policies/`, `~/code/skillex/all-skills/artifacts/scripts/`, the artifacts and artifact-service skills.

**Tests:** client tests prove no storage write code remains.

**Definition of Done:** the AccessDenied transcript; committed and pushed to main in every touched repo; live proof: a publish from each machine succeeds after the lock.

### Story 5.4: Parity and live status

As the owner, I want parity rebased on commands with a 7-day zero streak, so that done is
measured and the Atlas shows live.

**Acceptance Criteria:**

1. **Given** `artifact-parity.py`, **Then** the `published` leg is an audit (a storage location with no ledger row means a direct write), `sidecar` is rebased on commands, and `artifact_parity_zero_streak_days` is exported.
2. **Given** 7 consecutive days of zero findings on every leg after the last producer migrated, **Then** the story is closed.
3. **Given** the Atlas record, **Then** `artifact-service.yaml` status is `live`, the artifacts skill and the `artifact-service` skill drop their "under construction" notes, and I-16 is marked complete in `initiatives.md`.

**Technical notes:** `ops/live/artifact-parity.py`, `33god-platform/components/artifact-service.yaml`, initiatives doc.

**Tests:** parity unit tests; zero-streak test.

**Definition of Done:** tests green; committed and pushed to main; live proof: the 7-day zero-streak metric value shown and the Atlas page reading live.
