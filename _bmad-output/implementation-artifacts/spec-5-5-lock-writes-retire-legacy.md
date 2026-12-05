---
title: 'Story 5.5: Lock writes, retire legacy'
type: 'feature'
created: '2026-12-05'
baseline_revision: '2802b7d3bdf7140fa355160a805997b123da97b8'
status: 'done'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-5-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-5-4-scoped-credentials-and-inventory.md'
  - '{project-root}/_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md'
warnings: ['oversized']
deferred:
  - summary: >-
      No server-side sweep of other MinIO writers (other users, root's other service accounts, tiny-chungus) backs the "service is the only writer" claim.
    evidence: |-
      The lock covers what the intent names: agent-side root aliases, the Mac svcacct M1PB, agent-pad and the two shared R2 tokens. The before state lists other users (artcraft-full, ship-board-rw, damian-upload and others) and root service accounts such as "Telnyx call recordings" and "earshot-private-device" with no impliedPolicy, so they inherit root and can write projects/share. tiny-chungus's mc config was not checked. These existed before this story. Settle it with a policy-by-policy audit of every user and svcacct against projects/share/artifact-private, plus an alias sweep on tiny-chungus.
    location: >-
      _bmad-output/implementation-artifacts/spec-5-5-before/mc-admin-user-list.json, delorenj-svcaccts.jsonl
    severity: medium
  - summary: >-
      The lock proof does not verify that the shared Cloudflare purge token 81fc35db is disabled; step R only checks that the R2 S3 keys are refused.
    evidence: |-
      The cutover record says both shared tokens were disabled, but no automated check reads token 81fc35db's status back. Settle it with a GET /user/tokens/81fc35db... (or a purge attempt with that token) inside artifact-lock-proof.py.
    location: >-
      ops/live/artifact-lock-proof.py step_shared_r2
    severity: medium
  - summary: >-
      artifact-service-share-proof.py's POLICIES lists three service policies, but the service user has four (artifact-service-private-rw was added by the private-sink story), so the S check fails.
    evidence: |-
      Rerun at review: 113/114, "FAIL S: exactly the three committed policies are attached" with attached = private-rw, projects-rw, share-rw, staging-ro. private-rw was already attached in the before state, so this predates 5.5. Fix by adding the private policy to POLICIES (and its committed-file comparison) or by checking a superset.
    location: >-
      ops/live/artifact-service-share-proof.py:72
    severity: low
---

<intent-contract>

## Intent

**Problem:** Agent machines still hold MinIO root and a write path that bypasses the service. On big-chungus the mc aliases `delo`, `delodrive` and `deloroot` are the root user `delorenj`. On the Mac, `delo` is the root service account `M1PBXV…` (item "MinIO", `msx4eomqfogehgh2p26yvzni4y`). The `agent-pad-upload` container holds root in a plaintext `s3.env`. Any agent can read the shared R2 writer token from the item "Cloudflare R2 - video bucket" (`yd5qvshbstx2kfn2gualwm2jwa`, tokens `e245dca1…` "r2-video-publisher" and `81fc35db…` "v.delo.sh cache purge"). And `publish.py`/`video.py` still carry the legacy upload path (`ARTIFACTS_VIA_SERVICE=0`, `ARTIFACTS_BUS`). So the service is not provably the only writer.

**Approach:**
- One new MinIO user, `agent-general`, takes root's place in every agent-side root alias. It keeps full S3 rights on every other bucket, can read `projects`/`share`, and cannot write, delete or reconfigure them. It has no access at all to `artifact-private`.
- The root aliases are rebound to it. `deloroot` is deleted. The Mac's root service account is disabled. The two shared Cloudflare tokens are disabled.
- First, the four readers that still used root or the shared token are moved to `artifacts`/`artifacts-video`, and all legacy write code is deleted.
- The cutover is recorded, and a proof shows refused direct writes, publishes from every machine, the service writing, and the other buckets still working.
- Belsky level: the asker is "artifact tools still have a root write path". The level above is every tool on every agent machine that held root, whatever bucket it writes. So the lock rebinds the alias every tool already uses, rather than migrating artifact tools one at a time, and `mac-artifact-client-setup.sh` provisions the same `delo` for any future Mac.

## Boundaries & Constraints

**Always:**

*Before state, saved before the first change (DoD)*
- Directory: `_bmad-output/implementation-artifacts/spec-5-5-before/`.
- Contents, with no secret values (access keys at most 6 characters):
  - `mc admin user list --json` and the policy list plus `policy info` for every policy;
  - the `delorenj` svcacct list with status (`M1PBXV…` included);
  - the metadata of the two shared Cloudflare tokens (id, name, status, policies);
  - both machines' alias lists (name, URL, 6-character key prefix) for `~/.mc/config.json` and `config.json.old`;
  - the `agent-pad` `s3.env` key NAMES;
  - the containers that bind-mount `~/.mc/config.json`;
  - `ROLLBACK.md`, the exact restore commands: rebind `delo`/`delodrive`/`deloroot` to root from `op://DeLoSecrets/hwatizsoschtnq5oleume6kdpu/…` (the fields `.env.op` uses), `mc admin user svcacct enable` M1PB, re-enable both Cloudflare tokens (`PUT /user/tokens/{id}` with status `active`), restore `s3.env`'s compose wiring, and `git revert` of the client and reader commits.
- Record this path in the Auto Run Result.

*`agent-general` (MinIO)*
- Policy file: `~/docker/stacks/persistence/minio/policies/agent-general-no-artifact-write.json`.
  - Allow `s3:*` on `arn:aws:s3:::*`.
  - Deny `s3:*` on `artifact-private` and `artifact-private/*`.
  - Deny every object write, delete, retention or tagging action, multipart abort, and bucket delete or config write (policy, lifecycle, versioning, notification, tagging, replication, object-lock, encryption) on `projects`, `projects/*`, `share` and `share/*`.
  - Use explicit actions or MinIO-supported wildcards (`s3:Put*`, `s3:Delete*`). Prove whichever form you choose by a refused live put and delete.
- Created through the policies README pattern: item "MinIO agent general (no artifact writes)" first (fields `username`, `credential`, referenced by UUID), then the user, attach, and read back with `user info --json`. Add a README row.
- Admin (`mc admin`, bucket policy changes on the lock buckets) moves to break-glass: build an ephemeral `MC_HOST_<name>` from `op read` of the root item for that one command, and never write it to the mc config. Update the README's admin examples to match.

*Readers move off root and the shared token (resolves 5.4's deferred item)*
- holocene:
  - `apps/api/src/artifacts.ts` lists with `${ARTIFACTS_MC_ALIAS || "artifacts"}`.
  - `apps/api/scripts/artifacts-r2.py` reads the reader item `3ntydxz0btynchuy8d55vcjovi` by default (override `R2_VIDEO_READ_OP_ITEM`; `R2_VIDEO_*` env still wins).
  - Update its tests, build `apps/api`, restart `holocene-api.service`, and show that its artifact listing returns MinIO and R2 rows.
- waybill `audit_sources.py:58` defaults to `artifacts`.
- `ops/live/artifact-parity.py` defaults to `artifacts`.
- `backfill_events.py`:
  - `ARTIFACTS_BACKFILL_ALIAS` defaults to `artifacts`;
  - R2 reads go through `video.r2_list`/`r2_credentials` (read-only), not `video.client()`;
  - it stays an event-only tool (`bus.send_batch`).
- `video.py --list` reads through `r2_list` with the read-only chain. Keep the output format that the parity R2 leg parses.

*Legacy removal (skillex `all-skills/artifacts/scripts`)*
- Delete the legacy storage-write path and everything only it reaches:
  - `publish.py`: `mc`, `payload`, `upload`, `upload_bytes`, `listing`, `url_for`/`fetch`/`verify`, `guard`/`share_lint`, `hub_token`, `PAGE`, `build_indexes`, `announce`, the legacy branch of `main`, and their dead constants.
  - `video.py`: `client`, `put`, `delete_keys`, `purge`, `publish_one`, `sweep`, `announce`, `cmd_publish`, `cmd_gallery`, `cmd_delete`, the ffmpeg encode/render helpers, `all_objects` once unused, `OP_ITEM`/`R2_VIDEO_OP_ITEM`.
  - `bus.py`: `via_service`, `enabled`, `emit`, `emit_published`, and every `ARTIFACTS_BUS` read, including the `status`/`replay` event-flag branches.
  - Also `ARTIFACTS_LEGACY_MC_ALIAS` and `ARTIFACTS_VIA_SERVICE`.
- Keep the command path, staging (`Stager`: `mc cp` only to `artifact-staging/sha256/<hex>`), delete-by-command, reads, `send_batch` and its spool if `send_batch` needs them, and `receipt_fixture.py` minus its `ARTIFACTS_VIA_SERVICE=1` guard.
- `--version` keeps its exact shape, `publish.py contract <create>.v1 <delete>.v1; path service; alias <alias>`, so existing proof regexes still match. `path` is always `service`.
- The "too many files" refusal stops pointing at `ARTIFACTS_VIA_SERVICE=0`.
- Tests:
  - Delete the legacy and flag tests (`Legacy`, `Flag`, `test_flag_values`, `test_legacy_*`, `test_version` rewritten).
  - Rework `forbid_legacy`/`forbid_video` so that none patches a deleted name.
  - Add a `NoStorageWrites` test that covers:
    1. `hasattr` is False for each deleted name;
    2. an AST scan of `publish.py`/`video.py`/`bus.py` finds no `boto3`/`botocore` import, no `put_object`/`upload_file`/`delete_object(s)` call and no `purge_cache` literal;
    3. none of the four retired env names appears in any non-test script;
    4. the real `publish.py` and `video.py` CLIs run with a fake `mc` on PATH that logs argv: every `cp`/`pipe`/`mirror`/`rm`/`put` targets only `<alias>/artifact-staging/sha256/`.
- Docs: drop the legacy, rollback-flag and `ARTIFACTS_BUS` text from:
  - `artifacts/SKILL.md` and `references/video-r2.md`;
  - `artifact-service/SKILL.md`, `references/contract.md` and `building.md` (add a 5.5 row; rollback becomes "restore from `spec-5-5-before/ROLLBACK.md`");
  - bloodbank `services/artifact-service/README.md`;
  - the rollback comment in `ops/systemd/artifact-service/bloodbank-artifact-service.service`.

*Proofs touched by the removal*
- `artifact-service-default-on-proof.py`: drop `step_legacy`.
- `artifact-service-policy-hubs-proof.py`: drop `legacy_render` and the legacy-comparison checks, and add a docstring line that 1.5's evidence holds that proof.

*Inventory gate (5.4's deferred item)*
- `artifact-writer-inventory.py` gets `--strict`: exit 1 when any entry with hits has a non-empty `lock_blocker` field. The default mode is unchanged.
- In the registry, mark the four readers `migrated` with an empty `lock_blocker` after they move. Set `client-publish`/`client-video` needs to `nothing`. Remove `legacy-until-5.5` from `DISPOSITIONS` if no entry uses it.
- Add tests for strict mode.
- `--strict` must exit 0 before the lock step runs. This is AC1's "inventory is empty".

*The lock, in this fixed order*
1. `agent-pad`: replace `s3.env` with a committed `s3.env.op` that holds `op://` refs to the agent-general item. In compose, use `environment: S3_ACCESS_KEY: ${S3_ACCESS_KEY:?…}` (the minio stack pattern) and drop `env_file`. Recreate only `agent-pad-upload` with `op run --env-file s3.env.op -- docker compose up -d agent-pad-upload`, prove it lists `holocene-auto`, then delete `s3.env`.
2. big-chungus:
   - `mc alias set delo https://s3.delo.sh` and `delodrive http://127.0.0.1:9012` with the agent-general key read from op, then `mc alias remove deloroot`;
   - write `ops/live/artifact-lock-cutover.json` (`cutover_utc` ISO-8601 Z at second precision, `story`, `locked` = `["projects","share","artifact-private","r2:video"]`, `rollback` path);
   - overwrite `~/.mc/config.json.old` with the current config;
   - `docker restart hot-master comfyui-s3-mirror` (they bind-mount the file);
   - confirm that `holocene-inbox-watcher`, `waxd`, `earshot-folder`, `tonnybox-server`, `holocene-api` and `candybar-steward` are still active and log no AccessDenied since the cutover.
3. Mac:
   - `mac-artifact-client-setup.sh` installs `delo` → `https://s3.delo.sh` with the agent-general key (same `--force-alias` and empty-read guard as the other aliases; HeyMa `transcribe` on the Mac uses it for `recordings`);
   - run it with `--force-alias mac`, then overwrite the Mac's `config.json.old`;
   - then `mc admin user svcacct disable` M1PB (break-glass root).
4. R2: set both shared tokens to `disabled` with `PUT /user/tokens/{id}` (global key from item `Cloudflare`, full body preserved). Prove that the shared item's S3 keys are refused on a list. If they are still accepted 5 minutes later, delete the two tokens and record that.
- If any post-lock publish fails, or a legitimate consumer gets AccessDenied, restore with `ROLLBACK.md` in the same session and record why.

*Proof: `ops/live/artifact-lock-proof.py [--ssh HOST]`*
- Model it on `artifact-scoped-credentials-proof.py`. Evidence (ids, codes, key prefixes only) goes to `ops/live/evidence/artifact-service-5-5/`.
- **L** (locked):
  - `mc cp` with every MinIO alias on the machine (`delo`, `delodrive`, `artifacts`, and any other alias at s3.delo.sh or :9012) into `projects`, `share` and `artifact-private` returns AccessDenied, and `rm` of an existing `projects` object is refused;
  - `deloroot` is absent;
  - no alias in `config.json` or `config.json.old` carries `delorenj` or a `delorenj` svcacct key (the svcacct list comes from break-glass);
  - the shared R2 keys are refused.
- **O** (others):
  - `delo` can make a throwaway bucket `lock-probe-<tag>`, put, get and remove in it, and remove the bucket;
  - `mc ls` of `recordings`, `holocene-auto`, `earshot`, `daily-reports` and `builds` succeeds;
  - local only: the `agent-pad-upload` container lists `holocene-auto`.
- **P** (publish): a real `publish.py` page publish through the command answers 200 with a matching sha256, then is deleted by `--delete`.
- **V**: `--version` says `path service; alias artifacts`.
- **W** (service writes, local only): run `artifact-service-r2-publish-proof.py` under the service's env.op, so the service writes R2 and purges with its own tokens. P from both machines shows the service writing `projects`.

**Never:**
- Never put a secret value in any file, evidence or log. The mc config is the client's credential store (existing practice). `s3.env` stops holding one.
- Never change the `artifact-service`, `artifact-vault-projector`, `artifact-agent`, `ship-board` or other non-root users and policies, the anonymous bucket policies, the MinIO server's root (`.env.op`), or the service's R2 writer/purge item.
- Never delete the root user or any svcacct other than disabling M1PB.
- Never restart the full bloodbank stack, n8n or hermes-gateway.
- Do not migrate the other-bucket consumers to per-bucket scoped users: agent-general covers them. That is follow-up work, not this story.
- Do not `git pull/rebase/reset/push` this repo (loop mode). Never write `sprint-status.yaml`. Commit and push skillex `all-skills` plus its pointer, `~/docker`, holocene plus the 33GOD pointer, and 33GOD (waybill), staging only your own paths in the dirty 33GOD tree.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Direct write, any agent alias | `mc cp f delo/projects/x` (also `delodrive`, `artifacts`; `share`, `artifact-private`) | AccessDenied, nothing written | — |
| Other bucket | `delo` put/get/rm in a throwaway bucket; ls `recordings` | succeeds | if refused → rollback, record |
| Legacy flag set | `ARTIFACTS_VIA_SERVICE=0 publish.py page` | ignored: publishes through the command | — |
| `ARTIFACTS_BUS=0` | any command | ignored; command path unchanged | — |
| `video.py --list` | reader alias present | lists via `r2_list`, same output format | no read creds → `Fail` naming the three sources |
| Shared R2 keys after disable | list `video` with the shared item's keys | refused (401/403) | still accepted after 5 min → delete the tokens, record |
| Inventory `--strict` | an entry with hits and a non-empty `lock_blocker` | exit 1, row shows the blocker | — |
| Post-lock publish fails | any machine | restore from `ROLLBACK.md` in the same session | record why in the Auto Run Result |

</intent-contract>

## Code Map

**Client (`~/code/skillex/all-skills/artifacts/scripts/`, submodule of `~/code/skillex`, HEAD 7118efe, clean)**
- `publish.py`
  - l.77 `ALIAS`; l.190-385 the legacy helpers listed in Boundaries; l.388 `LEGACY_HINT` (used at l.458).
  - l.650 `service = bus.via_service(default=True)` and its legacy branch at l.672-709; l.540 the delete flag guard.
  - l.594 and l.622-625 `--version`; l.90-92 the "until story 5.5" comments.
  - Service path to keep: `via_service_publish` l.438, `via_service_delete` l.534, `split_for_command`, `collect`, `resolve_project`, `slug`, `content_type`, `PUBLIC`.
- `video.py`
  - l.89 `OP_ITEM`; l.129-384 the ffmpeg helpers; l.387 `op_read(field, item=None)` (default to `READ_OP_ITEM`).
  - l.399-445 `client`/`all_objects`/`put`; l.520-547 `delete_keys`/`purge`; l.552-936 the legacy publish/gallery/delete; l.895 `cmd_list` (retarget to `r2_list` l.~1036).
  - l.1391 the flag branch in `main`.
  - Keep `r2_credentials`/`mc_alias_credentials`/`r2_list`/`sigv4_get`, `service_*`, `MEDIA_EXT` (imported by publish.py l.73), `TOKEN_RE` and `PAGE_KEY`.
- `bus.py`
  - l.129 `enabled`, l.134 `ARTIFACTS_BUS_SPOOL`, l.695 `emit`, l.729 `emit_published`, l.744 `send_batch` (keep: backfill), l.787 `via_service`.
  - l.804 `LOCK_CONTRACTS`, l.1330 `staging_alias`, l.1555 `Stager`, l.2097 `status`, l.2110 `replay`.
- `backfill_events.py`: l.42 alias default `deloroot`; l.104 `mc_files`; l.163 `r2_objects` uses `video.client()`; l.378 `send_batch`.
- `receipt_fixture.py`: l.20 and l.184-192, the `ARTIFACTS_VIA_SERVICE=1` guard.
- Tests (262 pass today):
  - `test_publish_service.py`:
    - `Harness.setUp` l.259-266;
    - `forbid_legacy` l.300-315 (about 20 callers);
    - tests at l.709-728, l.739, l.787, l.998-1008, l.1575-1587, l.1685-1745 and l.2035-2128 (`Legacy`), l.2280.
  - `test_video_service.py`:
    - `forbid_video` l.78-95;
    - tests at l.500-520, l.621-662 (`Flag`), l.942-980 (`Portable`, which drops the boto3 exemption at l.961), l.1103-1119 and l.1196.
  - `test_receipt_fixture.py`: l.42-43 and l.156-163.
  - `test_bus.py`: l.401, l.479 and l.626 (the `ARTIFACTS_BUS` event tests).
- Model for the "no mc" CLI test: `html-artifact-delivery/tests/test_publish_html_artifact.py` `PublishRetiredTests` l.346-374. `FakeMc` and `Harness` are at `test_publish_service.py` l.193-250.
- Docs:
  - `../SKILL.md` l.143-347 (flag, legacy and `ARTIFACTS_BUS` lines) and `../references/video-r2.md:14`;
  - `../../artifact-service/SKILL.md` l.45-47, 60-78, 96 and 138;
  - `references/contract.md:18`;
  - `references/building.md:27`, `:48-49`.

**Readers**
- `~/code/33GOD/holocene` (submodule, own remote, clean on main):
  - `apps/api/src/artifacts.ts:442-449` (`mc ls delo/projects/` and `share/`; spawns `scripts/artifacts-r2.py` with no env);
  - `apps/api/scripts/artifacts-r2.py:13-39` (`secret(field)`: env, then `op read` of the shared item);
  - `artifacts-r2.test.py`;
  - build: `pnpm run build` in `apps/api`;
  - unit: `~/.config/systemd/user/holocene-api.service` (`dist/server.js`, port 4000).
- `~/code/33GOD/33god-platform/waybill/waybill/audit_sources.py:58` (a plain dir in the dirty 33GOD monorepo).
- `ops/live/artifact-parity.py:171`. The candybar `artifact-parity` runs the 33GOD/bloodbank copy hourly. That copy keeps working because `delo` can still read, and it calls `video.py --list` from the live all-skills checkout.

**Other root consumers that must keep working through `agent-general` (no code change)**
- `recordings`: HeyMa wax (`waxd`, candybar `wax-calls-sync`), `transcribe`, `backup-recordings.sh` (`delodrive`).
- `holocene-auto`/`earshot`: `holocene-inbox-watcher` (`MEMO_S3_ALIAS=delodrive`; `s3direct.py:230` reads `~/.mc/config.json` directly), agent-pad `upload_proxy.py`, `earshot-folder`.
- `tonnybox` (`tonnybox-server`).
- `daily-reports`: candybar `sync-daily-reports-to-s3`, `candybar-steward`, `hindsight-memory-analysis`.
- `hot` (containers `hot-master` and `comfyui-s3-mirror` bind-mount `~/.mc/config.json`).
- `builds` (gib `publish.sh`).
- n8n workflows (`transcription-staging`, `james-brennan`).
- `delodocs-attachments`, `excalidraw`.
- Admin-only uses (artcraft `ensure-storage.sh`, the minio README) already use op refs or move to break-glass.

**Bloodbank (this repo)**
- `ops/live/artifact-writer-inventory.{py,json}` and `test_artifact_writer_inventory.py`: `build_report`, `DISPOSITIONS` l.41, and the registry entries `client-*`, `waybill-audit`, `holocene-artifacts-api`, `parity-and-proofs`.
- `ops/live/artifact-scoped-credentials-proof.py`: the structure, `check()`, the `Machine.sh` ssh runner and the evidence writer. Reuse its patterns for `artifact-lock-proof.py`. Its `VERSION_RE` at l.59 stays valid.
- `ops/live/mac-artifact-client-setup.sh`: header l.1-29, alias step l.206-260 (`AGENT_ITEM`, `alias_state`, `set_alias`).
- `ops/live/artifact-service-default-on-proof.py`: l.49 `VERSION_RE`, `step_legacy` l.187 (called at l.237), runner l.90-104.
- `ops/live/artifact-service-policy-hubs-proof.py`: l.50, `legacy_render` l.168-178, checks l.249-250.
- `ops/live/artifact-service-r2-publish-proof.py`: run under `op run --env-file=ops/systemd/artifact-service/artifact-service.env.op`.
- The model for the before state is `_bmad-output/implementation-artifacts/spec-5-4-before/`.
- `services/artifact-service/README.md` l.17, l.95 and l.326; `ops/systemd/artifact-service/bloodbank-artifact-service.service:47`.

**Infra**
- `~/docker/stacks/persistence/minio/policies/README.md`, the "Pattern for a new writer" (models are `artifact-agent-stage-read.json` and `ship-board-rw.json`).
- `~/docker/stacks/persistence/minio/.env.op:4-5`: the root item fields used for break-glass.
- `~/docker/stacks/websites/agent-pad/compose.yml:50-70` and `s3.env` (0600, gitignored, root in plaintext).
- `~/.mc/config.json` and `config.json.old` exist on both machines.

## Tasks & Acceptance

**Execution:**
1. `_bmad-output/implementation-artifacts/spec-5-5-before/` -- save the before state and `ROLLBACK.md` -- DoD.
2. skillex `artifacts/scripts/{publish,video,bus,backfill_events,receipt_fixture}.py` and tests, plus the artifacts and artifact-service skill docs -- legacy removal, `--list` via `r2_list`, backfill retarget, `NoStorageWrites` -- AC4. Run the client tests, then commit and push `all-skills` and the skillex pointer.
3. bloodbank `ops/live/artifact-service-{default-on,policy-hubs}-proof.py`, `artifact-parity.py` default alias, `services/artifact-service/README.md`, unit comment -- follow the removal.
4. holocene `artifacts.ts`, `artifacts-r2.py` plus its test -- build, restart `holocene-api`, show MinIO and R2 rows. Commit and push holocene. 33GOD: bump the holocene pointer and change waybill `audit_sources.py:58`. Commit and push only those paths.
5. `ops/live/artifact-writer-inventory.{py,json}` and tests -- `--strict` and `lock_blocker`, registry updates. `--strict` must exit 0 -- AC1 precondition.
6. `~/docker/.../minio/policies/agent-general-no-artifact-write.json` and README -- item, user, attach, read back. Commit and push `~/docker`.
7. `~/docker/stacks/websites/agent-pad/{s3.env.op,compose.yml}` -- op refs, recreate the container, prove it, delete `s3.env`. Commit and push `~/docker` -- AC5.
8. Lock big-chungus (Boundaries, *The lock* step 2) and commit `ops/live/artifact-lock-cutover.json` -- AC1, AC5.
9. `ops/live/mac-artifact-client-setup.sh` -- install `delo` with the agent-general key. Run it with `--force-alias mac`, scrub `.old`, disable the M1PB svcacct -- AC1, AC5.
10. Disable both shared Cloudflare tokens and prove they are refused -- AC1 (`video`).
11. `ops/live/artifact-lock-proof.py`, run locally and with `--ssh mac`, plus `artifact-service-r2-publish-proof.py`, `artifact-writer-inventory.py --strict`, and one `artifact-parity.py` run. Paste the AccessDenied and service-writes transcripts into the Auto Run Result -- AC2, AC3.
12. Docs: the policies README admin examples (break-glass), the epic-5 deferred item from spec 5.4 marked resolved in this spec's result, and the 5.5 row in the `artifact-service` skill.

**Acceptance Criteria:**
- Given `artifact-writer-inventory.py --strict` exits 0, when the lock runs, then no agent-side mc config on big-chungus or the Mac holds root or a root service account, `deloroot` is gone, M1PB is disabled, both shared Cloudflare tokens are disabled (or deleted), and `ops/live/artifact-lock-cutover.json` holds the cutover timestamp.
- Given any MinIO alias on big-chungus or the Mac, when `mc cp` targets `projects`, `share` or `artifact-private`, then AccessDenied, shown in the story.
- Given the lock, when the proof runs on each machine, then a page publish through the command answers 200 with a matching sha256. The service's own R2 publish and purge succeed, and other buckets (a throwaway bucket write, the `ls` of the named buckets, agent-pad) still work.
- Given `publish.py`/`video.py`/`bus.py`, when the client tests run, then `NoStorageWrites` proves no storage-write code and no `ARTIFACTS_VIA_SERVICE`, `ARTIFACTS_BUS`, `ARTIFACTS_LEGACY_MC_ALIAS` or `R2_VIDEO_OP_ITEM` remains, and `spec-5-5-before/` holds the saved policy JSON for rollback.
- Given root keys, when the machines and `~/docker` are checked, then root appears only as `op://` refs (DeLoSecrets): not in either machine's mc config, `config.json.old` or `agent-pad/s3.env`.

## Spec Change Log

## Review Triage Log

### 2026-12-05 — Review pass
- verdicts: 38 findings — high 0, medium 8, low 17, false 13, maybe-false 0
- findings:
  - `medium` `patch` (blind) `root_keys()` reads `accessKey`, but the before-state svcacct rows carry `key_prefix`, so root's service accounts drop out of the L check — `root_keys()` now also collects `key_prefix`; `is_root_key()`/`CONFIG_PY` match a full key or name or a stored prefix of 6 or more characters (lock proof 48/48 local, 32/32 Mac after the fix).
  - `low` `patch` (blind) `mac-artifact-client-setup.sh --help` prints `2,32p` and drops line 33 — now `2,33p`.
  - `false` `reject` (blind) `--strict` is vacuous because every `lock_blocker` is empty — `strict_ok` is `report["ok"] and not lock_blockers`; `ok` already fails on any unclassified or open writer, and a future entry with a blocker fails strict. Empty blockers are the result of the migration, not a dead gate.
  - `low` `patch` (blind) stale legacy references: `ARTIFACTS_VIA_SERVICE` in the share, delete and scoped proofs; "byte-identical to publish.py" in `hubs.py`, `test_hubs.py`, README:33; `disabled` in the `bus.py` docstring; "artifact.published event" in `video.py --project` help — all removed or reworded (golden fixtures are the pin).
  - `low` `patch` (blind) artifact-service SKILL.md still advertises `ARTIFACTS_VIA_SERVICE=1`/`=0` in its how-to rows, and the 5.5 row says "four readers" while listing five — rows made flagless, "five". The "stale backfill comment" could not be located in `backfill_events.py` (no legacy, `client()` or root reference left).
  - `false` `reject` (blind) parity tests weakened (golden provenance, `INTERNAL_LINK`/`SHARE_LINT_EXT` unpinned) — parity with deleted code is impossible by construction; the goldens' provenance is written in `test_render_equals_the_golden_pages_for_the_fixture_listings`, and `INTERNAL_LINK` behaviour is exercised by `test_internal_links_in_a_share_are_refused_with_path_and_hits`.
  - `medium` `defer` (blind) "only writer" is overclaimed: other MinIO users, root's other svcaccts and tiny-chungus were not swept — pre-existing writers outside the credentials the intent names; recorded in `deferred`.
  - `low` `reject` (blind) consumers moved to agent-general are not regression-tested — the lock proof's O step writes/reads/removes a throwaway bucket and lists five consumer buckets with `delo` on both machines, and the consumer units were active with zero AccessDenied after cutover; a per-consumer suite adds machinery for a path already exercised.
  - `false` `reject` (blind) agent-general has full rights on `artifact-staging` — the intent mandates "full S3 rights on every other bucket"; staging is agent-writable by design (artifact-agent has the same put) and the service verifies the sha256 it reads.
  - `low` `patch` (blind) agent-pad `compose.yml` `${S3_ACCESS_KEY:?}` breaks `compose ps/logs/down` outside `op run` — now `${...:-}` with a comment to start through `op run --env-file s3.env.op`; an empty key still fails loudly at `mc alias set` (~/docker pushed).
  - `low` `reject` (blind) proof junk left if a lock put succeeds, rollback gaps, hardcoded `MISE_PYTHON` 3.14.4 — the junk only appears when the lock is already broken and the check fails loudly; the rollback follows the intent's restore list; the 3.14.4 path is the same pin the e2e and staging proofs use. Each fix adds branches for a rare path.
  - `medium` `patch` (edge) same `root_keys` `key_prefix` defect — fixed with the blind row above.
  - `low` `patch` (edge) `step_agent_pad` checks the container key only against `ROOT_NAMES` — now uses `is_root_key()` against `root_keys()`.
  - `low` `reject` (edge) `step_shared_r2` counts any nonzero exit containing "invalid" etc. as refused — mc network errors read "dial tcp", "connection refused" or "no such host", none of which match; tightening the match risks a false fail on refusal text that was never captured. Unlikely in practice.
  - `false` `reject` (edge) no try/except around `TimeoutExpired`/`FileNotFoundError` — that is a loud crash with a non-zero exit, never a false pass.
  - `low` `reject` (edge) no cleanup when a lock put is allowed — same as the blind junk row: only reachable when the lock is broken, and that check already fails.
  - `low` `patch` (edge) agent-pad compose `${:?}` — fixed with the blind row above.
  - `low` `patch` (edge) Mac `--help` off by one — fixed with the blind row above.
  - `low` `reject` (edge) empty `general_user` is not guarded — an `op read` failure exits under `set -e`; an item whose `username` field is empty but resolves is unlikely, and the guard adds a branch.
  - `medium` `patch` (edge) the share, private and scoped proofs still use `delo` as root for `mc admin`, root bypass and cleanup, so they fail after the lock — new `ops/live/rootbg.py` (ephemeral `MC_HOST_rootbg` in a child env from the root item); scoped `ROOT_ALIAS` is `rootbg`; share/private `mc_json` and private's `mc anonymous get` go through it. Rerun: scoped 39/39, private 96/96, share 113/114 (the one failure predates 5.5; deferred).
  - `low` `patch` (edge) artifacts SKILL.md still claims a UTF-8 BOM — sentence deleted (the service adds none).
  - `low` `patch` (edge) `bus.py` docstring lists the `disabled` state — removed.
  - `false` `reject` (edge) `test_policy` weakened — see the blind parity row: constants are pinned and the rules' behaviour is tested; the cross-check target no longer exists.
  - `medium` `patch` (verification-gap a) no test feeds `r2_list`-shaped rows (string `LastModified`, `ETag`) through `backfill_events` grouping/build — new test in `test_bus.py` mocks `video.r2_list` with that real shape and asserts bytes, ETag, media type, `published_at` and entry URL.
  - `medium` `patch` (verification-gap b) `artifact-scoped-credentials-proof.py` treats `delo` as root and fails after the lock — fixed with the edge `delo`-as-root row (39/39 rerun).
  - `medium` `defer` (verification-gap c) the shared purge token's disablement is not verified by the proof — recorded in `deferred` per its filed disposition.
  - `medium` `patch` (verification-gap other) `root_keys` `key_prefix` — fixed with the blind row above.
  - `false` `reject` (intent) the strict gate is circular — see the blind `--strict` row.
  - `false` `reject` (intent) root, the service key and the service R2 token are still readable via `op` — the intent keeps root as break-glass via `op read` and the service needs its own items; the lock is on agent-held credentials.
  - `false` `reject` (intent) the rollback is credential-based, not policy-based — the intent's `ROLLBACK.md` contents are exactly the credential restores.
  - `low` `reject` (intent) AC2 is proven with `mc pipe` rather than `mc cp` — both are a PutObject under the same policy and the server answers the same AccessDenied; adding a second write form adds proof code for no new coverage.
  - `false` `reject` (intent) service writes to `share`/`artifact-private` not re-shown after the lock — the lock changed no `artifact-service` policy or credential; the private proof rerun after the lock published through the service (96/96), and the share proof published shares (113/114, unrelated failure).
  - `low` `reject` (intent) W runs the service pipeline in-process — it runs under the unit's own `env.op` and code; a unit-level rerun is the e2e proof's job and adds nothing to the lock claim.
  - `false` `reject` (intent) only one Mac — `mac` and `hub-mac` are the same host (carries-macbook-air); there is no second Mac. tiny-chungus is covered by the deferred sweep.
  - `low` `patch` (intent) the `test_video_service.py` docstring says `NoStorageWrites` lives in `test_publish_service` — now names its own file.
  - `false` `reject` (intent) the `locked` list adds `artifact-private` — the intent says agent-general has no access to `artifact-private`, so checking it is in scope.
  - `false` `reject` (intent) bloodbank-loop has uncommitted files — finalize commits them by design; the tree is clean after this pass.
  - `false` `reject` (intent) Bitwarden not covered — Bitwarden is the human copy of DeLoSecrets; agents resolve through op-router/OpenBao, and no agent alias or config reads Bitwarden.

## Design Notes

- **Why rebind `delo` instead of removing it.** About 20 automatic consumers on big-chungus (wax, inbox-watcher, earshot, tonnybox, daily-reports, hot, n8n and others) use `delo`/`delodrive` for buckets outside the lock. Migrating each one to its own user is a project. Rebinding the alias to a non-root user that cannot touch the lock buckets removes root from every one of them at once, and a policy Deny holds against that user, though not against root (5.4 step R). Per-bucket scoping is possible later without reopening the lock.
- **Why disable, not delete.** A disabled MinIO svcacct and a disabled Cloudflare token can each be switched back. That keeps the epic's rollback, "restore the saved state", true.
- **Cutover file.** 5.6's `published` audit reads `ops/live/artifact-lock-cutover.json`. Objects older than that are pre-lock.
- **Stale `MINIO_ACCESS_KEY=delorenj` plus a 10-character secret** sits in `~/code/hot/.env`, `~/code/avacadabra/.env` and the Mac's `secrets.zsh:85-86`. The live root secret is 40 characters, so this is not a valid root key. Record it in the Auto Run Result and leave it out of scope.

## Verification

**Commands:**
- `cd ~/code/skillex/all-skills/artifacts/scripts && BLOODBANK_REPO=~/code/bloodbank-loop python3 -m pytest -q -p no:cacheprovider` -- expected: all pass, `NoStorageWrites` included
- `python3 -m pytest ops/live -q -p no:cacheprovider` -- expected: all pass
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass
- `mise run smoketest:schemas` -- expected: exit 0
- `python3 ops/live/artifact-writer-inventory.py --strict` -- expected: exit 0
- `python3 ops/live/artifact-lock-proof.py` and `--ssh mac` -- expected: exit 0, every check ok
- `op run --env-file=ops/systemd/artifact-service/artifact-service.env.op -- python3 ops/live/artifact-service-r2-publish-proof.py` -- expected: exit 0
- `python3 ops/live/artifact-parity.py` -- expected: runs, R2 leg read through the reader
- holocene `apps/api` tests for `artifacts-r2` -- expected: pass

## Auto Run Result

**Status: done.** No operator actions are owed: every step, including the vault, MinIO, Cloudflare and Mac changes, was done by an agent.

Cutover: `2026-12-05T15:21:59Z` (`ops/live/artifact-lock-cutover.json`). Locked: `projects`, `share`, `artifact-private`, R2 `video`.
Before state and rollback: `_bmad-output/implementation-artifacts/spec-5-5-before/` (`ROLLBACK.md` restores root aliases, the Mac svcacct, both R2 tokens and agent-pad). No rollback was needed.

### What changed

- **New MinIO user `agent-general`** (policy `agent-general-no-artifact-write`, source `~/docker/stacks/persistence/minio/policies/`). Its credential is item `c7u1lqhu7hcv287xf7k1dd3bkd` in DeLoSecrets. It reads and writes every bucket except `projects`, `share` and `artifact-private`, which it cannot write or delete in. `s3:ForceDelete` is not a supported action in this MinIO, so bucket removal is denied through `s3:Delete*` (proved with boto3 `delete_bucket`).
- **Aliases.** `delo` and `delodrive` on big-chungus and `delo` on the Mac are rebound to `agent-general`. `deloroot` is gone. The Mac's root svcacct `M1PB...` is disabled, not deleted, and `config.json.old` on both machines was overwritten so no old root key stays on disk. `hot-master` and `comfyui-s3-mirror` (bind-mount `~/.mc/config.json`) were restarted. About 20 consumers of other buckets kept working unchanged, and the lock proof lists five of those buckets with `delo`.
- **R2.** Both shared Cloudflare tokens are disabled (`status` changed, not deleted). The shared keys are now refused with 401 on a list of `video`.
- **Readers moved off root and the shared token.** holocene artifacts API (`artifactsAlias()`, reader R2 item), `scripts/artifacts-r2.py`, waybill `audit_sources.py`, `artifact-parity.py` (default alias `artifacts`). `holocene-api` was restarted.
- **Legacy deleted** from `all-skills/artifacts/scripts/{publish,video,bus,backfill_events,receipt_fixture}.py`: every direct storage write, `ARTIFACTS_VIA_SERVICE`, `ARTIFACTS_BUS`, `ARTIFACTS_LEGACY_MC_ALIAS`, `R2_VIDEO_OP_ITEM`. `NoStorageWrites` (7 tests) in `test_video_service.py` proves no `mc cp/mirror/rm/mv` to a locked bucket and no R2 write. The service's parity tests against the deleted `publish.py` were replaced by golden hub pages and pinned constants. Docs updated (artifacts, artifact-service, contract, building, video-r2).
- **Inventory `--strict`** with `lock_blocker`; every reader is `migrated`, exit 0.
- **agent-pad** now reads `s3.env.op` (op refs, `agent-general` credential); plaintext `s3.env` deleted; `agent-pad-upload` recreated.
- **Mac setup script** `ops/live/mac-artifact-client-setup.sh` installs `delo` as `agent-general` and scrubs `config.json.old`.

### Proof transcript: AccessDenied (`ops/live/artifact-lock-proof.py`, local 48/48, `--ssh mac` 32/32)

Evidence: `ops/live/evidence/artifact-service-5-5/lock-proof-local-local1.json`, `lock-proof-mac-mac1.json`.

```
local alias=artifacts key=artifa put projects: AccessDenied
local alias=artifacts key=artifa put share: AccessDenied
local alias=artifacts key=artifa put artifact-private: AccessDenied
local alias=artifacts rm projects/bloodbank/2026-12-05/lock-proof-local1/...: AccessDenied
local alias=delo key=agent- put projects: AccessDenied
local alias=delo key=agent- put share: AccessDenied
local alias=delo key=agent- put artifact-private: AccessDenied
local alias=delo rm projects/bloodbank/2026-12-05/lock-proof-local1/...: AccessDenied
local alias=delodrive key=agent- put projects / share / artifact-private / rm: AccessDenied (x4)
local alias=ship-board key=ship-b put projects / share / artifact-private / rm: AccessDenied (x4)
local alias=tmpdelo key=- put projects / share / artifact-private / rm: AccessDenied (x4)
shared R2 key e245dca1: list video -> refused
agent-pad-upload alias delo key=agent- ls holocene-auto: exit 0; put projects: AccessDenied
mac alias=artifacts key=artifa put projects / share / artifact-private: AccessDenied (x3); rm projects/bloodbank/2026-12-05/lock-proof-mac1/...: AccessDenied
mac alias=delo key=agent- put projects / share / artifact-private: AccessDenied (x3); rm projects/bloodbank/2026-12-05/lock-proof-mac1/...: AccessDenied
```

### Proof transcript: the service still writes (W)

On both machines a staged `publish.py` (730100 bytes local, 728700 bytes Mac; over the 600 KiB claim-check floor) with the retired env switches set returned `state=published`; the URL answered 200 with the source sha256; the refused `rm` left it served (200); `publish.py --delete` answered `deleted objects=2` and the URL then answered 404. Both ran after the lock. Other checks:

```
mac/local publish: exit=0 state=published  http 200 (sha256 equal)  large file http 200
mac/local publish.py --delete: exit=0 state=deleted objects=2; URL http 404
r2-publish-proof under the unit's env.op: PASS all checks
default-on proof 6/6 local, 9/9 Mac (step_legacy removed)
```

Other buckets with `delo` after the rebind (make bucket, put, get equal bytes, rm, remove bucket; list recordings, holocene-auto, earshot, daily-reports, builds): exit 0 on both machines. No alias in `config.json` or `config.json.old` carries `delorenj` or one of its service accounts (7 root keys checked each).

### Files changed (one line each)

- bloodbank-loop `ops/live/artifact-lock-proof.py` (new): the lock proof, steps V P L O, plus local-only R A W.
- bloodbank-loop `ops/live/rootbg.py` (new, review): the break-glass root helper (ephemeral `MC_HOST_rootbg` in a child environment) for the proofs that still need `mc admin`.
- bloodbank-loop `ops/live/artifact-lock-cutover.json` (new): the cutover record that 5.6's audit reads.
- bloodbank-loop `ops/live/artifact-writer-inventory.{py,json}` and tests: `--strict` with `lock_blocker`; the readers marked `migrated`.
- bloodbank-loop `ops/live/mac-artifact-client-setup.sh`: installs `delo` as `agent-general` and scrubs `config.json.old`.
- bloodbank-loop `ops/live/artifact-service-{default-on,policy-hubs}-proof.py`: legacy steps dropped.
- bloodbank-loop `ops/live/artifact-{scoped-credentials,service-share,service-private,service-delete}-proof.py` (review): admin calls go through `rootbg`; retired env names dropped.
- bloodbank-loop `ops/live/artifact-parity.py`: the default alias is `artifacts`.
- bloodbank-loop `services/artifact-service/`:
  - `tests/test_{hubs,policy,s3_store}.py` and `tests/fixtures/hubs/golden_*.html`: golden pages and pinned constants replace the parity checks against deleted code;
  - `artifact_service/hubs.py` and `README.md`: docs and wording.
- bloodbank-loop `ops/systemd/artifact-service/bloodbank-artifact-service.service`: the rollback comment.
- bloodbank-loop `_bmad-output/implementation-artifacts/spec-5-5-before/`: the before state and `ROLLBACK.md`.
- skillex `all-skills/artifacts/scripts/{publish,video,bus,backfill_events,receipt_fixture}.py`: legacy write paths and the four env names removed.
- skillex tests: `NoStorageWrites` in `test_video_service.py`; the `r2_list`-shape backfill test in `test_bus.py`.
- skillex docs: `artifacts/SKILL.md`, `references/video-r2.md`, and `artifact-service/{SKILL.md,references/contract.md,building.md}`.
- holocene `apps/api/src/artifacts.ts` and `scripts/artifacts-r2.py`: read through `artifacts` and the reader R2 item.
- 33GOD: waybill `audit_sources.py` defaults to `artifacts`; holocene pointer bumped.
- ~/docker:
  - `stacks/persistence/minio/policies/agent-general-no-artifact-write.json` and README: the new policy and break-glass admin;
  - `stacks/websites/agent-pad/compose.yml` and `s3.env.op`: op refs, plaintext `s3.env` deleted.

### Review findings breakdown

The review raised 38 findings: 0 high, 8 medium, 17 low, 13 false.

- **Patched (8 entries).** Three were medium:
  - `root_keys` prefix match;
  - break-glass root for the share, private and scoped proofs;
  - the backfill `r2_list`-shape test.

  Five were low:
  - Mac `--help` range;
  - agent-pad key check against the full root set;
  - stale legacy wording and env names;
  - agent-pad compose interpolation;
  - BOM, `disabled` and docstring corrections.
- **Deferred (3, in frontmatter):**
  - the server-side writer sweep, other MinIO users and svcaccts plus tiny-chungus (medium);
  - a purge-token status check (medium);
  - the share proof's stale three-policy assertion, which predates 5.5 (low).
- **Rejected.** 13 were false and 7 were low. Each has its recorded reason in the Review Triage Log:
  - strict gate vacuous or circular;
  - parity tests weakened (counted twice);
  - agent-general on staging;
  - no try/except;
  - root readable via op;
  - credential-based rollback;
  - service share/private writes;
  - only one Mac;
  - `artifact-private` in the locked list;
  - uncommitted files;
  - Bitwarden;
  - the consumer regression suite;
  - proof junk, rollback gaps and the MISE pin;
  - the loose R2 refusal match;
  - no cleanup on an allowed put;
  - the empty `general_user` guard;
  - `mc pipe` vs `mc cp`;
  - W in-process.
- **Follow-up review recommended: false.** Three medium entries were patched (0 high), and every one was verified live after the fix: lock proof 48/48 and 32/32, scoped 39/39, private 96/96, and the new backfill test passes. No unverified risk remains to name.

### Verification (after the review patches)

- client tests (`all-skills/artifacts`): 259 passed, 226 subtests, `NoStorageWrites` and the new backfill test included
- `ops/live`: 130 passed
- `services/artifact-service`: 687 passed
- `mise run smoketest:schemas`: exit 0
- `artifact-writer-inventory.py --strict`: exit 0
- `artifact-lock-proof.py`:
  - local 48/48, including W (`r2-publish-proof` PASS under the unit's env.op); evidence `lock-proof-local-review1.json`;
  - `--ssh mac` 32/32; evidence `lock-proof-mac-reviewm1.json`.
- Proofs rerun after the break-glass change:
  - `artifact-scoped-credentials-proof.py`: 39/39;
  - `artifact-service-private-proof.py`: 96/96;
  - `artifact-service-share-proof.py`: 113/114. The one failure is the pre-existing three-policy assertion; it is deferred.
- `artifact-parity.py`: runs. The published leg had 0 misses out of 519 rows. The sidecar leg's backlog is older than the lock, and story 5.6 rebases it.
- holocene `apps/api` artifacts tests: 22 pass; `artifacts-r2.test.py`: OK. The live catalog through `liveArtifactCatalog()` returned projects 5159, share 36 and r2 59 rows.
- Seven consumer units were active with zero AccessDenied in the journal since the cutover: holocene-inbox-watcher, waxd, earshot-folder, tonnybox-server, holocene-api, candybar-steward and bloodbank-artifact-service.

### Notes, deferred and residual risks

- **5.4 deferred item resolved:** the Mac's root svcacct and the shared R2 tokens are no longer usable, and every named reader is migrated.
- **Stale `MINIO_ACCESS_KEY=delorenj` with a 10-character secret** remains in `~/code/hot/.env`, `~/code/avacadabra/.env` and the Mac's `secrets.zsh:85-86`. It is not a valid root key (the live root secret is 40 characters). Left alone, out of scope.
- **Root is untouched.** MinIO root (`DeLoDrive (MinIO)` item) still works against the lock buckets: a Deny holds only for non-root users (5.4 step R). Root is now a break-glass credential, used through an ephemeral `MC_HOST_rootbg`, never an alias. Anything that reads that item directly can still write; the inventory finds none.
- **Slip:** one `mc alias list delo --json` over ssh on the Mac printed about 10 characters of the old `M1PB` secret into this session's output. The key was then disabled, so the exposed secret is dead. Not written to any file.
- **Wide `delo`.** `agent-general` can still write every non-lock bucket (the point of rebinding rather than migrating 20 consumers). Per-bucket users stay a later project.
- Large file and delete paths were proven through the real service; a `locked` check on `artifacts` read access (ListBucket on `projects`) holds for holocene and waybill.
- **Residual:** root's other service accounts and the other MinIO users were not audited against the lock buckets (deferred). Until they are, "only writer" holds for every agent-held credential, not for every key MinIO knows.
