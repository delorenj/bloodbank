---
title: 'Story 5.4: Scoped credentials and inventory'
type: 'feature'
created: '2026-12-05'
baseline_revision: '073dfffba86373432ac7515a6dc4f6658d65a1fd'
status: 'done'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-5-context.md'
  - '{project-root}/_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md'
warnings: ['oversized']
deferred:
  - summary: >-
      The writer inventory exits 0 while four registered read-only consumers still depend on root `delo`/`deloroot` or the shared R2 item, so a PASS does not by itself mean root and the shared token can be revoked.
    evidence: |-
      build_report fails only on unclassified hits or open entries (ops/live/artifact-writer-inventory.py). The registry marks client-backfill (alias deloroot), waybill-audit (ARTIFACTS_MC_ALIAS default delo), holocene-artifacts-api (mc ls with delo plus the SHARED R2 item) and parity-and-proofs (artifact-parity.py default delo) as read-only, each with a non-empty `needs`. Story 5.5 removes root from agents and revokes the shared token; if it gates only on exit 0, these four readers fail with AccessDenied or an unresolvable credential. Settle it in 5.5's lock design: either migrate the four to `artifacts`/`artifacts-video`/the reader item first, or add a strict mode that fails while any hit entry still has a `needs`.
    location: >-
      ops/live/artifact-writer-inventory.py (build_report), ops/live/artifact-writer-inventory.json
    severity: medium
---

<intent-contract>

## Intent

**Problem:** Every agent machine still writes artifact storage with root power. On big-chungus the `delo` mc alias is the MinIO root user (`delorenj`). On the Mac it is a service account of root (`M1PB…`, item "MinIO"), which inherits root's rights. The artifacts client stages with that alias by default. The artifact-service writes R2 and purges Cloudflare with the same shared item, "Cloudflare R2 - video bucket (v.delo.sh)" (`yd5qvshbstx2kfn2gualwm2jwa`, DW-32), that agents' `video.py` reads. Nobody has a list of which tools would break if root left the agents. Story 5.5 cannot lock anything until that list exists and every machine runs on a scoped credential.

**Approach:** Use one scoped MinIO user, `artifact-agent` (stage and read only), and one bucket-`video` R2 read token for every agent machine. Each machine gets them as mc aliases `artifacts` and `artifacts-video`, delivered by that machine's existing path: op on big-chungus, and `mac-artifact-client-setup.sh` over ssh for a Mac. The client's default alias becomes `artifacts`. The service gets its own R2 writer token and Cache Purge token. A re-runnable inventory script with a committed registry lists every root or shared-key writer and its disposition. Belsky level: the asker is "big-chungus and the one Mac". The level above is every current and future agent machine and every tool that holds root. So the setup script provisions any Mac, the client default serves every machine with no env, and the inventory is a gate that 5.5 and later runs can re-run, not a one-off grep.

## Boundaries & Constraints

**Always:**

*Before state (AC6)*
- Save the before state under `_bmad-output/implementation-artifacts/spec-5-4-before/` before the first change. It holds:
  - `mc admin user list delo --json`;
  - `mc admin policy list` plus `policy info` for every policy;
  - the `delorenj` svcacct list (access keys only);
  - `mc anonymous get-json` for `projects`, `share`, `artifact-staging` and `artifact-private`;
  - the metadata of the two shared Cloudflare tokens, `e245dca1…` "r2-video-publisher" and `81fc35db…` "v.delo.sh cache purge" (id, name, status, policies);
  - the current `artifact-service.env.op` refs;
  - each machine's alias names, URLs and access-key names.
- It contains no secret values.

*Scoped MinIO user `artifact-agent`*
- The policy file is `~/docker/stacks/persistence/minio/policies/artifact-agent-stage-read.json`. It grants:
  - on `artifact-staging`: `s3:GetBucketLocation` and `s3:ListBucket` on the bucket, and `s3:GetObject` and `s3:PutObject` on `/*`;
  - on `projects` and `share`: `s3:GetBucketLocation` and `s3:ListBucket` on the bucket, and `s3:GetObject` on `/*`.
- It grants nothing else: no Put or Delete on `projects`, `share` or `artifact-private`, and no access to `artifact-private` at all.
- The secret lives in a new OpenBao item "MinIO artifact agent (stage+read)" with `username` and `credential` fields, referenced by UUID.

*R2 tokens (Cloudflare API via the global key in item `Cloudflare`)*
- Account DeLoNET is `f68a196c5c84014bb85f8ab97b386994`. The bucket resource is `com.cloudflare.edge.r2.bucket.f68a196c5c84014bb85f8ab97b386994_default_video`, and zone delo.sh is `eabc163cde3e31680f10fc313aecdda3`.
- Mint three tokens:
  - "r2-video-reader (agents)": Bucket Item Read only;
  - "r2-video-writer (artifact-service)": Bucket Item Read and Write;
  - "v.delo.sh cache purge (artifact-service)": Cache Purge on that zone.
- The S3 key pair is `access_key_id = token id` and `secret_access_key = sha256(token value)`.
- Store them as new items:
  - "Cloudflare R2 - video reader (agents)" with `access_key_id`, `secret_access_key` and `endpoint`;
  - "Cloudflare R2 - video writer (artifact-service)" with the five fields `access_key_id`, `secret_access_key`, `endpoint`, `purge_token` and `zone_id`.
- The service's five refs in `ops/systemd/artifact-service/artifact-service.env.op` move to the writer item.
- The shared item and its two tokens stay untouched. Legacy `video.py` writes need them until 5.5.

*Machines*
- Every agent machine (big-chungus, and the Mac `mac` = carries-macbook-air) gets two aliases:
  - `artifacts` → `https://s3.delo.sh` with the `artifact-agent` key;
  - `artifacts-video` → the R2 endpoint with the reader key.
- The existing `delo` alias is left as it is. Removing it is 5.5's job.

*Client (skillex `all-skills/artifacts/scripts`)*
- Alias selection: `bus.staging_alias()` returns `ARTIFACTS_MC_ALIAS` when it is non-blank, else the constant `DEFAULT_MC_ALIAS = "artifacts"`. There is never a fallback to `delo`.
- The legacy write path (`ARTIFACTS_VIA_SERVICE=0`) uses `ARTIFACTS_LEGACY_MC_ALIAS`, default `delo`, so the rollback switch still works until 5.5.
- `video.py`'s read-only R2 credentials (`r2_credentials`, used by `r2_list`) resolve in this order:
  1. the `R2_VIDEO_ACCESS_KEY_ID`, `R2_VIDEO_SECRET_ACCESS_KEY` and `R2_VIDEO_ENDPOINT` environment variables;
  2. the mc alias `${ARTIFACTS_VIDEO_MC_ALIAS:-artifacts-video}` (`mc alias list X --json`, which gives `accessKey`, `secretKey` and `URL`);
  3. `op read` of the reader item (`R2_VIDEO_READ_OP_ITEM`, defaulting to its UUID).
- The legacy write `client()` and the purge keep `R2_VIDEO_OP_ITEM`.
- `publish.py --version` prints `publish.py contract <create>.v1 <delete>.v1; path service|legacy; alias <alias>`.
- `bus.LOCK_CONTRACTS` = (`bloodbank.project.artifact.create.v1`, `bloodbank.project.artifact.delete.v1`) is what the lock needs.

*Inventory*
- `ops/live/artifact-writer-inventory.py` plus the registry `ops/live/artifact-writer-inventory.json`.
- It scans `~/code`, `~/.agents`, `~/docker`, `~/.config`, `~/.local/bin` and the user crontab for the registry's patterns:
  - root or root-svcacct aliases on `projects` or `share` (`delo/`, `deloroot/`, `delodrive/` followed by `projects` or `share`);
  - `ARTIFACTS_MC_ALIAS`;
  - the shared R2 item UUID;
  - `R2_VIDEO_SECRET_ACCESS_KEY`.
- It skips `.git`, `node_modules`, `_bmad-output`, `evidence`, venvs and caches, and does not follow symlinks.
- Every hit file must match a registry entry by path glob. Each entry has a disposition: `migrated`, `scoped-grant`, `read-only`, `service-own-credential`, `legacy-until-5.5`, or `open`.
- It prints a markdown table, or JSON with `--json`. The exit code is 1 when any hit is unclassified or any entry is `open`, and 0 otherwise. A registry entry with no hits is reported `gone` and does not fail the run.

*Known dispositions*
- `update-ship-board.sh` (33GOD monorepo, `33god-platform/aperture/scripts/`) gets a scoped grant:
  - MinIO user `ship-board`, policy `ship-board-rw.json`, `s3:PutObject` on `projects/33god/a88a63b1-830a-5600-9475-23877bff0e0c/g33-ship-board/*`. Add only the minimum extra actions that `mc cp` proves it needs.
  - Item "MinIO ship-board writer".
  - The script uses `${SHIP_BOARD_MC_ALIAS:-ship-board}`, and big-chungus gets that alias.
- `html-artifact-delivery/scripts/publish_html_artifact.py` (a superseded skill that writes `projects/<project>/<uuid>/`) is migrated:
  - `--publish` refuses with a retirement message that points at `artifacts/scripts/publish.py`, before any `mc` call.
  - Its plan mode is unchanged, and its tests are updated.
- `mac-artifact-client-setup.sh` installs `artifacts` and `artifacts-video` from the new items. It no longer installs `delo`, and `--force-alias` rewrites the two new aliases.
- The other-bucket root users (`recordings`, `holocene-auto`, `earshot`, `daily-reports`, `delodocs-attachments`, `artcraft`, `secret-store-backups`) and the read-only `projects` and `share` listers (waybill, holocene API, `backfill_events.py`) go in the registry with what each needs, for 5.5.

*Proof*
- `ops/live/artifact-scoped-credentials-proof.py [--ssh HOST]` writes its evidence (ids, states, codes and access-key NAMES only) to `ops/live/evidence/artifact-service-5-4/`.

**Never:**
- Never put a secret value in a file in any repo, in evidence, or in logs. The mc config is the client's own credential store, which is the existing practice.
- Never revoke or change the shared R2 item, its tokens, the `delo` alias, root, or any existing user or policy. Removal is story 5.5.
- Never touch the `artifact-service` MinIO user. No change to the service's code. Restart the service once, for the swapped refs.
- No anonymous-policy change on any bucket.
- Do not `git pull/rebase/reset/push` this repo (loop mode). Never write `sprint-status.yaml`. Commit and push skillex `all-skills` and its pointer, `~/docker`, and the 33GOD monorepo yourself, and only your own paths.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Default alias | `ARTIFACTS_MC_ALIAS` unset or blank | staging targets `artifacts/artifact-staging/sha256/<hex>` | — |
| Override alias | `ARTIFACTS_MC_ALIAS=other` | `other/...` | — |
| Alias missing on a machine | no `artifacts` alias | `StagingError` "no alias 'artifacts'", command stays pending/spooled; never falls back to `delo` | — |
| Legacy rollback | `ARTIFACTS_VIA_SERVICE=0` | legacy writes use `ARTIFACTS_LEGACY_MC_ALIAS` (default `delo`) | — |
| R2 read creds | env set / alias present / neither | env wins, else the alias, else `op read` of the reader item | all missing → `Fail` naming the three sources |
| Scoped direct write | `mc cp f artifacts/projects/...` (and `share/`, `artifact-private/`) | AccessDenied, nothing written | — |
| R2 read token write | `mc cp f artifacts-video/video/...` | AccessDenied | — |
| Root vs policy | throwaway bucket with a Deny-all PutObject bucket policy | root put succeeds (bypass recorded), `artifacts` put is refused; bucket removed after | — |
| Inventory | unregistered writer file / `open` entry | exit 1, row marked `unclassified`/`open` | — |
| Ship board | script run with alias `ship-board` | both keys overwritten, live `data.json` 200 | — |
| html-artifact-delivery | `--publish` | exit non-zero with the retirement message, no `mc` call | — |

</intent-contract>

## Code Map

**MinIO (`~/docker/stacks/persistence/minio/`, its own git repo `~/docker`)**
- `policies/README.md`
  - The "User (writer) policies" table: add rows for `artifact-agent` and `ship-board`.
  - The "Pattern for a new writer" block is the exact procedure: create the policy, create the item, `user add`, attach, then read it back with `user info --json`.
  - The keys are sorted and the actions alphabetical, which is how MinIO canonicalises them.
- The models are `policies/artifact-service-staging-ro.json` and `artifact-service-projects-rw.json`.
- Users today: mobile-deploy-hub, secret-store-backup, artcraft, artifact-service, artifact-vault-projector, damian, excalidraw. Root `delorenj` has 5 svcaccts, including `M1PB…` (the Mac's `delo`, item "MinIO").

**Client (`~/code/skillex/all-skills/artifacts/scripts/`, submodule of `~/code/skillex`)**
- `bus.py`
  - l.1317-1318 `staging_alias()` (the default `"delo"`).
  - l.1570-1575 `confirm_alias`.
  - l.786-799 `via_service` and `client_contract()`. Add `client_contracts()` and `LOCK_CONTRACTS` beside them, using the delete constants from story 5.3.
  - The header docstring l.27.
- `publish.py`
  - l.75 `ALIAS` is the legacy write alias. Rename it to the legacy env.
  - l.35 is the docstring.
  - l.591-592 and l.620-623 are `--version`.
- `video.py`
  - l.83-85 `BUCKET`, `PUBLIC` and `OP_ITEM`.
  - l.380-389 `op_read(field)` is item-bound to `OP_ITEM`. Give it an `item` parameter.
  - l.985-989 `r2_credentials()` is the read path, and l.992 `r2_list` is its only user.
  - l.391 `client()` and l.525 purge are legacy writes: leave them.
- Tests: `test_publish_service.py`
  - l.967 `test_alias_follows_the_environment...`.
  - l.874, l.1416, l.1445 and l.1924 hard-code `delo/artifact-staging`, which becomes `artifacts/`.
  - l.1001 and l.1481 cover the missing alias.
  - l.1687 `--version`.
  - Add the blank-env default test and the legacy-alias test.
  - `test_video_service.py` gets the R2 credential-order tests (env > alias > op), with `mc` and `op` faked.
- Docs: `../SKILL.md` and `all-skills/artifact-service/references/building.md` l.25-27 ("Setting up a Mac").

**Ship board (33GOD monorepo `~/code/33GOD`)**: `33god-platform/aperture/scripts/update-ship-board.sh` l.55-57, where `KEY="delo/projects/33god/a88a63b1-…/g33-ship-board"` becomes `${SHIP_BOARD_MC_ALIAS:-ship-board}`.

**html-artifact-delivery (skillex `all-skills/html-artifact-delivery/`)**
- `scripts/publish_html_artifact.py` l.1135 `--publish` flag, l.1152 `main`, l.1010 `upload`.
- `tests/`.
- `SKILL.md`, already marked "Superseded".

**Bloodbank (this repo)**
- `ops/systemd/artifact-service/artifact-service.env.op` l.26-30: the five R2 and Cloudflare refs, plus the header comment l.10-18.
- The unit is `~/.config/systemd/user/bloodbank-artifact-service.service` (`op run --env-file`, with the loop-clone drop-in).
- `ops/live/mac-artifact-client-setup.sh` l.1-27 is the header, and l.206-240 the alias step (`op item get` piped over ssh stdin).
- `ops/live/artifact-service-default-on-proof.py` l.47 `VERSION_RE`. Widen it to the new `--version` line.
- The proof models:
  - `ops/live/artifact-service-delete-proof.py` (structure, `check()`, evidence);
  - `ops/live/artifact-service-default-on-proof.py` (the `--ssh` runner: remote `/usr/bin/python3`, the remote skills checkout, `git pull --ff-only`);
  - `artifact-service-r2-publish-proof.py` (a video publish with the purge, run after the ref swap).
- ops tests live beside the scripts (`ops/live/test_artifact_parity.py` is the pattern) and run with `python3 -m pytest ops/live -q -p no:cacheprovider`.
- `_bmad-output/implementation-artifacts/deferred-work.md` DW-32: set `status: resolved` when the service refs are swapped.
- `services/artifact-service/README.md`: the credentials paragraph.

**Inventory seed (verified hits, `file:line`)**

| Path | Disposition |
|---|---|
| `skillex/all-skills/artifacts/scripts/{bus,publish,video}.py` | `migrated` (scoped alias; legacy until 5.5) |
| `skillex/all-skills/artifacts/scripts/backfill_events.py:42` | `read-only` (`ARTIFACTS_BACKFILL_ALIAS`, default `deloroot`; projects/share list + R2 list) |
| `33god-platform/aperture/scripts/update-ship-board.sh:55` | `scoped-grant` |
| `skillex/all-skills/html-artifact-delivery/scripts/publish_html_artifact.py:39,1021` | `migrated` (retired) |
| `33god-platform/waybill/waybill/audit_sources.py:58` | `read-only` (`mc find` on projects) |
| `33GOD/holocene/apps/api/src/artifacts.ts:443` | `read-only` (`mc ls`) |
| `bloodbank*/ops/live/*-proof.py`, `artifact-parity.py:171` | `read-only` / `migrated` (follows `ARTIFACTS_MC_ALIAS`) |
| `bloodbank*/ops/systemd/artifact-service/artifact-service.env.op` | `service-own-credential` |
| other buckets: `~/.local/bin/backup-recordings.sh`, `HeyMa/components/wax/src/wax/archive.py:49`, holocene `inbox_watcher.py`/`upload_proxy.py:120`, `earshot/host/earshot.py:23`, `infra/scripts/sync-daily-reports-to-s3.sh`, `obsops/scripts/inbox_cleanup.py:53`, artcraft `ensure-storage.sh`, `infra/scripts/secret-store-backups` | only listed if a pattern hits; context table in the evidence for 5.5 |

## Tasks & Acceptance

**Execution:**
1. `_bmad-output/implementation-artifacts/spec-5-4-before/` -- save the before state (Boundaries, *Before state*) -- AC6, and the rollback source for 5.5.
2. `~/docker/stacks/persistence/minio/policies/{artifact-agent-stage-read,ship-board-rw}.json` and `README.md` -- create both users through the README pattern (item first, then user, attach, read back); commit and push `~/docker`.
3. Cloudflare: mint the three tokens, create the two R2 items, and read them back (`/user/tokens/verify` with each token, an R2 list with the reader key). Swap the five refs in `artifact-service.env.op` to the writer item, restart `bloodbank-artifact-service` once, and check it is active with video served. -- AC3.
4. Skillex client, the `bus.py`, `publish.py` and `video.py` changes and tests -- alias default, legacy alias, R2 read credential order, `--version` -- AC2 and AC5. Commit and push `all-skills` and the skillex pointer.
5. `publish_html_artifact.py` and its tests -- retire `--publish`. Commit and push with step 4.
6. `update-ship-board.sh` -- add the scoped alias; prove one real run, with an existing group and field and the value unchanged so nothing changes but the publish. Commit and push 33GOD.
7. big-chungus: `mc alias set artifacts` and `artifacts-video` from the items, then the `ship-board` alias. `ops/live/mac-artifact-client-setup.sh`: install the two aliases, and fast-forward the skills. Run it against `mac`.
8. `ops/live/artifact-writer-inventory.py`, `artifact-writer-inventory.json` and `test_artifact_writer_inventory.py` -- the scanner, the registry, and the tests: classified hit, unclassified, `open`, `gone`, skipped dirs, crontab text. -- AC1.
9. `ops/live/artifact-scoped-credentials-proof.py` -- steps per machine (local, and `--ssh mac`):
   - **A**: the alias key is `artifact-agent`'s, not root's and not a root svcacct's.
   - **V**: `--version` holds both `LOCK_CONTRACTS`, with alias `artifacts`.
   - **S**: a real publish of a dir with a >600 KiB file, so a ref is staged through `artifacts`. The URL answers 200 and the sha matches.
   - **X**: `mc cp` with `artifacts` into `projects`, `share` and `artifact-private` → AccessDenied. `artifacts-video` read lists, and its write is refused.
   - **C**: the test artifact is deleted with `publish.py --delete`.
   - Local only, **R**: the root-bypass spike on a throwaway bucket.
   - Local only, **K**: the service MinIO key differs from the agent key and from root. The env.op R2 refs name the writer item, whose token ids differ from both shared tokens and from the reader. The Cloudflare policies are bucket-video Write and zone Cache Purge.
10. Run `artifact-service-r2-publish-proof.py` after the swap, so the service writes R2 and purges with its own tokens. Then run the inventory (exit 0) and paste the inventory table, the AccessDenied transcript and the root-bypass result into the Auto Run Result.
11. Docs -- the env.op header, the service README, the artifacts `SKILL.md`, `building.md`, the policies README, and DW-32 resolved.

**Acceptance Criteria:**
- Given the inventory script and registry, when it runs on big-chungus, then every root or shared-key writer to `projects`, `share` or R2 `video` is listed with a disposition (migrated, scoped grant, read-only, service-own), none is `open` or unclassified, and the exit code is 0.
- Given big-chungus and the Mac, when the proof runs, then each has `artifacts` (`artifact-agent` key) and `artifacts-video` (reader token), and a real staged publish through `artifacts` succeeds from each.
- Given the service, when K and the R2 publish proof run, then its MinIO user, R2 writer token and purge token are each distinct from the agent credentials, root and the shared item, and a live video publish with the purge succeeds on them.
- Given the scoped alias, when `mc cp` targets `projects`, `share` or `artifact-private`, then AccessDenied; and the root-bypass result is recorded.
- Given each machine, when `publish.py --version` runs, then it lists both `LOCK_CONTRACTS`.
- Given `spec-5-4-before/`, then it holds the before state, with no secret values.

## Spec Change Log

## Review Triage Log

### 2026-12-05 — Review pass
- verdicts: 46 findings — high 0, medium 5, low 34, false 7, maybe-false 0
- findings:
  - `[medium]` `[defer]` (blind) Inventory gate passes while 5.5 prerequisites are outstanding: read-only entries still use root or the shared R2 item — real; the `needs` text records each one, but exit 0 does not block on them. Deferred to 5.5's lock design (frontmatter `deferred`).
  - `[low]` `[reject]` (blind) Classification is per file, so a new root write inside a registered file stays classified — real limit; the fix adds per-entry allowed-pattern lists (new parameters), and the registered client files lose their legacy paths in 5.5 anyway.
  - `[low]` `[reject]` (blind) Patterns miss `ARTIFACTS_LEGACY_MC_ALIAS`/`SHIP_BOARD_MC_ALIAS`, root writes to `artifact-private`/`artifact-staging`, variable-built aliases, other S3 clients — those new env names live only in already-registered files; only the service writes artifact-private; widening patterns is more scanner surface for a rare case.
  - `[low]` `[reject]` (blind) Files over 256 KiB, unreadable or binary are skipped silently; skip_dirs/extensions/system crontabs are narrow — rare for a writer script under ~; the fix adds report fields and branches.
  - `[false]` `[reject]` (blind) The artifact-agent policy lets every agent list `share`, breaking "no listing" — the README invariant is about the ANONYMOUS policy ("share itself stays GetObject-only anonymous"), which is unchanged; agents held root (which lists everything) before, and the backfill reader needs that listing to leave root in 5.5.
  - `[false]` `[reject]` (blind) Agents can plant bytes under another digest in `artifact-staging`; staged blobs never expire — the service re-hashes every staged blob against the declared sha256 and length (services/artifact-service/artifact_service/pipeline.py:1032, :1197); staging lifecycle is pre-existing, not this story.
  - `[low]` `[patch]` (blind) Mac setup `--help` prints the wrong line range — verified it printed past the header into `set -euo pipefail`; fixed to `sed -n '2,29p'` (ops/live/mac-artifact-client-setup.sh:39).
  - `[low]` `[reject]` (blind) `spec-5-4-before/` commits root service-account key IDs and has no restore doc; two proof runs per host committed — key IDs and alias names are identifiers, not secrets (no secret value in the snapshot); restore is `mc admin policy create` from the saved JSON, which 5.5 owns.
  - `[low]` `[reject]` (blind) Proof weak spots: step A's not-a-service-account check is tautological, X never cleans up if a deny turns into an allow, C uses the local date remotely, Mac's old `delo` alias not checked — each only matters on an already-failing run or across a midnight boundary; the Mac `delo` alias is 5.5's removal.
  - `[medium]` `[patch]` (blind) Nothing proves the `ship-board` user can put only its one prefix — added proof step B (ops/live/artifact-scoped-credentials-proof.py `step_ship_board`): put inside the board prefix with the script's Cache-Control is served 200 with its sha256, put beside it and into `share` refused (AccessDenied), delete refused, live board data.json 200, probe removed with root (404). Run: 39/39 checks ok.
  - `[low]` `[reject]` (blind) Cloudflare tokens have no creation/rotation record or expiry; the reader secret sits in mc config — step K reads back each token's policy and id; mc config is the same per-machine credential store root used before; a rotation runbook is documentation outside this story's ACs.
  - `[low]` `[patch]` (blind) html-artifact-delivery: unused `urllib.error`/`urllib.request` imports and a missing blank line before `## Exit codes` — verified both; removed the imports and restored the blank line (skillex all-skills 7118efe, pointer d474fc9).
  - `[low]` `[reject]` (blind) html-artifact-delivery plan still emits `delo/projects` targets, `--publish` shares exit 2, dead `--alias`/`--timeout` flags, dropped public-objects caveat, source-text test — the spec requires the plan mode unchanged; the caveat described the retired upload; the flags are kept so old command lines parse.
  - `[low]` `[reject]` (blind) `update-ship-board.sh` is unguarded: no installer for the alias, no missing-alias check, 5.5's lock breaks it — a missing alias makes `mc cp` fail under `set -e`; 5.5 removes root credentials, not this user's policy grant, so the script keeps working; alias installed on big-chungus (the only machine that runs it).
  - `[low]` `[reject]` (blind) Legacy rollback (`ARTIFACTS_VIA_SERVICE=0`) needs `delo`, which the Mac setup no longer installs; `ARTIFACTS_MC_ALIAS` no longer feeds the legacy path — intended by the spec matrix (legacy uses `ARTIFACTS_LEGACY_MC_ALIAS`); an existing `delo` alias is left in place until 5.5.
  - `[low]` `[reject]` (blind) New debt is not in deferred-work.md — the registry `needs` column is the tracking mechanism the inventory prints; the one gating item is deferred above.
  - `[low]` `[reject]` (blind) `test_a_publish_without_the_env_stages_through_artifacts` checks only `c[1:2]`; no direct tests of `mc_alias_credentials` timeouts — `c[1]` is the mc target position where an alias appears; the alias-order tests (ReadOnlyR2Credentials) cover the fall-through.
  - `[low]` `[reject]` (edge) `scan_one` opens a FIFO and blocks — a named pipe with a script extension (or extensionless under ~/.local/bin) in the scan roots is not met in practice; the fix adds a stat guard.
  - `[low]` `[reject]` (edge) Unreadable or oversized files are skipped silently — same as the blind skipped-files row.
  - `[low]` `[reject]` (edge) `crontab -l` failure reads as an empty crontab — rare on this machine; distinguishing it adds a sentinel and report field.
  - `[low]` `[reject]` (edge) skip_dirs by bare name (`env`, `target`) can hide writers — virtualenv/build-output conventions; anchoring needs a new matching mode.
  - `[low]` `[reject]` (edge) Per-file classification hides a new root path in a registered file — same as the blind per-file row.
  - `[low]` `[reject]` (edge) No patterns for root writes to artifact-private/artifact-staging or R2 via another alias — same as the blind pattern-coverage row.
  - `[low]` `[reject]` (edge) `load_registry` tracebacks on non-dict shapes / string globs — the registry is one committed file with a load test (`test_the_committed_registry_loads...`); guards add branches.
  - `[low]` `[reject]` (edge) `getpass.getuser()` can raise — only without a passwd entry and USER/LOGNAME, not met on agent machines.
  - `[low]` `[reject]` (edge) Step X leaves a probe object if a put unexpectedly succeeds — only on an already-failing proof, which the operator sees.
  - `[low]` `[reject]` (edge) `subprocess.TimeoutExpired` in `Machine.sh` aborts with no evidence file — a rerun is the remedy; wrapping adds branches.
  - `[low]` `[reject]` (edge) A `--tag` with `_`/`.` or great length makes an invalid spike bucket name — the default tag is digits and dashes; step R then fails visibly.
  - `[low]` `[reject]` (edge) Step R's `artifacts` refusal comes from the missing grant, not the Deny — true, but R's finding is the root bypass (recorded), which is what decides 5.5 locks through user policies; the check name does not claim the Deny caused the refusal.
  - `[low]` `[reject]` (edge) `json.loads` inside R's `finally` can mask the original error — mc `--json` lines are JSON; not met in practice.
  - `[false]` `[reject]` (edge) Mac setup overwrites a "different" alias without `--force-alias` — the "use --force-alias" message is printed only in the already-working case; a different or broken alias is meant to converge to the vault value, and the script prints "(different before)".
  - `[low]` `[patch]` (edge) `set_alias ... "$(op read ...)"`: a failed or empty read inside an argument substitution is not caught by `set -e` — verified; now assigned to a variable first with an empty check and `die` (ops/live/mac-artifact-client-setup.sh, both aliases). Proven with `--force-alias mac` (both aliases rewritten, exit 0) and the Mac proof (21/21).
  - `[low]` `[reject]` (edge) `alias_state` maps an ssh failure to "absent" — the following `set_alias` over the same ssh fails and `set -e` exits.
  - `[low]` `[reject]` (edge) `r2_credentials` drops a partial env silently; an empty op field gives a blank key — dropping a partial env is the tested design (no mixed identities); an empty vault field is not met.
  - `[false]` `[reject]` (edge) Callers of the deleted html-artifact-delivery helpers or the old `--publish` receipt break — grep of ~/code, ~/.agents and ~/.local/bin finds no importer or caller outside the skill itself.
  - `[low]` `[reject]` (edge) Step R could be read as proof that a bucket Deny stops scoped users — same claim as the step-R row above.
  - `[false]` `[reject]` (edge) `--force-alias`/"a re-run changes nothing" claim mismatch — same refutation as the different-alias row: the re-run with working aliases changes nothing.
  - `[medium]` `[patch]` (verification-gap) The ship-board scoped grant has no test, proof step or evidence — same root cause as the blind ship-board row; step B added and run (see above). The real script run is also recorded: 33GOD 8c1e7a6 (`g1.studio = running`, value unchanged), both board keys Last-Modified 2026-12-05 13:32:29 GMT, data.json 200.
  - `[medium]` `[defer]` (verification-gap) The inventory gate exits 0 while four dependents still need root or the shared R2 item — same root cause as the first blind row; deferred.
  - `[low]` `[reject]` (verification-gap) `test_the_module_no_longer_holds_any_upload_code` is a source-text assertion — the behavioral guard (`test_publish_calls_no_mc_through_the_real_cli`) exists; the text check is deliberately conservative.
  - `[low]` `[reject]` (verification-gap) `mac-artifact-client-setup.sh` has no automated test — shell provisioning is proven live (setup run with `--force-alias`, Mac proof 21/21).
  - `[low]` `[reject]` (verification-gap) `spec-5-4-before/` holds root-credential identities — same as the blind before-state row: identifiers, no secret values.
  - `[false]` `[reject]` (intent) Root is still present on both machines and the shared R2 item is untouched — the epic assigns root removal and shared-token revocation to story 5.5; 5.4 gates it.
  - `[medium]` `[defer]` (intent) The inventory's "none open" is partly a classification result: readers still on root are `read-only` — same root cause as the first blind row; deferred.
  - `[low]` `[reject]` (intent) The inventory scans only big-chungus, not the Mac — the Mac's skills are fast-forwarded from the same all-skills HEAD (proven by the --ssh run) and it has no other writer; a remote scan is new surface.
  - `[false]` `[reject]` (intent) Two evidence files are untracked and one tracked evidence file is modified — committed at finalize.

## Design Notes

- **Mac delivery path.** The epic names "the Bitwarden DeLoSecrets folder" for Macs. The evidence says otherwise:
  - The Mac's `bw` is unauthenticated and it has no `op`.
  - The only path that has ever delivered its alias is `mac-artifact-client-setup.sh` (`op` on big-chungus, piped over ssh stdin).
  - bw-bridge syncs Bitwarden → OpenBao only, and its doc says "machine-only secrets never need Bitwarden".
  So the existing path is the script, and no human step is owed.
- **Why the R2 read key goes in an mc alias.** The Mac has no `op`, so `video.py`'s `op read` fallback cannot run there. The mc config is already each machine's credential store for MinIO, so one delivery path covers both credentials.
- **Why no fallback to `delo`.** A silent fallback would keep root in use after 5.5 removes it, and it would hide a machine that was never provisioned. A missing alias already spools the command, which is safe and visible.
- **Ship board is a grant, not a command.** Its URL (`projects/33god/<uuid>/…`, the legacy layout) cannot be produced by the service, which writes date-scoped URLs. The 5.6 audit ignores legacy-layout locations.

## Verification

**Commands:**
- `cd ~/code/skillex/all-skills/artifacts/scripts && BLOODBANK_REPO=~/code/bloodbank-loop python3 -m pytest -q -p no:cacheprovider` -- expected: all pass
- `cd ~/code/skillex/all-skills/html-artifact-delivery && python3 -m pytest -q -p no:cacheprovider` -- expected: all pass
- `python3 -m pytest ops/live -q -p no:cacheprovider` -- expected: all pass
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass (unchanged)
- `mise run smoketest:schemas` -- expected: exit 0
- `python3 ops/live/artifact-writer-inventory.py` -- expected: exit 0, table printed
- `python3 ops/live/artifact-scoped-credentials-proof.py` and `--ssh mac` -- expected: exit 0, every check PASS
- `python3 ops/live/artifact-service-r2-publish-proof.py` -- expected: exit 0

## Auto Run Result

status: done (no operator action owed: every step was agent-doable through the MinIO root alias, the Cloudflare API, `op` into OpenBao and ssh to the Mac)

**Summary.** Every agent machine now publishes with a scoped credential, the service holds its own, and an inventory records every remaining writer. Belsky level: the asker is "big-chungus and the Mac still stage with root `delo`"; the level above is every artifact producer on every agent machine, plus the non-artifact writers that shared root (ship board).
- MinIO user `artifact-agent` (policy `artifact-agent-stage-read`): stage + read only. mc alias `artifacts` on big-chungus and the Mac; the client stages through it by default and never falls back to `delo`.
- R2 read-only token for agents (mc alias `artifacts-video`, item `3ntydxz0btynchuy8d55vcjovi`); `video.py` reads env, then the alias, then `op` for the reader item.
- The service's own R2 writer + Cache Purge tokens (item `he4o3os42dxug2wms35uz1cwrc`); the unit's env file no longer names the shared item, which stays untouched until 5.5 (DW-32 resolved).
- Ship board: MinIO user `ship-board`, `s3:PutObject` on its one prefix only, alias `ship-board`.
- `html-artifact-delivery --publish` retired (refuses before any mc call); `publish.py --version` lists both LOCK_CONTRACTS and the staging alias.
- Before state saved in `spec-5-4-before/` (policies, users, service-account ids, alias key names, token metadata; no secret values).

**Files changed**
- bloodbank-loop (2c492a2 + finalize commit): `ops/live/artifact-writer-inventory.{py,json}` + tests (the inventory gate); `ops/live/artifact-scoped-credentials-proof.py` (steps A V S X C, R, B, K); `ops/live/artifact-default-on-proof.py` (version regex accepts `; alias`); `ops/live/mac-artifact-client-setup.sh` (installs `artifacts`/`artifacts-video`, no longer `delo`); `ops/systemd/artifact-service/artifact-service.env.op` (service's own writer item); `services/artifact-service/{README.md,tests/test_main.py}`; `deferred-work.md` (DW-32 resolved); `spec-5-4-before/`; evidence under `ops/live/evidence/artifact-service-5-4/` and refreshed 2-5/3-3 evidence.
- skillex all-skills (2e30ce1, cf896a8, 7118efe; pointer d474fc9): `bus.py` (DEFAULT_MC_ALIAS `artifacts`, LOCK_CONTRACTS), `publish.py` (`ARTIFACTS_LEGACY_MC_ALIAS`, `--version`), `video.py` (read-only R2 credential order), tests, `html-artifact-delivery` (publish retired), SKILL docs.
- ~/docker (5fa8533): `minio/policies/{artifact-agent-stage-read,ship-board-rw}.json` + README rows.
- 33GOD (7f65a92): `update-ship-board.sh` writes with `${SHIP_BOARD_MC_ALIAS:-ship-board}`.

**Inventory (`python3 ops/live/artifact-writer-inventory.py`, exit 0):** PASS — 32 files with a hit, 0 unclassified, 0 open, 1 entry gone.

| entry | disposition | files |
|---|---|---|
| client-bus | migrated | 3 |
| client-publish | migrated (legacy path removed in 5.5) | 1 |
| client-video | migrated (legacy write client removed in 5.5) | 1 |
| client-backfill | read-only (needs `artifacts`/`artifacts-video` before root leaves) | 1 |
| ship-board | scoped-grant | 0 (script no longer names a root alias) |
| html-artifact-delivery | migrated | 1 |
| waybill-audit | read-only (default alias → `artifacts`) | 2 |
| holocene-artifacts-api | read-only (→ `artifacts` + reader item before shared token revoked) | 4 |
| parity-and-proofs | read-only | 6 |
| inventory-and-scoped-proof | read-only | 4 |
| service-credentials | service-own-credential | 1 |
| service-tests | read-only | 2 |
| capture-records | read-only | 6 |

**AccessDenied transcript (proof run 2026-12-05, local 39/39, mac 21/21):**
```
[ok] X local: `artifacts` put into projects is refused -- AccessDenied
[ok] X local: `artifacts` put into share is refused -- AccessDenied
[ok] X local: `artifacts` put into artifact-private is refused -- AccessDenied
[ok] X local: `artifacts-video` write is refused -- AccessDenied
[ok] X mac: (the same four checks) -- AccessDenied
[ok] B `ship-board` put outside the board prefix (sibling) is refused -- AccessDenied
[ok] B `ship-board` put outside the board prefix (share) is refused -- AccessDenied
[ok] B `ship-board` cannot delete -- AccessDenied
```

**Root-bypass result (step R):** a throwaway bucket with a Deny-all PutObject bucket policy: root put **allowed** (root bypasses a bucket Deny), `artifacts` put AccessDenied, bucket removed. So 5.5 must lock writes by removing root from agents and by user policies, never by bucket policy alone.

**Review findings:** 46 findings — high 0, medium 5, low 34, false 7.
- Patched (4 entries): ship-board proof step B (medium; blind + verification-gap); Mac setup `--help` range (low); Mac setup secret read assigned before `set_alias` with an empty check (low); html-artifact-delivery unused imports + blank line before `## Exit codes` (low). Applied by the orchestrator directly: the step-03 implementation subagent never returned its final report and could not be re-engaged reliably.
- Deferred (1 entry, medium): the inventory PASS does not block on the four read-only consumers that still use root or the shared R2 item; 5.5's lock must migrate them first or add a strict mode.
- Rejected: 30 low rows (rare or failure-path-only, and the fix adds guards or surface) and 7 false rows, each with its reason in the Review Triage Log.

**Follow-up review recommended:** false. Patched by verdict: high 0, medium 1, low 3. A first pass needs a patched high or two or more patched mediums.

**Verification**
- Client tests: 262 passed, 188 subtests. html-artifact-delivery: 125 passed, 1561 subtests. ops/live: 125 passed. artifact-service: 688 passed. `mise run smoketest:schemas`: exit 0. Inventory: exit 0.
- `artifact-scoped-credentials-proof.py`: local 39/39 (evidence `scoped-credentials-proof-local-20261205-092628.json`), `--ssh mac` 21/21 (`scoped-credentials-proof-mac-20261205-092714.json`).
- `artifact-service-r2-publish-proof.py` under `op run --env-file=ops/systemd/artifact-service/artifact-service.env.op`: PASS all checks on the service's own writer and purge tokens.
- `mac-artifact-client-setup.sh --force-alias mac`: exit 0, both aliases rewritten, then verified by the Mac proof.
- Ship board: real script run 33GOD 8c1e7a6 (value unchanged); both keys Last-Modified 2026-12-05 13:32:29 GMT; data.json 200.

**Residual risks**
- Root `delo` is still on big-chungus and the Mac, and the shared R2 token is still live; removing them is story 5.5, gated by the deferred item above.
- The inventory is a pattern scan of this machine: a writer that builds the alias from variables, or lives in a file over 256 KiB, would not be listed.
- Agent credentials can list `projects` and `share` (anonymous access is unchanged); this is a reduction from root, not an increase.
