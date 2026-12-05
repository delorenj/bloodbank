---
title: 'Story 4.1: Projector consumes project.artifact.published'
type: 'feature'
created: '2026-12-05'
status: 'in-progress'
baseline_revision: '142d4fe980bceac377d996ff6c77fafc8a079c1b'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md'
  - '{project-root}/docs/event-naming.md'
warnings: ['oversized']
deferred: []
---

<intent-contract>

## Intent

**Problem:** The DeLoDocs vault is fed only by the sidecar's `bloodbank.project.artifact.created` (bytes from the sidecar's local store). Artifacts published through artifact-service (the one door since epics 1-3) reach the vault only by accident, so the vault depends on the sidecar instead of the published fact (AD-16).

**Approach:** Teach `services/artifact-vault-projector` a second input: a new JetStream durable on `bloodbank.evt.project.artifact.published`. For `host: minio-projects` it fetches every manifest file by anonymous https GET, checks length and sha256 against the fact, and writes them under `<mapped project dir>/<YYYY-MM-DD>/<name>/<path>` with the existing mapping, hold, no-clobber and `-<sha8>` rules. Belsky level: the asker is "my publish shows up in the vault"; the level above is every artifact destination, so the fact-only fetch/verify/write path is the reference shape a later sink copies (AD-16), and it serves every producer basis, not only `artifact_service`.

## Boundaries & Constraints

**Always:**
- Fact-only: never call artifact-service, a producer or Candystore. Read bytes only by anonymous https GET (no credentials, no auth header).
- Full canonical validation (`core.validate.validate_envelope`) before any fetch or write; malformed facts are `malformed` deadletter holds exactly like the created input.
- Every file is length- and sha256-checked against the fact BEFORE anything of that fact is written; a read is bounded to the declared bytes (+1 to detect overrun).
- Date folder: `data.artifact.url_date`, else `data.origin.published_at` converted to the configured tz (default America/New_York).
- Mapping, `unmapped` / `missing-target` holds (and the resolver hand-off), no-clobber hard-link writes and deterministic `-<sha8>` suffixing apply unchanged. Unmapped projects hold, never drop. The sink never deletes or overwrites anything.
- Idempotency key is the fact `id` (uuid5) in the existing `projections` table; a crash mid-folder replays to the same paths (identical bytes -> `identical`).
- The created input keeps working unchanged; both inputs run in the one process and share one state DB and one VaultWriter.
- Stdlib-only for the new code (urllib); tests use an injected fake fetcher, no network.

**Never:**
- No pointer notes (story 4.2), no backfill or parity changes (story 4.3), no `minio-private` handling (epic 5).
- No secrets, tokens or share URLs in logs, holds detail or vault. No schema/contract changes.
- Do not stop or disable the old `artifact.created` durable (it retires in story 5.2).
- Never write `_bmad-output/implementation-artifacts/sprint-status.yaml`. In this loop clone never `git pull/rebase/reset/push` bloodbank (commit locally only); other repos commit and push normally.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Happy page | valid `minio-projects` fact (fixture shape: `index.html` + `assets/style.css`), slug mapped, dir exists | both files at `<mapped>/<url_date>/<name>/index.html` and `.../assets/style.css`, byte-identical; one projections row (`event_id` = fact id, `vault_path` = folder); result `projected` | none |
| Replay | same fact handled again (also after a crash with files already on disk and no row) | `duplicate` when row exists; with files present but no row: `identical` writes, one row, no extra files | none |
| Unmapped slug | slug not in mapping | `held` / `unmapped`, envelope preserved; mapping it later (`--hold-resolve-map`, resolver) projects it | ack (durable hold) |
| Missing project dir | mapped dir absent | `held` / `missing-target`; dir never created | ack |
| sha or length mismatch | fetched bytes differ from manifest for any file | nothing of that fact written; durable hold kind `fetch-mismatch` (listed by `--holds`, counted by `--status`) | ack (permanent) |
| Gone object | GET returns 403/404/410 | durable hold `fetch-mismatch`, nothing written | ack |
| Transient fetch failure | timeout, connection error, 5xx | result `error`, nothing written, no row | nak for redelivery |
| Conflicting file | `<name>/index.html` already exists with other bytes | existing file kept; new bytes at `index-<sha8>.html`; that actual path is what landed | none |
| Two inputs, file vs folder | a created-input file named `<name>` already sits in the date folder (or the folder `<name>` exists when the created input writes a file of that name) | the later writer takes the deterministic sibling (`<name>-<sha8>` folder using `manifest_sha256[:8]`, or `<title>-<sha8>` file); nothing is written twice or overwritten; no error loop | none |
| Pointer-only facts | host `r2-video` or `minio-share`, `bytes_total` > 64 MiB, or any file with `sha256: null` | result `deferred` (no fetch, no write, no row; pointer note is story 4.2) | ack |
| Unsafe path | a manifest path segment that is empty, `.`, hidden (`.x`) or fails the safe-name rule; or an artifact name that fails it | `malformed`-style deadletter hold (`kind: unsafe-path`), nothing written | ack |
| Foreign type | envelope type neither created nor published | `ignored` | ack |

</intent-contract>

## Code Map

- `services/artifact-vault-projector/main.py` -- the projector. Key anchors:
  - L115-116 `EVENTS_STREAM`, `PROJECTOR_SUBJECT` (created subject) -- add `PUBLISHED_SUBJECT = "bloodbank.evt.project.artifact.published"` and `PUBLISHED_TYPE = "bloodbank.project.artifact.published"`.
  - L118-151 `_SCHEMA` -- reuse `projections` (`revision` = 1 for published rows) and `holds` as-is; no migration.
  - L224 `event_date_folder` -- reuse for `published_at`.
  - L239 `safe_filename`, L156 `_SAFE_NAME_RE` -- reuse for each path segment / the artifact name (do NOT fall back to "artifact" for a published folder; unsafe = `unsafe-path` hold).
  - L258-473 `VaultWriter` -- `write()` handles one file with no-clobber and `-<sha8>`; `_ensure_dir_walk` mkdirs with O_NOFOLLOW. Today an existing DIRECTORY at a file's final name raises `MappingError` (L363-374 `_read_file_via_fd`), and an existing FILE at a dir component raises ENOTDIR -> both must become the deterministic-sibling outcome (symlinks stay refused).
  - L620-838 `Projector.__init__` / `handle` -- `handle` becomes a dispatcher on `type`: created -> existing logic (keep verbatim behavior), published -> new path. `reproject_iter` (L939) and `--hold-retry` (≈L1286) call `handle(envelope)` with stored envelopes, so published holds re-project through the same dispatcher. `held_slugs` uses `$.data.project.slug`, which the published fact also has.
  - L1015-1206 `Runtime` -- `connect()` creates one pull sub on `PROJECTOR_SUBJECT`; `_handle` acks/naks by result kind and rejects any subject/type other than created (L1152); `run()` fetches from `self._sub`. Needs N subscriptions.
  - L1214-1347 `amain` -- env wiring, `--status` (exit 1 on any unresolved hold), `--plan` rules list; L1349 `main` argparse description.
- `services/artifact-service/artifact_service/contract.py:155` `entry_url` -- reference for the public URL: `<public_base>/projects/` + per-segment `urllib.parse.quote` of `slug/url_date/name/<path>`. Mirror it; do not import artifact_service.
- `services/artifact-service/artifact_service/adapters/https_verify.py` -- reference for an anonymous bounded https GET + sha check.
- `services/agent-hooks/tests/fixtures/project.artifact.published.service.json` -- canonical valid published fact (validates with `validate_envelope`); `...published.video.json`, `...published.sample.json` for other hosts/bases.
- `schemas/bloodbank/project/artifact.published.json` -- fact shape: `data.artifact.{artifact_id,name,title,kind,host,url_date,entry_url,files[{path,sha256|null,etag,bytes,media_type}],file_count,bytes_total,manifest_sha256}`, `data.origin.published_at`.
- `services/artifact-sidecar/test_sidecar.py:1537` `ProjectorTests`, `:2172` `FakeMsg` -- existing projector tests (must stay green) and the fake-message pattern to copy.
- `ops/systemd/artifact-vault-projector/artifact-vault-projector.service` -- unit template (installed copy runs from `~/code/33GOD/bloodbank`; `ops/systemd/redeploy-landed.py` restarts it when the epic lands).
- `~/code/skillex/all-skills/artifact-service/SKILL.md` (construction status table, "4 vault sink" row) and `~/code/33GOD/33god-platform/components/artifact-service.yaml` -- DoD doc updates.
- Live config: mapping `~/.config/bloodbank/artifact-vault-mapping.json` (`bb` -> `Projects/Bloodbank`), vault root `~/code/DeLoDocs`, state DB `~/.local/state/artifact-vault-projector/state.sqlite3`.

## Tasks & Acceptance

**Execution:**
- `services/artifact-vault-projector/main.py` -- add the published input: constants; a `Fetcher` seam (`fetch(url, max_bytes) -> bytes`, raising `FetchError(permanent: bool)`; default urllib implementation, anonymous, timeout `ARTIFACT_VAULT_FETCH_TIMEOUT_S` default 30, base `ARTIFACT_VAULT_PROJECTS_BASE_URL` default `https://s3.delo.sh/projects`); split published handling into a quick sync prepare (dedupe, validate, pointer-only/defer, mapping/holds, path safety, target folder), a fetch phase that touches no state, and a sync commit (write all files, then record one row); `handle()` composes all three for sync callers; VaultWriter dir/file conflict -> deterministic sibling; Runtime holds one pull sub per enabled input (`ARTIFACT_VAULT_INPUTS`, default `created,published`; published durable `ARTIFACT_VAULT_PUBLISHED_DURABLE` default `bloodbank-artifact-vault-published`, DeliverPolicy NEW unless `ARTIFACT_VAULT_BACKFILL=1`, ack_wait 300), runs the fetch phase via `asyncio.to_thread`, accepts the matching subject/type pairs, and `--once` exits only when every sub is idle; update module docstring, `--plan` rules and argparse description.
- `services/artifact-vault-projector/test_published.py` -- new tests (pytest-runnable, fake fetcher, tmp vault) covering every matrix row, the URL builder against the fixture's `entry_url`, `url_date` vs `published_at` (America/New_York day rollover), held-then-mapped re-projection, and Runtime routing with fake msgs (published msg acked on projected/held/deferred, nak on transient error; created msg still routed to the old path).
- `.bmad-loop/policy.toml` -- add a `[verify]` command running `cd services/artifact-vault-projector && /home/delorenj/.local/share/mise/installs/python/3.14.4/bin/python3.14 -m pytest -q -p no:cacheprovider .` so these tests gate the loop.
- `ops/systemd/artifact-vault-projector/artifact-vault-projector.service` -- document the two inputs and new env knobs (commented defaults); no behavioral change needed.
- `~/code/skillex/all-skills/artifact-service/SKILL.md` and `~/code/33GOD/33god-platform/components/artifact-service.yaml` -- record 4.1 status (vault sink consumes the fact for `minio-projects`; notes pending 4.2). Commit and push those repos (`git -C <repo> commit -- <paths>`; bump the skillex gitlink in its parent if that is the existing practice).
- Live proof -- from this clone, with the production mapping, vault root and state DB and `ARTIFACT_VAULT_INPUTS=published`, run `main.py --once` (creates the durable), publish a small page through the service with `publish.py` under a mapped project, run `main.py --once` again, and paste the commands, output and the resulting vault folder listing (+ sha256 of a file vs the fact) into this spec under the Auto Run Result. Evidence files go under `ops/live/evidence/artifact-service-4-1/`.

**Acceptance Criteria:**
- Given the projector is running with default env, when a `project.artifact.published` fact for a mapped `minio-projects` artifact arrives, then its files appear byte-identical under `<mapped Projects/<Name>>/<url_date>/<name>/` and `--status` counts the projection.
- Given the old `artifact.created` durable is consuming in the same process, when both inputs deliver, then each keeps working and no vault path is written twice or overwritten.
- Given a real publish through artifact-service, when the clone's projector drains the published durable, then the folder exists in the DeLoDocs vault (live proof captured).

## Spec Change Log

## Review Triage Log

## Design Notes

Why prepare/fetch/commit: the repo bans sync I/O in event handlers and the state DB connection is single-thread; fetching in a worker thread while every sqlite access stays on the loop thread satisfies both. A folder is all-or-nothing at the verify step (every file fetched and checked before the first write); a crash during the write step is safe because each file write is idempotent.

Why `deferred` (ack, no row) for pointer-only facts: 4.2 adds the note on the same branch, and 4.3's backfill re-projects every fact without a row, so nothing is lost; a hold would turn `--status` red for every video.

Why `fetch-mismatch` is a hold, not a nak: a location republished with other bytes, or deleted, never matches again; retrying only burns `max_deliver` and hides the gap. The hold keeps the envelope for a later `--hold-retry` style replay.

## Verification

**Commands:**
- `cd services/artifact-vault-projector && /home/delorenj/.local/share/mise/installs/python/3.14.4/bin/python3.14 -m pytest -q -p no:cacheprovider .` -- expected: all pass (existing 32 + new)
- `cd services/artifact-sidecar && /home/delorenj/.local/share/mise/installs/python/3.14.4/bin/python3.14 -m pytest test_sidecar.py -q -p no:cacheprovider` -- expected: all pass (projector created-path unchanged)
- `mise run smoketest:schemas` -- expected: exit 0
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider --deselect tests/test_hub_migration.py::test_cli_discovery_works_with_user_service_path` -- expected: pass
- `python3 -m unittest discover -s ops/live -p 'test_artifact_parity.py'` -- expected: pass

**Manual checks:**
- Live proof transcript present in this file; the vault folder listing shows the published files under the mapped project and date.

## Auto Run Result

**Status:** implemented; all verification commands green; live proof captured (evidence files under `ops/live/evidence/artifact-service-4-1/`).

### What changed

- `services/artifact-vault-projector/main.py`: second input on `bloodbank.evt.project.artifact.published` (durable `bloodbank-artifact-vault-published`, DeliverPolicy NEW unless `ARTIFACT_VAULT_BACKFILL=1`, ack_wait 300). `Projector.handle()` is now a dispatcher; published facts go prepare (sync: dedupe, canonical validation, pointer-only `deferred`, mapping and `missing-target` holds, `unsafe-path` deadletter, plan) -> fetch (worker thread, no state: anonymous bounded GET through the `Fetcher` seam, length + sha256 against the fact for EVERY file before any write) -> commit (sync: all writes, then one `projections` row keyed by the fact id, `vault_path` = the folder). Sha/length mismatch or 403/404/410 -> durable `fetch-mismatch` hold; timeout/5xx -> `error` (nak). `VaultWriter` file/folder clashes between the two inputs resolve to the deterministic `-<sha8>` sibling instead of an error (symlinks still refused). `Runtime` holds one pull sub per input (`ARTIFACT_VAULT_INPUTS`), one pump task each, `--once` exits when every input is idle. `--hold-retry` also re-fetches `fetch-mismatch` holds; Runtime re-projection of held published facts fetches off the loop thread.
- `services/artifact-vault-projector/test_published.py`: 41 tests (every matrix row, URL builder vs the fixture's `entry_url`, `url_date` vs `published_at` NY rollover, held-then-mapped, runtime routing with fake msgs, real `UrllibFetcher` against a loopback server).
- `.bmad-loop/policy.toml`: the projector pytest command joins `[verify]`.
- `ops/systemd/artifact-vault-projector/artifact-vault-projector.service`: two inputs and new env knobs documented (comments only).
- Docs: `~/code/skillex/all-skills/artifact-service/SKILL.md` (pushed to delorenj/skills, commit 946e334) and `~/code/33GOD/33god-platform/components/artifact-service.yaml` (pushed, c8d9d88 rebased). The skillex gitlink bump is NOT committed: skillex's lefthook pre-commit fails to stash around other dirty files there; not bypassed.

### Verification

- projector `pytest`: 73 passed (32 existing + 41 new); sidecar `test_sidecar.py`: 184 passed; `mise run smoketest:schemas`: pass; agent-hooks tests: 505 passed, 1 deselected; `test_artifact_parity.py`: 49 OK; `test_redeploy_landed.py`: OK.
- Live proof (production mapping, vault root `~/code/DeLoDocs`, production state DB, `ARTIFACT_VAULT_INPUTS=published`, `ARTIFACT_VAULT_RESOLVE=off` so the proof run could not touch the 63 pre-existing unmapped holds):

```
$ ARTIFACT_VAULT_INPUTS=published ARTIFACT_VAULT_RESOLVE=off python3 services/artifact-vault-projector/main.py --once   # creates the durable (DeliverPolicy.NEW)
2026-12-05 02:23:36,221 [artifact-vault-projector] INFO connecting nats://127.0.0.1:4222 inputs=published created=bloodbank-artifact-vault-projector@bloodbank.evt.project.artifact.created published=bloodbank-artifact-vault-published@bloodba
2026-12-05 02:23:36,226 [artifact-vault-projector] INFO subscribed; projecting
rc=0
```

```
$ publish.py /tmp/proof41 --name vault-sink-proof-4-1 --project bb
{
  "project": "bb",
  "project_source": "--project",
  "date": "2026-12-05",
  "name": "vault-sink-proof-4-1",
  "files": 2,
  "entry_url": "https://s3.delo.sh/projects/bb/2026-12-05/vault-sink-proof-4-1/index.html",
  "verified": 2,
  "ok": true,
  "state": "published",
  "command_id": "7dc07c54-8407-497c-9c3d-85b1ac8431c3",
  "idempotency_key": "da1967d2-26f6-58f5-b443-959073ec4b2a",
  "event_ids": [
    "da1967d2-26f6-58f5-b443-959073ec4b2a"
  ],
  "date_index_url": "https://s3.delo.sh/projects/bb/2026-12-05/index-<hub-token>.html",
  "project_index_url": "https://s3.delo.sh/projects/bb/index-<hub-token>.html"
}
https://s3.delo.sh/projects/bb/2026-12-05/vault-sink-proof-4-1/index.html
rc=0
```

```
$ ARTIFACT_VAULT_INPUTS=published ARTIFACT_VAULT_RESOLVE=off python3 services/artifact-vault-projector/main.py --once
2026-12-05 02:23:49,578 [artifact-vault-projector] INFO connecting nats://127.0.0.1:4222 inputs=published created=bloodbank-artifact-vault-projector@bloodbank.evt.project.artifact.created published=bloodbank-artifact-vault-published@bloodba
2026-12-05 02:23:49,579 [artifact-vault-projector] INFO subscribed; projecting
2026-12-05 02:23:49,646 [artifact-vault-projector] INFO projection kind=projected :: written: 2 files at Projects/Bloodbank/2026-12-05/vault-sink-proof-4-1 (2 written)
rc=0
```

```
$ find /home/delorenj/code/DeLoDocs/Projects/Bloodbank/2026-12-05/vault-sink-proof-4-1 -type f | sort
./assets/style.css
./index.html

$ sha256sum (vault) vs sha256 in the published fact (Candystore-free: from the projections row + the bytes the fact names)
f6a586fbe7ec04962f384e1c99a9ce60efb8068abe4118f3527774490b04e013  index.html
ba789a2cc83d9609ed2e428e4bbe36241f4e256750dd7cf4f29534744d9ebf78  assets/style.css
--- anonymous https GET of the same objects:
index.html f6a586fbe7ec04962f384e1c99a9ce60efb8068abe4118f3527774490b04e013  -
assets/style.css ba789a2cc83d9609ed2e428e4bbe36241f4e256750dd7cf4f29534744d9ebf78  -

$ sqlite3 state projections row
('da1967d2-26f6-58f5-b443-959073ec4b2a', '3f38af49-fe36-547a-9c60-74bc4f81aceb', 1, 'bb', '/home/delorenj/code/DeLoDocs/Projects/Bloodbank/2026-12-05/vault-sink-proof-4-1')

$ main.py --status (projections for bb; exit 1 is the pre-existing 63 unmapped holds)
```

```
$ the fact itself, read back from JetStream (BLOODBANK_EVENTS, last msg on bloodbank.evt.project.artifact.published for this id) and compared with the vault files
fact id da1967d2-26f6-58f5-b443-959073ec4b2a host minio-projects url_date 2026-12-05 origin.basis artifact_service stream seq 14446541
assets/style.css   fact sha256 ba789a2cc83d9609ed2e428e4bbe36241f4e256750dd7cf4f29534744d9ebf78  bytes 29  | vault sha256 ba789a2cc83d9609ed2e428e4bbe36241f4e256750dd7cf4f29534744d9ebf78 bytes 29 | match=True
index.html         fact sha256 f6a586fbe7ec04962f384e1c99a9ce60efb8068abe4118f3527774490b04e013  bytes 153  | vault sha256 f6a586fbe7ec04962f384e1c99a9ce60efb8068abe4118f3527774490b04e013 bytes 153 | match=True

$ main.py --status (exit 1 = the 63 pre-existing unmapped holds, unrelated)
    "bb": "Projects/Bloodbank",
    "bb": 104,
  "unresolved_holds": 63,
  "unresolved_hold_kinds": [
```

- Proof read: a real publish through artifact-service (`state: published`, fact `da1967d2-...`, `origin.basis artifact_service`) appeared in the vault at `Projects/Bloodbank/2026-12-05/vault-sink-proof-4-1/` within about 1 s of the drain, both files byte-identical (sha256 and length equal to the fact and to the anonymous https GET), one `projections` row (`event_id` = fact id).

### Risk and follow-ups

- The production projector service still runs the old code from `~/code/33GOD/bloodbank`; the published input goes live there only when this lands and `ops/systemd/redeploy-landed.py` restarts the unit. The `bloodbank-artifact-vault-published` durable already exists (created by the proof run, NEW policy) and was drained of the one proof fact only, so after the restart the service picks up from there; facts published between now and the restart are delivered then.
- The proof artifact `vault-sink-proof-4-1` stays published (two tiny files) and in the vault.
- Date folder fallback to `origin.published_at` is unreachable for `minio-projects` (contract requires `url_date`); it exists for pointer-only hosts in story 4.2 and is unit-tested directly.
- Manifest path segments must pass `_SAFE_NAME_RE` (spec), so a published folder holding `_next/...` or non-ASCII file names is an `unsafe-path` deadletter rather than projected. That is by spec but will bite real site folders; worth a decision before 4.3's backfill.
- The sibling-folder rule for in-fact directory/file clashes uses the manifest sha8 at any depth under the artifact folder.
