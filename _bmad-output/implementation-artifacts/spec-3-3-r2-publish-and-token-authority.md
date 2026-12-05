---
title: 'Story 3.3: R2 publish and token authority'
type: 'feature'
created: '2026-12-04'
status: 'done'
baseline_revision: '214341856c6704647fbcaab09923defc26108c41'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-3-2-service-video-encode.md'
warnings: ['oversized']
deferred: []
---

<intent-contract>

## Intent

**Problem:** The service encodes video (3.2) but writes it only to a local-directory sink, so the live unit still answers `kind_not_served`; R2 upload, Cloudflare purge and token choice live only in skillex `video.py`, where two machines publishing one name can mint two tokens (two URLs for one name), and two project slugs sending one name write to one prefix without serializing (DW-24, DW-26).

**Approach:** Add an R2 `VideoSink` (content-hashed, sha256 in object metadata), a Cloudflare purge port and an anonymous-https video check in `adapters/`, give the pipeline token authority (ledger binding name→token, else the newest R2 page for the name, else the sent token; `url_changed` when it differs; every override recorded), key the r2-video ordering location on the name alone, and wire all of it into the live unit from `op://` refs resolved at unit start. Belsky level: the asker is "my clip lands on v.delo.sh"; the level above is every video producer (video.py 3.5, galleries 3.4, bb-emit, sidecars) getting one R2 writer where one name always has one URL.

## Boundaries & Constraints

**Always:**
- Service code stays stdlib-only; boto3 is imported lazily inside `adapters/r2_store.py` only; tests use fakes (no boto3, no network).
- R2 layout = legacy video.py: bucket `video`, keys `<token>/<name>` (page) and `<token>/<name>-<sha10>.<ext>` (media), no `video/` key prefix; public URL `<video_base>/<token>/<name>`. Every put sets `ContentType`, `CacheControl`, `ContentDisposition: inline` and `Metadata {"sha256": <hex>}`; files ≥ 64 MiB go multipart (TransferConfig 64 MiB / 64 MiB / concurrency 4).
- `VideoSink.put_file(key, path, content_type, cache_control, sha256)` (sha256 added); `VideoSink.find_token(name) -> str | None` (new: token of the page `<token>/<name>`, newest LastModified when several). R2 `sha256(key)` answers from `head_object` metadata (never reads bytes back); missing object -> None.
- Token resolution, read-only, before `accepted`: ledger binding for the name -> else `sink.find_token(name)` -> else the sent `video.token`. The resolved view (`dataclasses.replace`: `prefix`, `video["token"]`) drives `accepted`, duplicate check, `_check_token`, encode (page og/canonical URLs), fact and every reply. `idempotency_key` stays the command's own.
- Inside the location lock, bind with `INSERT OR IGNORE` and re-read: the bound token is final (it wins over the pre-lock resolution). When the final token != the sent token: reply `url_changed: true` on accepted/published/duplicate replies (only replies that carry the r2-video artifact; omitted otherwise) and record an override row (command_id, name, sent token, kept token, time) plus one INFO log line without paths.
- r2-video ordering location is `r2-video|<name>` (slug dropped, like share) — two slugs sending one name serialize on one head; `artifact_id` still derives from the wire location.
- Publish order: put each output (media first, page last), skipping a key whose sink sha256 already equals the output's -> sink verify (metadata sha) -> purge the page URL -> https check (page GET hashed and compared; media HEAD 200 with Content-Length == bytes) -> prune keys not in the new set -> purge the pruned URLs -> commit. Puts, verify, purge and check run inside `_heartbeat`.
- Purge is best effort: a page-purge failure is logged and the prune is skipped this time (old media stays until the next publish of the name); a pruned-URL purge failure is logged. Neither changes the reply. An https-check mismatch or error is transient (nak).
- Cloudflare purge: `POST https://api.cloudflare.com/client/v4/zones/<zone>/purge_cache`, `Authorization: Bearer`, body `{"files": [...]}`, ≤ 30 URLs per call, failure when the call raises or `success` is not true; empty list -> no call.
- Live wiring: video is served only when R2 (`ARTIFACT_SERVICE_R2_ACCESS_KEY`, `_SECRET_KEY`, `_ENDPOINT`) AND purge (`ARTIFACT_SERVICE_CF_PURGE_TOKEN`, `ARTIFACT_SERVICE_CF_ZONE_ID`) env are all set and storage is not fake; otherwise video stays unwired (`kind_not_served`) with one startup log line and page/file keep serving. A partial R2/purge set is that same unwired state with an error log — never exit 2.
- Credentials are `op://DeLoSecrets/yd5qvshbstx2kfn2gualwm2jwa/<field>` refs in `artifact-service.env.op` (fields `access_key_id`, `secret_access_key`, `endpoint`, `purge_token`, `zone_id`), resolved by the unit's `op run`. New settings: `video_base` (`ARTIFACT_SERVICE_VIDEO_BASE`, default `https://v.delo.sh`), `video_work_root` (`ARTIFACT_SERVICE_VIDEO_WORK`, default `<state dir>/video-work`).

**Never:**
- No gallery build (3.4), no skillex edits (3.5), no delete command (5.3); no schema/validator/fixture change (`url_changed` already exists in the 3.1 schema).
- No plaintext credential in any file; no secrets, absolute paths or presigned URLs in envelopes or logs.
- Never write `_bmad-output/implementation-artifacts/sprint-status.yaml`; do not edit `deferred-work.md`.
- No change to page/file/folder behavior or their tests' expectations.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| First publish | new name, minted token T | accepted + published at `<base>/T/<name>`; no `url_changed`; binding (name, T) recorded; purge called with the page URL | none |
| Name already in R2 | sink has `E/<name>` page, command sends T | accepted + published under E, `url_changed: true`, fact entry_url and files under E, override row (T→E) | none |
| Ledger binding wins | ledger binds name→B; R2 newest page is under E; command sends T | published under B, `url_changed: true` | none |
| Concurrent first publish | two commands, same new name, tokens T1 then T2 | first published under T1 (bound); second published under T1 with `url_changed: true`; one override row | none |
| Two slugs, one name | slug a then slug b, same name and token | same ordering location; second is not `token_conflict`; both publish to one URL; head serialization holds | none |
| Partial upload | put of the page fails after media were put | nak; redelivery publishes once, sink keys == outputs, media not re-put (sha matched), no stray object | nak backoff |
| Republish changed | same name, new source | new media put, page replaced, old media pruned after check, purge calls: [page] then [pruned URLs] | none |
| Page purge fails | purger raises on the page URL | published; prune skipped; old media kept; warning logged | best effort |
| Https check fails | page body hash != output sha, or media HEAD 404 | nak (transient) | backoff; exhaustion `failed` |
| Unwired | R2 or purge env missing / partial | video `rejected` `kind_not_served`; page/file served | startup log |

</intent-contract>

## Code Map

- `services/artifact-service/artifact_service/pipeline.py` -- `VideoSink` protocol L163-170 (add `sha256` arg to `put_file`, add `find_token`); `Ports` L212-223 (add `purger`, `video_check`, both optional); `_process_video` L553-601 (insert token resolution before `_announce` L563, bind inside the lock, use the resolved view everywhere after); `_video_reply` L603 / `_announce` L614 (pass `url_changed`); `_video_duplicate` L623 (already uses `view.prefix` — feed the resolved view); `_check_token` L651; `_video_publish` L706-730 (skip-identical put, purge, https check, conditional prune, purge pruned); `_heartbeat` L174.
- `services/artifact-service/artifact_service/contract.py` -- `CommandView` L215-245 (frozen; `prefix`, `video`); `from_envelope` L255-268 (r2-video `location = wire_location` -> `"r2-video|<name>"`, mirror the share branch at L262); `entry_url` L149; `_reply_artifact` L405; `build_reply` L425 (add keyword `url_changed: bool = False`, set `data["url_changed"] = True` only when true and an r2-video artifact is present).
- `services/artifact-service/artifact_service/ledger.py` -- schema L17-54, `_migrate` L160 pattern (`CREATE TABLE IF NOT EXISTS` for `video_token(name PK, token, basis, command_id, decided_at)` and `video_token_override(command_id PK, name, sent_token, kept_token, decided_at)`); add `video_token(name)`, `bind_video_token(name, token, basis, command_id, now) -> str`, `record_token_override(...)`, `token_overrides()`.
- `services/artifact-service/artifact_service/video.py` -- `LocalVideoSink` L854-905 (accept `sha256`, add `find_token` by walking `<root>/*/<name>` newest mtime); `Output` L200 (has `sha256`, `bytes`, `content_type`).
- `services/artifact-service/artifact_service/adapters/r2_store.py` (new) -- `make_r2_client(env) -> client | None` (None when all three R2 vars absent; `StorageConfigError` when partial; lazy boto3, `region_name="auto"`, s3v4, retries standard 5, checksum `when_required`), `R2VideoSink(client, bucket="video", transfer_config=None)`, `CloudflarePurge(zone_id, token, opener=urllib.request.urlopen)`, `purge_from_env(env) -> CloudflarePurge | None`. Template: `adapters/s3_store.py` (`_error_code` L170, `_MISSING_CODES` L53, `make_client` L180-217, `StorageConfigError` L56). Legacy reference: `~/code/skillex/all-skills/artifacts/scripts/video.py` `client` L370-383, `all_objects` L386, `find_token` L399, `put` L405-416, `purge` L499-518, `PAGE_KEY` L85.
- `services/artifact-service/artifact_service/adapters/https_verify.py` -- add `HttpsVideoCheck(opener, timeout)` with `check(url, sha256, size, full)`: full -> GET with `Cache-Control: no-cache` and hash; else HEAD -> 200 and Content-Length; raise on mismatch.
- `services/artifact-service/artifact_service/runtime.py` -- `Settings` L81-112 (`video_base`, `video_work_root`); `adapters/nats_bus.py` `Runtime.__init__` L163-180 and `run()` L202-210 (accept and pass `video`, `encoder`, `purger`, `video_check`; `Pipeline(..., video_base=settings.video_base)`).
- `services/artifact-service/artifact_service/__main__.py` -- `_run` L69-121: new `build_video_ports(settings, env, client_factory=make_r2_client)` returning the four ports or None (logs why); real `VideoEncoder(settings.video_work_root, runner=SubprocessRunner())`.
- `ops/systemd/artifact-service/artifact-service.env.op` -- add the five R2/CF refs + header note; unit file unchanged (ffmpeg/ffprobe in /usr/bin, heavy via the `~/.local/bin/heavy` fallback).
- `services/artifact-service/tests/conftest.py` -- `FakeVideoSink` L285-322 (store sha, `find_token`, optional put delay), `Rig(video=True)` L572+ (add `FakePurger`, `FakeVideoCheck`); `make_video_command` L491 (has `token`, `slug`, `name`).
- `services/artifact-service/tests/test_s3_store.py` `FakeS3` L64 / `FakeClientError` L52 -- template for `FakeR2`.
- `ops/live/artifact-service-video-encode-proof.py` -- template for the new live proof.

## Tasks & Acceptance

**Execution:**
- [x] `artifact_service/adapters/r2_store.py` -- R2 sink, purge, env factories -- the one R2 writer.
- [x] `artifact_service/adapters/https_verify.py` -- `HttpsVideoCheck` -- AD-10 anonymous verify for video.
- [x] `artifact_service/pipeline.py`, `contract.py`, `ledger.py`, `video.py` -- token authority, `url_changed`, name-keyed location, publish order, sink protocol -- AC1-4.
- [x] `artifact_service/runtime.py`, `adapters/nats_bus.py`, `__main__.py` -- settings and live wiring -- the unit serves video.
- [x] `ops/systemd/artifact-service/artifact-service.env.op` -- op refs -- AD-19.
- [x] `tests/conftest.py`, `tests/test_r2_store.py` (new), `tests/test_token_authority.py` (new), `tests/test_video.py`, `tests/test_main.py`, `tests/test_runtime.py` -- one test per I/O-matrix row, FakeR2 adapter tests (metadata, multipart config passed, sha from head, find_token newest, list pagination, env gating without importing boto3), purge batching/success/empty, https check, a slow-put heartbeat test (3.2 #19), settings/env wiring; update 3.2 tests only for the `put_file` signature and the new location key.
- [x] `ops/live/artifact-service-r2-publish-proof.py` (new) + `ops/live/evidence/artifact-service-3-3/` -- with real R2/purge/https check/encoder, a temp ledger and a recording bus, publish a 2 s lavfi clip as `artifact-service-3-3-proof` twice with two different minted tokens (second has a changed title): assert published both times, the second `url_changed` with the same URL as the first, R2 keys under the token == the second's outputs, the public page at `https://v.delo.sh/<token>/<name>` is text/html and its `<video src>` decodes end to end with `ffmpeg -f null`; write evidence JSON (no secrets).
- [x] `services/artifact-service/README.md` -- R2 sink, token authority, purge, settings/env, live proof.

**Acceptance Criteria:**
- Given a served video command, when it publishes, then R2 holds `<token>/<name>` and the hashed media with `x-amz-meta-sha256`, purge was called with the page URL, and the fact has host `r2-video` with `files` equal to the outputs.
- Given the unit env from `artifact-service.env.op`, when the service starts with all five R2/CF values, then `Pipeline` receives the video sink, encoder, purger and check; with any missing, video answers `kind_not_served` and page/file are unaffected.
- Given a redelivery after a partial upload, when it publishes, then the sink holds exactly the outputs and no media object is uploaded twice.
- Given the live proof, when it runs, then it exits 0 and the clip plays from `https://v.delo.sh/<token>/<name>` with the second publish reporting `url_changed`.

## Spec Change Log

## Review Triage Log

### 2026-12-05 — Epic 3 gate review (the story never had its own review pass)
- verdicts: findings against this story's code — high 0, medium 4, low 4
- findings:
  - `[medium]` `[patch]` A permanent `video_token` binding revived a URL after the name was deleted outside the service, and ignored `--new`. — Fixed: a binding whose prefix holds nothing is released under the location lock (`Ledger.release_stale_video_token`), the name is rebuilt under the token sent, and a finished encode for another token is never reused (commit 6ea1e70).
  - `[medium]` `[patch]` The token was part of the video idempotency key, so a rerun with a freshly minted token never answered `duplicate`. — Fixed without a wire change: the service judges duplicates by `CommandView.dedupe_key` (the key minus `video.token`), stored as the head key (6ea1e70).
  - `[medium]` `[patch]` `fact_by_key` joined the outbox on the command, so a second key landing on an existing fact id never found its fact. — Fixed: the head stores `head_fact_id` and `fact_by_key` follows the reply's `data.event_ids`; an index backs the lookup (DW-25 #8).
  - `[medium]` `[patch]` Stopping or restarting the unit orphaned ffmpeg running under `heavy` (a `systemd-run` scope outside the cgroup). — Fixed: `SubprocessRunner.kill_running` after a 90 s stop grace, and `recover()` sweeps encoder children left in the work dir.
  - `[low]` `[patch]` `logscrub` missed the R2 key pair and the Cloudflare purge token. — Fixed, with a test that fails when an adapter-read secret is not scrubbed.
  - `[low]` `[patch]` `artifact-service.env.op` named the R2 item "R2 video (artifact-service)"; the refs point at the shared item "Cloudflare R2 - video bucket (v.delo.sh)". — Comment fixed; the dedicated service credentials are story 5.4's (DW-32).
  - `[low]` `[patch]` The parity `command` leg fell back to the idempotency key for a published row with no outbox row, a false miss for a video. — Fixed: the leg reads the reply's `event_ids`.
  - `[low]` `[defer]` Two different names sending one explicit token at once. — DW-31.

## Design Notes

- One service process and a heavy lane of 1 serialize every video command, so the ledger binding is the atomic decision for a concurrent first publish; R2 page lookup covers names published by legacy video.py before the service existed. Binding happens before the encode so a resumed encode always rebuilds under the same token.
- The name-keyed ordering location is the physical address: under token authority one name has one URL, so the slug must not split its head (resolves DW-24/DW-26; this story does not edit `deferred-work.md`).
- A command whose sent token differs from the binding keeps its own `idempotency_key`; a later resend with the bound token is a new key and re-encodes once (accepted cost, already rejected as low in 3.2).
- Pruning only after a successful page purge is the 3.2 #10 deferral: no cached page ever points at deleted media.

## Verification

**Commands:**
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass.
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass except the known `test_hub_migration` copilot-path failure.
- `mise run smoketest:schemas` -- expected: exit 0.
- `op run --env-file=ops/systemd/artifact-service/artifact-service.env.op -- ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-r2-publish-proof.py` -- expected: exit 0, `PASS all checks`.

## Auto Run Result

Status: done

**Summary.** The service writes video to R2 (`adapters/r2_store.py`, sha256 in `x-amz-meta-sha256`), purges the Cloudflare edge (page first, then the prune), checks every mutable output over https and decides one URL per name (token authority, `url_changed`). The ordering location is `r2-video|<name>`. The unit serves video only when the five R2/Cloudflare refs resolve. Landed in 281e9ad; this story had no review of its own, so the epic 3 gate reviewed it and fixed the findings above (6ea1e70).

**Live.** 2026-12-05 on big-chungus, plain `video.py` (service default): a 2 s clip published to https://v.delo.sh (page 200 `text/html`, media 200 `video/mp4`, ranged read 206), the rerun answered `duplicate`, `--new` kept the URL and reported `requested_url`, delete then publish minted a new URL, and a two-clip gallery rendered. Evidence `ops/live/evidence/artifact-service-epic3-gate/video-live-proof.json`.

**Deferred.** DW-31 (same explicit token on two names at once) and DW-32 (service-owned R2 and purge credentials, story 5.4). DW-24 and DW-26 are resolved.
