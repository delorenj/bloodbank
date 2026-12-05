# Epic 5 Context: Every producer on the command, storage locked

<!-- Generated from planning artifacts. Regenerate with compile-epic-context if planning docs change. -->

## Goal

Make the artifact-service provably the only writer of artifact storage (MinIO `projects`/`share`/`artifact-private`, R2 `video`) and the command `bloodbank.project.artifact.create` the only way an artifact comes to exist. Belsky level: the asker is "the sidecar and `video.py --delete` still bypass the door"; the level above is every artifact producer on every agent machine, so a private host, a delete command, scoped credentials and a refused direct write cover the whole level. Closes I-16; rollback is restoring the saved MinIO policy JSON and R2 token, plus `git revert` of the client and sidecar commits.

## Stories

- Story 5.1: Private host
- Story 5.2: Sidecar sends commands
- Story 5.3: Delete through the service
- Story 5.4: Scoped credentials and inventory
- Story 5.5: Lock writes, retire legacy
- Story 5.6: Parity and live status

## Requirements & Constraints

- Sidecar captures (BMAD docs, notes) must never land in the anonymous-GET `projects` bucket. They go to a private host, audience `private`, host `minio-private`, bucket `artifact-private`: no anonymous access, page/file/folder only, no hubs, no URL in the reply or pointer note, anonymous GET returns 403.
- Deletion is a command plus a fact. The service removes objects, purges the Cloudflare cache for r2-video, sets the location tombstone (same content republished later is applied, not `duplicate`), emits the fact, replies. The vault sink never deletes; a delete leaves the vault copy.
- Agent-machine credentials may stage (`artifact-staging` Put/Head) and read only; they cannot write or delete in `projects`/`share`/`artifact-private` and hold only an R2 read token for `video`. A direct `mc cp` into `projects` or `share` returning AccessDenied is the acceptance proof.
- The service's own MinIO user, R2 writer token and Cloudflare purge token must be separate from the agent alias and from root (replacing refs to the shared "Cloudflare R2 - video bucket" item that agents' `video.py` also reads, DW-32).
- The legacy `delo` mc alias is the MinIO root credential and also serves other buckets (`recordings`, `holocene-auto`, the ship board written by `33god-platform/aperture/scripts/update-ship-board.sh`). Root may be removed from agent machines only after the inventory shows every remaining writer to `projects`, `share` or R2 `video` migrated or given a documented scoped grant. Other buckets keep what they need. Root keys live only in DeLoSecrets.
- Rollout order is fixed: scoped user created, each machine's alias (`ARTIFACTS_MC_ALIAS`) switched and proven by a real publish, service credential proven separate, then root removed from agents. Save policy JSON and R2 token metadata next to the story file before each change; if a post-lock publish fails, restore the saved policy in the same session and record why.
- Story 5.5 changes shared credentials but runs inside the normal loop (owner decision 2026-12-04, "just run it"); safety comes from saved state and proving big-chungus, every Mac and the service itself still publish after the lock.
- After the lock, `ARTIFACTS_VIA_SERVICE`, `ARTIFACTS_BUS` and all legacy storage-write code in `publish.py`/`video.py` are removed; client tests prove no storage write code remains.
- Parity: `published` leg becomes an audit (a storage location newer than the cutover timestamp with no ledger row means a direct write; pre-ledger and legacy-layout locations ignored), `sidecar` leg compares captures to commands, `artifact_parity_zero_streak_days` is exported, and a Candybar check alerts when the streak resets. Atlas record flips to `live` only via a scripted check (`streak >= 7`), at which point skills drop their "under construction" notes and I-16 is marked complete.
- No secrets in files (`op://DeLoSecrets/...` refs, never `/usr/bin/op`); no absolute paths, presigned URLs or share URLs in envelopes; metrics labels never carry ids.

## Technical Decisions

- Contract: adds `private` audience, `minio-private` to the fact host enum, `delete` to COMMAND_ACTIONS and `deleted` to EVENT_ACTIONS (`bloodbank.project.artifact.delete` / `.deleted`). Touch `schemas/bloodbank/project/{artifact.create,artifact.published}.json`, new delete schemas and fixtures, and `services/agent-hooks/core/validate.py`; vocabulary via `bb contract`, gate with `mise run smoketest:schemas`. Until 5.1 ships, the schema refuses `audience: private`.
- Host is derived, never sent: external means `minio-share`, internal video/gallery `r2-video`, private `minio-private`, everything else `minio-projects`.
- Private store/verify uses an authenticated GET. The vault sink fetches `minio-private` with its own read-only `op://` credential and writes a pointer note without a URL. Readers that hard-code the host enum (Candystore, projector) must be audited and fixed or recorded.
- Sidecar (`services/artifact-sidecar/`, its systemd unit) sends `artifact.create` with `origin.tool artifact-sidecar`, audience `private`, `causationid` = source agent event id; stops emitting `project.artifact.created`. Its outbox and holds track commands awaiting a terminal reply. It dedupes by content sha against the agent's own publish command. `project.artifact.created` schema deletion is deferred until Candystore readers stop querying it.
- Delete is ordered against creates by the same watermark rule as supersede (AD-12); `video.py --delete` becomes a thin client. Pipeline lives in `artifact_service/pipeline.py` and `adapters/s3_store.py`; runtime imports only in `adapters/`.
- Service tests: `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` (no nats-py or boto3). Client tests: `~/code/skillex/all-skills/artifacts/scripts`, `python3 -m pytest`. MinIO policies live in `~/docker/stacks/persistence/minio/policies/`. Mac credentials are delivered via the Bitwarden DeLoSecrets folder, big-chungus via `op://`. Clients stay stdlib-only and `publish.py --version` must show a contract version the lock needs.
- Parity code: `ops/live/artifact-parity.py`; Atlas record `33god-platform/components/artifact-service.yaml`; initiatives doc in 33GOD.

## Cross-Story Dependencies

- 5.1 gates 5.2 (sidecar needs the private host). 5.2 retires `artifact.created`, ending the two-input overlap with the vault sink from epic 4; the parity `vault` leg must stay 0.
- 5.3 must land before 5.5, since locking storage breaks `video.py --delete` otherwise. 5.4 (inventory, scoped alias on every machine, separate service credentials, AccessDenied spike) gates 5.5 (lock, legacy removal, records the cutover timestamp). 5.5's cutover timestamp feeds 5.6's `published` audit leg.
- Soak gates are owner or Candybar checks, not loop stories: one week on the scoped alias with no legitimate AccessDenied before 5.6 closes; `artifact_parity_zero_streak_days >= 7` on every leg before the Atlas flips to `live` and I-16 closes.
- Builds on epics 1 to 4 (command, claim check, video/galleries, vault sink). Stories touching other repos (skillex, 33god-platform) commit and push those repos themselves; live proofs run from the shared checkout `~/code/33GOD/bloodbank` after pulling, and shared-infra changes save "before" state first.
