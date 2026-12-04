# Epic 2 Context: Claim check and default-on publish.py

<!-- Generated from planning artifacts. Regenerate with compile-epic-context if planning docs change. -->

## Goal

Let an artifact of any size (folders, binaries, shared links) flow through the `bloodbank.project.artifact.create` command by staged content-addressed refs, and make `publish.py` use the service by default, so the legacy direct-to-storage path stops being the normal route while every scripted publisher keeps working. Built for every producer, not one caller: any client can stage a blob and send refs, and every script that shells `publish.py` is proven compatible before the flag flips. Rollback: `ARTIFACTS_VIA_SERVICE=0`.

## Stories

- Story 2.1: Staging bucket and ref reads
- Story 2.2: Client staging and spool
- Story 2.3: Share through the service
- Story 2.4: Caller compatibility sweep
- Story 2.5: Default on

## Requirements & Constraints

- A serialized command is at most 512 KiB (base64 growth counted). Larger files travel as `ref` (`"sha256:<hex>"`, must equal the file's sha256); each file has exactly one of inline or ref. The service re-hashes every byte it reads and rejects a mismatch.
- Staging bucket `artifact-staging`: private (anonymous access returns 403), key `sha256/<hex>`, unversioned, ILM expiry 10 days. The service never deletes staged blobs; ILM is the only reaper. Staged blobs are never artifacts or public.
- Error semantics: `digest_mismatch` is `rejected` (permanent); a missing or vanished blob (`staged_blob_missing`) is `failed` with `retryable: true` and nothing partially published. `failed` is not sticky, so a resend after re-staging re-runs the pipeline.
- Client spool is the delivery guarantee: it holds the command plus blob copies (mode 0600) until a terminal reply, and every resend re-runs the staging step first. Client skips a PUT only when HEAD shows the blob was staged under 24 h ago. Staging unreachable gives `pending` (ok:true, exit 0) with the URL. Spool disk use is capped with a clear error.
- Share: `--share` means audience `external`, host `minio-share`. The share token appears only in `command.data.artifact.share_token` and the client's 0600 spool file; replies, facts, ledger, location rows, dead-letter rows, metrics and journald hold only `share_token_sha256`, and the client prints the URL from the token it holds. `--share-token` is honored. Same bytes under a new token is a new artifact; same token and bytes is `duplicate`. A share URL anywhere in a reply or fact is refused by the validator.
- Content policy (credential filenames, private-key material, share internal-link lint with `options.allow_link`) lives only in the service; clients carry no copy. Internal links in shared content are `rejected` (`internal_link`); external video is `rejected`.
- Receipt keeps `ok`, `entry_url` (URL as last stdout line) and adds `state` and `command_id`; `ok` true for published/duplicate/pending; exit 1 only on rejected/failed or a local error. Clients are stdlib-only python and run on macOS system python. Staging on the Mac uses the existing `delo` mc alias until story 5.4.
- Default-on: flag default 1 for `publish.py`, `ARTIFACTS_VIA_SERVICE=0` still selects legacy, `publish.py --version` prints the client contract version. The 24-hour zero-findings soak is an owner/Candybar gate, not a story.
- No secrets, absolute paths, presigned URLs or share URLs in any envelope, log or metric; credentials are `op://DeLoSecrets/...` refs.

## Technical Decisions

- Service code: `services/artifact-service/artifact_service/` (`pipeline.py`, `policy.py`, `adapters/s3_store.py`); runtime imports (nats-py, boto3) only under `adapters/`. Tests run as `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` with fakes and no nats-py/boto3. Client tests in `~/code/skillex/all-skills/artifacts/scripts` are also a `[verify]` gate.
- Pipeline order: validate, ledger, location head, materialize and re-hash (inline or staged), policy, write, anonymous https verify, prune, hubs, one sqlite transaction (ledger plus outbox), reply, ack, outbox fact. Mixed inline and ref files in one command materialize into one artifact.
- Idempotency key is `uuid5(ns, "<host>|<slug>|<url_date>|<name>[|<share_token_sha256>]|<manifest_sha256>")`; the share-token refinement applies to both key and fact id. Contract: one schema file `schemas/bloodbank/project/artifact.create.json` with `$defs.command_data` / `reply_data`; all levels `additionalProperties: false`. Check names with `bb contract`, `bb emit --check`; contract changes must pass `mise run smoketest:schemas`.
- Client files: `~/code/skillex/all-skills/artifacts/scripts/{publish.py,bus.py}` (skillex repo, commit and push there). Client flow: build command, spool, stage refs, subscribe to reply subject (keep only reply whose `causationid` equals `command_id`), publish with `Nats-Msg-Id = command_id`, wait for terminal reply, receipt. Spool resends on backoff `min(10 min x 2^sends, 24 h)`; `bus.py --replay` ignores backoff; `bus.py --pending` lists spooled commands with URLs and ages.
- Service credential: reads staging, writes `projects` only; least-privilege policy JSON recorded (reference under `~/docker/stacks/persistence/minio/policies/`); bucket and ILM created via `mc`, read back with `mc ilm rule ls`.
- Retention as built: `BLOODBANK_COMMANDS.max_age` stayed at 1d (three hermes-gateway durables lack staleness guards), so the spool alone carries a command past one day of outage; staging at 10d outlasts it. Resend-after-window must re-stage before publishing.

## Cross-Story Dependencies

- 2.1 (service reads refs) is required before 2.2's live proof; 2.2 (client staging) needs 2.1's bucket; 2.3 builds on the policy and pipeline from epic 1 and the client; 2.4 needs 2.2 and 2.3 done so receipts are final; 2.5 flips the default only after 2.4 proves all callers.
- 2.4 touches other repos, each committed and pushed by the story itself (`git -C <repo> commit -- <paths>`, `git unpushed` clean): `33god-platform/scripts/atlas.py` and `atlas-drift.sh`, `factory-forge.sh`, `waybill/waybill/publish.py`, skillex `asks-ledger/scripts/asks.py`, `holocene apps/api/src/reviews.ts`, `tolt/tools/owner-desk/build.mjs`, `green-in-between native/tools/qa/match_live.py` and `android_novice.py`. Any caller treating non-`published` as failure must accept `duplicate` and `pending`.
- 2.5 wires the parity `command` leg (`ops/live/artifact-parity.py`, built in epic 1) into the Candybar run with `--alert`, and updates each Mac's skillex copy.
- Live proofs run from the shared checkout `~/code/33GOD/bloodbank` after push and `git pull --rebase --autostash`; stories that mutate shared infrastructure (MinIO bucket/ILM/policy) save the "before" state next to the story file first. Update the `artifact-service` skill and Atlas record (`33god-platform/components/artifact-service.yaml`) when behavior or status changes.
- Later epics depend on this one: epic 3 (video/gallery) reuses staging refs; epic 4 consumes the fact; epic 5 scopes credentials (replacing the `delo` alias) and removes the legacy path.
