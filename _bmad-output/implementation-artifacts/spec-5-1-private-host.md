---
title: 'Story 5.1: Private host'
type: 'feature'
created: '2026-12-05'
baseline_revision: 'f8cbcf04324252365c14cfe3ccd4e6e2205b7323'
status: 'done'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-5-context.md'
  - '{project-root}/docs/event-naming.md'
warnings: ['oversized']
deferred: []
---

<intent-contract>

## Intent

**Problem:** Every artifact the service stores lands in an anonymous-GET bucket (`projects`, `share`) or public R2, so the sidecar's captures (BMAD docs, notes; story 5.2) have no home that is not world-readable. The contract refuses `audience: private` ("refused until story 5.1 ships").

**Approach:** Add audience `private` (page/file/folder) to `bloodbank.project.artifact.create`, deriving host `minio-private` → bucket `artifact-private` (no anonymous access). The service stores there, verifies with an authenticated GET, writes no hubs, and replies/emits a fact with no URL. The vault projector fetches `minio-private` with its own read-only credential and writes a URL-less pointer note. Belsky level: the asker is the sidecar; the level is *every command producer* — any producer that sends `audience: private` gets a private, vaulted, URL-less artifact with no further service change.

## Boundaries & Constraints

**Always:**
- Host is derived, never sent: `private` → `minio-private`. Kinds page/file/folder only; private + video/gallery is refused by validator AND schema.
- A private command carries neither `url_date` nor `share_token`. Location key = `project_artifact_location("minio-private", slug, None, name, None)` = `minio-private|<slug>||<name>`; storage prefix `<slug>/<name>/` in bucket `artifact-private`. Same slug+name re-published = supersede of one location (like r2-video), not a per-day copy.
- Reply artifact and published fact for `minio-private`: no `entry_url`, no `url_date`, no `share_token_sha256`; reply never carries `indexes`. Validator (`core/validate.py`) and JSON schemas agree on every rule (both-fail tests).
- Service verify for `minio-private` uses the service's own S3 credential (authenticated `get_object` + sha256); missing key → `None`; other errors raise (transient). The anonymous `HttpsVerifier` is never asked about `minio-private`.
- No hubs for private (the existing `view.host != "minio-projects"` gate in `pipeline._rewrite_hubs` stays). `options.index` is accepted and ignored for private, exactly as for share.
- Projector: `minio-private` is fetchable (subject to the 64 MiB / null-sha rules), fetched from `artifact-private/<slug>/<name>/<path>` with the projector's OWN read-only credential (`ARTIFACT_VAULT_PRIVATE_S3_ACCESS_KEY` / `_SECRET_KEY` / `_ENDPOINT`, from a new `op://DeLoSecrets/<uuid>/...` env file). `PUBLIC_HOSTS` is NOT extended; the note has no URL field and its link line says the host is private. Missing credential or AccessDenied → transient (retry/hold-retry), NoSuchKey → permanent.
- Infra changes save "before" state first and land as committed evidence + policy files (precedent: story 2.1).
- Secrets only as `op://DeLoSecrets/<item-uuid>/<field>` refs; `op` is op-router, never `/usr/bin/op`. No secret value in any file, log or evidence.

**Never:**
- No change to `PROJECT_AUDIENCES` (activity-report audiences) or to `minio-projects`/`minio-share`/`r2-video` behaviour.
- No publish.py / skillex client change and no sidecar change (story 5.2 is the private producer).
- Never reuse the `artifact-service` credential for the projector; never give `artifact-private` any anonymous grant.
- Do not `git pull/rebase/reset/push` this repo (bmad-loop mode); other repos touched (DeLoContainers `~/docker`) commit and push normally. Never write `sprint-status.yaml`.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Private page | `audience: private`, kind page, no url_date/share_token | stored at `artifact-private/<slug>/<name>/…`, authenticated verify, reply `published` host `minio-private` with no URL fields, fact same, no hub write | — |
| Private + url_date / share_token | either field present | `rejected` (contract) | validator + schema both refuse |
| Private + video/gallery | kind video or gallery | `rejected` | both refuse; message names `private` |
| Private reply/fact with entry_url, url_date, share_token_sha256 or indexes | hand-built envelope | invalid | both refuse |
| Republish same bytes | same slug/name/content | `duplicate` (head re-verified via authenticated GET) | — |
| Republish other bytes | same slug/name | `published`, supersedes, stale objects pruned under `<slug>/<name>/` | — |
| Projector, credential present | private fact ≤64 MiB | files fetched with own credential, sha-checked, vault copy + URL-less note | NoSuchKey → permanent fetch-mismatch hold |
| Projector, credential absent / AccessDenied | private fact | nothing written; transient error (redelivery, then retry-exhausted hold) | logged without secrets |
| Anonymous GET | `https://s3.delo.sh/artifact-private/<key>` | HTTP 403 | — |

</intent-contract>

## Code Map

- `services/agent-hooks/core/validate.py` -- the contract. `PROJECT_ARTIFACT_PUBLISHED_HOSTS` (l.393) add host; fact host rules (l.676-712: `url_date iff minio-projects` already forces it absent; the final `else` requires entry_url → add a `minio-private` branch forbidding entry_url + share_token_sha256); `project_artifact_location` (l.527, no change); `PROJECT_ARTIFACT_CREATE_AUDIENCE_HOSTS` (l.927) add `private`; `_CREATE_DEFERRED_AUDIENCES` (l.940) empty it and reword `_create_deferred` (l.1024) so it no longer hard-codes "internal/external"; "host is derived" message (l.1193); kind refusal `_CREATE_EXTERNAL_REFUSED_KINDS` (l.1211) extend to private; audience if-chain (l.1249-1266) add a `private` branch before the external `else` (both url_date and share_token forbidden); `_create_reply_artifact` (l.1494-1580) host whitelist l.1508 + private branch (no entry_url/url_date/share_token_sha256, kind page/file/folder), turn the trailing `else` into `elif host == "minio-share"`; reply `indexes` (l.1660) already minio-projects-only.
- `schemas/bloodbank/project/artifact.create.json` -- audience enum (~l.265) + descriptions (l.5, l.270); command `allOf` add `if audience==private` block (no url_date, no share_token; block 3 already keeps video/gallery internal); `$defs.reply_artifact.host` enum (l.758-762) + an if/then forbidding entry_url/url_date/share_token_sha256 for `minio-private` (~l.816+); reply-level indexes block (~l.1121-1141) must refuse indexes for `minio-private` too (prefer "indexes only when host is minio-projects").
- `schemas/bloodbank/project/artifact.published.json` -- host enum (l.285-293) + a `minio-private` allOf block (l.343-425 pattern) forbidding entry_url, url_date, share_token_sha256; update descriptions (l.5-6, 134, 259, 299-307).
- `docs/event-naming.md` -- l.827-846 (fact hosts, location), l.892-900 (audience → host), l.936-938 (delete the "refused until 5.1" bullet, document `artifact-private`), l.985-1002 (reply host / entry_url).
- `services/agent-hooks/tests/test_project_artifact_create.py` -- `test_private_audience_refused_until_story_5_1` (l.388) flips; templates `share_cmd`/`share_reply` (l.45-120), `both_fail`; reply host tests near l.654-667, l.769. `tests/test_bb_emit_artifact_create.py:161` uses private as its refused payload — pick another refused payload. `tests/test_project_artifact_published.py` gains minio-private fact tests. New fixtures in `services/agent-hooks/tests/fixtures/`: `project.artifact.create.command.private.json`, `project.artifact.create.reply.private.published.json`, `project.artifact.published.private.json`.
- `services/artifact-service/artifact_service/contract.py` -- `CommandView.from_envelope` (l.258-325): prefix else-branch is the share prefix (`f"{token}/{name}/"`) → add `minio-private` → `f"{slug}/{name}/"`; location falls to `wire_location` (correct). `entry_url()` (l.155) already returns None. `_reply_artifact` (l.442-460) and `_fact_data` (l.554-592) `else` emits `share_token_sha256` → make it `elif host == "minio-share"` so private emits none.
- `services/artifact-service/artifact_service/adapters/s3_store.py` -- `BUCKETS` (l.46) add `"minio-private": "artifact-private"`; add an authenticated `S3Verifier(client, buckets)` with `sha256(host, key) -> str | None` (stream `get_object` body, close it; NoSuchKey/NotFound/404 → None via `_error_code` l.170, else raise) and a host-routing verifier (`minio-private` → S3Verifier, else → HttpsVerifier). Update module docstring credential note.
- `services/artifact-service/artifact_service/adapters/https_verify.py` -- `HttpsVerifier(public_base, buckets=None)` defaults to `BUCKETS`; must not serve `minio-private` (restrict its default map or rely on the router; a direct call for minio-private must raise/refuse, not GET).
- `services/artifact-service/artifact_service/__main__.py` -- `_run` (l.~120-150) builds `HttpsVerifier(settings.public_base)`; wrap it in the routing verifier with `S3Verifier(client)` for real storage. `--fake-storage` keeps `MemoryVerifier`.
- `services/artifact-service/artifact_service/pipeline.py` -- `Verifier` Protocol docstring (l.~141) "anonymous https" → per-host; `_rewrite_hubs` gate (l.1035) unchanged. No other host branch.
- `services/artifact-service/artifact_service/metrics.py` -- `HOSTS` (l.30) add `minio-private` (else labelled `unknown`); test `tests/test_metrics.py` ~l.94.
- `services/artifact-service/tests/` -- `conftest.make_command` (l.504) add `private=True`; model on `test_pipeline.py` share block (l.484+), `test_hubs.py::test_a_share_artifact_gets_no_hub` (l.301), `test_s3_store.py` (`FakeS3` l.64 has `get_object` l.102, `S3Rig` l.151, `test_share_is_served_as_one_map_entry` l.288 asserts the exact `BUCKETS` dict, share write+verify l.497), `test_main.py` wiring.
- `services/artifact-service/README.md` -- share bucket docs (l.138-141); add the private host + `artifact-service-private-rw`.
- `ops/systemd/artifact-service/artifact-service.env.op` -- comment says the credential writes `projects`/`share`; add `artifact-private`. No new ref (same user).
- `services/artifact-vault-projector/main.py` -- `pointer_reason_for` (l.380) lets `minio-private` through; plan building (l.1478-1486) gives private files a locator `s3://artifact-private/<slug>/<name>/<path>` instead of `object_url`; `Fetcher` Protocol (l.324) unchanged; add a host-dispatching fetcher (`s3://` → private fetcher, else `UrllibFetcher`, l.328) and a private fetcher using boto3 lazily (the unit's mise python 3.14 has boto3) from `ARTIFACT_VAULT_PRIVATE_S3_*` env (`_env` l.254; default endpoint `https://s3.delo.sh`, path-style, s3v4 — mirror `s3_store.make_client`); wire it in `Projector.__init__` (l.1214-1228) default fetcher; `pointer_note` (l.393-444): add a `minio-private` link line ("not recorded (private host, no link)"), keep `PUBLIC_HOSTS` (l.188) unchanged; docstring env list (l.100-115) + `--plan` text (~l.2536-2542). `backfill.py` inherits via `handle()`/`planned_cost` (l.1947) — no change.
- `services/artifact-vault-projector/test_published.py` -- `FakeFetcher`, `make_fact(host=...)` (l.49-90); `test_note_is_built_only_from_an_allowlist_and_unknown_hosts_get_no_link` (l.885-905) must stay green.
- `ops/systemd/artifact-vault-projector/artifact-vault-projector.service` -- template: switch ExecStart to `%h/.local/bin/op run --no-masking --env-file=…/ops/systemd/artifact-vault-projector/artifact-vault-projector.env.op -- <mise python3.14> …/main.py`; add a `loop-clone.conf` bridge recipe in comments (pattern: `ops/systemd/artifact-service/bloodbank-artifact-service.service` header). `ops/systemd/redeploy-landed.py` (l.55) already retires a projector bridge.
- `ops/live/artifact-parity.py` -- published leg host chain (l.398-405) drops private facts into `seen_projects`; skip `minio-private` explicitly (audited by 5.6 on commands) + test in `ops/live/test_artifact_parity.py`.
- `~/docker/stacks/persistence/minio/policies/` (DeLoContainers repo, push) -- precedent `artifact-service-staging-ro.json` + README recipe; add `artifact-service-private-rw.json` and `artifact-vault-projector-private-ro.json`, README table rows and `mc` rebuild commands.
- Live proof model: `ops/live/artifact-service-command-probe.py` (sends a command through `bin/bb-emit`, waits reply + fact) and `ops/live/artifact-service-share-proof.py` (scope checks). Evidence dir pattern `ops/live/evidence/artifact-service-2-1/`.
- Hard-coded host readers audited (record in Auto Run Result): Candystore — none (generic JSONB); skillex `artifacts/scripts/{backfill_events,receipt_fixture,publish}.py` — producer-side, three hosts only, nothing breaks, no change (private producer is 5.2); `33god-platform` — prose only.

## Tasks & Acceptance

**Execution:**
- `services/agent-hooks/core/validate.py` -- add `minio-private` / `private` per Code Map; empty `_CREATE_DEFERRED_AUDIENCES` -- the contract gate.
- `schemas/bloodbank/project/artifact.create.json`, `artifact.published.json` -- enums + if/then blocks mirroring the validator -- schema/validator parity.
- `services/agent-hooks/tests/fixtures/*private*.json` + `tests/test_project_artifact_create.py`, `test_project_artifact_published.py`, `test_bb_emit_artifact_create.py` -- private accepted; url_date/share_token/video/gallery refused; reply/fact URL fields and indexes refused; key derivation `minio-private|slug||name` -- every I/O row at the contract layer.
- `docs/event-naming.md` -- document the private host -- naming contract is the SSOT.
- `services/artifact-service/artifact_service/contract.py` -- private prefix and no share hash -- correct storage key and wire shape.
- `services/artifact-service/artifact_service/adapters/s3_store.py`, `adapters/https_verify.py`, `__main__.py`, `pipeline.py` (docstring), `metrics.py` -- bucket map, authenticated verifier + host router wired for real storage -- AC 2.
- `services/artifact-service/tests/` (conftest, test_pipeline, test_s3_store, test_hubs, test_main, test_metrics) -- private store/verify/duplicate/supersede-prune/no-hub/no-URL through `S3Rig` and the fakes; HttpsVerifier never asked for private -- I/O rows.
- `services/artifact-service/README.md`, `ops/systemd/artifact-service/artifact-service.env.op` (comment) -- docs.
- `services/artifact-vault-projector/main.py` + `test_published.py` (and `test_backfill.py` if a planned-cost assertion changes) -- private fetch via own credential, host-dispatching fetcher, URL-less note; tests: fetched + copied, NoSuchKey permanent hold, missing credential/AccessDenied transient, note has no URL, locator path `<slug>/<name>/<path>` -- AC 3.
- `ops/systemd/artifact-vault-projector/artifact-vault-projector.service` + new `artifact-vault-projector.env.op` -- op-run ExecStart with the projector's own refs (by item UUID) + bridge recipe -- deployable credential.
- `ops/live/artifact-parity.py` + `ops/live/test_artifact_parity.py` -- skip `minio-private` in the published leg -- no false entries.
- `~/docker/stacks/persistence/minio/policies/{artifact-service-private-rw,artifact-vault-projector-private-ro}.json` + README (DeLoContainers, commit + push) -- declarative record of the grants.
- Live infra (agent, `mc` alias `delo`, save before-state first): `mc mb delo/artifact-private`; `mc anonymous set none`; create + attach `artifact-service-private-rw` to user `artifact-service`; create user `artifact-vault-projector` (generated secret) with `artifact-vault-projector-private-ro`; store it in DeLoSecrets (`op item create --vault DeLoSecrets`, reference by UUID); read back policies vs files -- AC 1, 3, 4 prerequisites.
- `ops/live/artifact-service-private-proof.py` (new, reusable by 5.2) -- sends a private page command via `bin/bb-emit`, waits reply + fact, asserts no URL fields, authenticated GET sha matches, anonymous GET 403, no hub change, the vault note appears without a URL (projector running the story code via bridge drop-ins), credential scope (projector credential cannot PUT, cannot read `projects`/`share` listing) -- live proof; evidence under `ops/live/evidence/artifact-service-5-1/`.

**Acceptance Criteria:**
- Given audience `private` on a page/file/folder command, when validated, then validator and schema accept it with derived host `minio-private`, and the published fact's host enum (validator + schema) includes `minio-private`; readers that hard-code the enum are fixed (metrics, parity, projector) or recorded (skillex, Candystore, 33god-platform).
- Given a private command processed by the service on real-storage adapters, when it completes, then objects are under `artifact-private/<slug>/<name>/`, verification used an authenticated GET, no hub object was written, and reply and fact carry no `entry_url`, `url_date` or `share_token_sha256`.
- Given a private published fact and the projector with its own read-only credential, when projected, then the files land in the vault next to a pointer note with no URL; without the credential nothing is written and the fact is retried, not permanently held.
- Given the live bucket, when an object is fetched anonymously, then HTTP 403; and the live proof shows a private page stored, its vault note present, and the anonymous GET 403.
- Given the test suites, when run, then all pass (Verification).

## Spec Change Log

## Review Triage Log

### 2026-12-05 — Review pass
- verdicts: 34 findings — high 0, medium 0, low 23, false 11, maybe-false 0
- findings:
  - `false` `reject` (blind) Proof's "nothing under projects/share" probe is vacuous — the probe keys `projects/<slug>/<name>/…` and `share/<slug>/<name>/…` are exactly where a private command misrouted by a wrong BUCKETS entry would land, so the check catches the realistic failure.
  - `low` `patch` (blind) Proof scope step records nothing when the missing-key `get_object` succeeds; probe object can leak on an earlier exception — added an `else:` that fails the check (dadc15b); the leak half is a one-off probe key, not worth extra cleanup code.
  - `false` `reject` (blind) Proof not reusable after the 5.5 lock (root alias, docker) — the script claims reuse by 5.2, which runs before the lock; 5.5 owns its own proof.
  - `low` `reject` (blind) Proof residue in `artifact-private`/vault and no rollback recipe — delete arrives in 5.3 and the vault never deletes (AD-16); before-state is saved and the DeLoContainers README carries the `mc` rebuild commands.
  - `low` `reject` (blind) `before/policy-list.json` has empty bodies; user/bucket listings are noise — the three real policy captures are present; evidence noise, no harm.
  - `low` `patch` (blind) Private "a day later" duplicate test passes an ignored `url_date` — now uses `requested_at=NEWER` (dadc15b).
  - `low` `patch` (blind) Vault copies of one private location multiply per publish day — consistent with the never-delete vault (AD-16) and the spec's date-folder design note; pinned by a new projector test (day-2 own folder + note, day-1 byte-identical) and one sentence in `docs/event-naming.md` (dadc15b).
  - `low` `patch` (blind) Projector unit: op-run makes start depend on op-router; pinned interpreter; contradictory "NOT INSTALLED" header — header fixed (dadc15b); op-run is the spec'd design and `Restart=on-failure`/`RestartSec=5` recovers when op-router returns; the pinned mise path matches the service unit.
  - `low` `patch` (blind) `render-install.py` dead `startswith("---")` condition; interpreter flags dropped — dead condition deleted (dadc15b); no unit passes interpreter flags.
  - `low` `reject` (blind) Spec and diff disagree on scope (renderer/redeploy/sidecar-test edits, empty logs, line numbers) — fix would be editing this build's spec.
  - `false` `reject` (blind) Holyfields/AsyncAPI copies not synced — `~/code/33GOD/holyfields` holds no artifact schema copy; `bloodbank/schemas` is canonical and `bb contract` lists naming tokens only, not audiences/hosts.
  - `low` `patch` (blind) Real boto3 path of `S3PrivateFetcher` untested; client cached; `NoSuchBucket` permanent — `NoSuchBucket` now transient (dadc15b); the real boto3 path ran in the live proof (vault copy written from `artifact-private`); caching until restart matches artifact-service.
  - `low` `reject` (blind) Empty `_CREATE_DEFERRED_AUDIENCES` and vaguer `_create_deferred` message; stray blank line — the mechanism stays for future deferrals like the other empty deferred maps; cosmetic.
  - `false` `reject` (blind) Parity skip hides direct writes to `artifact-private` — intended: no storage listing sees the bucket yet and story 5.6 rebases the audit on commands.
  - `low` `reject` (edge) Projector lag after an in-place supersede can permanently hold the older fact — same class as an in-place `minio-projects` republish (pre-existing); needs lag plus overwrite, and parity already counts superseded facts as covered.
  - `low` `patch` (edge) `NoSuchBucket` classed permanent — grouped with the boto3 row; removed from `_GONE` (dadc15b).
  - `low` `patch` (edge) Private re-publish on a later day creates a new dated vault folder — grouped with the per-day row; pinned by test + doc (dadc15b).
  - `low` `reject` (edge) `render-install` mangles a non-`op run` ExecStart containing ` -- ` — no such unit exists in the repo.
  - `low` `patch` (edge) Proof missing-key probe silent on success — grouped with the blind row; `else:` added (dadc15b).
  - `low` `reject` (edge) An exception in `scope_step` aborts the proof before the leak step — the run exits non-zero with a traceback, so the failure is visible; operator tool.
  - `low` `reject` (edge) `HttpsVerifier` with an explicit buckets map that includes private would GET — production uses the default map and `RoutingVerifier` never sends a private host to it.
  - `false` `reject` (edge, claim) A missing credential still ends in a retry-exhausted hold — that is exactly the spec I/O row ("redelivery, then retry-exhausted hold"); never a permanent fetch-mismatch hold.
  - `low` `patch` (edge, claim) Docs "supersede one location" vs dated vault copies — grouped with the per-day row; doc sentence added (dadc15b).
  - `low` `patch` (verification-gap) Later-day private republish untested in the projector — grouped with the per-day row; test added (dadc15b).
  - `low` `patch` (verification-gap) Projector WATCH row's env-file directory not asserted — assertion added in `ops/systemd/test_redeploy_landed.py` (dadc15b).
  - `low` `reject` (verification-gap) Parity private-skip test cannot fail without the skip — documents the branch; a failing variant needs a dateless projects listing row that cannot exist; low value.
  - `low` `reject` (verification-gap) `test_private_is_verified_by_the_verifier_for_that_host…` overclaims — authenticated verify is covered by the `S3Rig` test and the router tests in `test_s3_store.py`.
  - `low` `reject` (verification-gap) Dead `_create_deferred` audience branch — same as the blind validator row.
  - `false` `reject` (intent) Operator clause not exercised — no human-only action exists: bucket, policies, user and DeLoSecrets item were created by the agent; bridge drop-ins are retired by `redeploy-landed.py` at landing.
  - `false` `reject` (intent) Live infra verified only through evidence — that is the live proof the DoD asks for (96/96).
  - `false` `reject` (intent) Policy files live in another repo — committed and pushed in DeLoContainers 5f6985c; `policy-file-vs-live.txt` shows both `equal`.
  - `false` `reject` (intent) Dirty working tree — the in-review status edit, committed at finalize.
  - `false` `reject` (intent) Unit tests stub real surfaces — the live proof exercises real MinIO, op run and the projector.
  - `false` `reject` (intent) Sidecar test touched despite "no sidecar change" — only a renderer test lives there; sidecar behaviour is unchanged.

## Design Notes

- **No url_date for private.** Mirrors r2-video: the fact rule "url_date iff minio-projects" already holds, the location is `minio-private|slug||name`, and one capture path (a BMAD doc re-captured) supersedes itself instead of multiplying per day. The projector's `date_folder` falls back to the publish date, as it does for share.
- **Locator, not URL, in the projector.** `PublishedFile.url` stays the field; for private it holds `s3://artifact-private/<slug>/<name>/<path>` (raw key, not percent-encoded). The dispatcher routes `s3://` to the private fetcher; `UrllibFetcher` already refuses non-http(s) as permanent, so a missing dispatcher can never leak a GET. The private fetcher returns at most `max_bytes` like `UrllibFetcher`.
- **Error mapping (projector private fetch):** NoSuchKey/404 → `FetchError(permanent=True)`; AccessDenied/403, missing credential, connection/5xx → `permanent=False`. A mis-scoped credential must not become a permanent `fetch-mismatch` hold (unlike anonymous 403).
- **Live deploy:** bridge both units to the loop clone with `loop-clone.conf` drop-ins (documented recipe; `redeploy-landed.py` retires them at landing). Install the updated projector template (op-run base unit) into `~/.config/systemd/user/` so that after landing the base unit already runs with the env file. Restart each unit once.

## Verification

**Commands:**
- `cd services/agent-hooks && python3 -m unittest tests.test_project_artifact_create tests.test_project_artifact_published tests.test_bb_emit_artifact_create` -- expected: all pass
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider` -- expected: no new failures (pre-existing `test_hub_migration` copilot-path failure is known)
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass
- `cd services/artifact-vault-projector && python3 -m pytest -q -p no:cacheprovider` -- expected: all pass
- `python3 -m pytest ops/live/test_artifact_parity.py -q -p no:cacheprovider` -- expected: all pass
- `mise run smoketest:schemas` -- expected: exit 0
- `~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-private-proof.py` -- expected: exit 0, every check PASS

**Manual checks (if no CLI):**
- `curl -s -o /dev/null -w '%{http_code}' https://s3.delo.sh/artifact-private/<proof key>` returns 403; evidence files contain no secret values.

## Auto Run Result

Status: done

**Summary.** `audience: private` is now a first-class audience of `bloodbank.project.artifact.create` for page/file/folder. Its derived host is `minio-private`, which maps to bucket `artifact-private` and has no anonymous access. The location key is `minio-private|<slug>||<name>`, the storage prefix is `<slug>/<name>/`, and there is no `url_date` and no `share_token`.
- The service stores to that bucket and verifies through an authenticated `get_object` (`S3Verifier`, behind `RoutingVerifier`). It writes no hubs.
- The reply and the fact carry no `entry_url`, `url_date`, `share_token_sha256` or `indexes`.
- The vault projector fetches private facts with its own read-only credential (`S3PrivateFetcher` behind `HostDispatchFetcher`, locator `s3://artifact-private/<slug>/<name>/<path>`) and writes a URL-less note.
  - NoSuchKey is a permanent hold.
  - AccessDenied, a missing credential, NoSuchBucket and connection errors are transient.

Belsky level: the asker is the sidecar (story 5.2). The level above is every command producer: any producer that sends `audience: private` gets a private, vaulted, URL-less artifact with no further service change.

**Live infrastructure (created by the agent, before-state saved in `ops/live/evidence/artifact-service-5-1/before/`):**
- Bucket `artifact-private` with no anonymous grant.
- Policy `artifact-service-private-rw` attached to user `artifact-service`.
- New MinIO user `artifact-vault-projector`, holding only `artifact-vault-projector-private-ro`. Its credential is in DeLoSecrets item `2azj69rbv4w5e46jk5vaz8e4s2`, referenced by UUID from `ops/systemd/artifact-vault-projector/artifact-vault-projector.env.op`.
- Policy files committed and pushed in DeLoContainers at 5f6985c. The live policies equal the committed files.
- Both units run the loop clone through `loop-clone.conf` bridge drop-ins until landing. `redeploy-landed.py` retires them.
- The installed projector unit is the new op-run template.

**Hard-coded host readers audited:**
- Fixed: `core/validate.py`, both schemas, `metrics.HOSTS`, `artifact-parity.py` (private skipped in the published leg; 5.6 audits it on commands), and the projector.
- Recorded, no change needed:
  - Candystore: generic JSONB, no host enum.
  - skillex `artifacts/scripts/{publish,backfill_events,receipt_fixture}.py`: producer-side, knows only three hosts, nothing breaks.
  - 33god-platform: prose only.
  - Holyfields: no copy of the artifact schemas.

**Files changed (fe556b7, dadc15b):**
- `services/agent-hooks/core/validate.py`: private audience and minio-private host rules for command, reply and fact; deferral emptied.
- `schemas/bloodbank/project/artifact.create.json`, `artifact.published.json`: enums and if/then blocks mirroring the validator.
- `services/agent-hooks/tests/…` plus 3 fixtures: private accepted; url_date, share_token, video and gallery refused; URL fields and indexes refused; key derivation checked.
- `docs/event-naming.md`: the private host, plus a note that vault copies are dated by publish day.
- `services/artifact-service/artifact_service/{contract,metrics,pipeline,__main__}.py`, `adapters/{s3_store,https_verify}.py`: private prefix, no share hash, bucket map, authenticated verifier and router (HttpsVerifier refuses private), metrics label.
- `services/artifact-service/tests/…`: store, verify, duplicate, supersede-prune, no-hub and no-URL tests over the fakes and `S3Rig`.
- `services/artifact-service/README.md`, `ops/systemd/artifact-service/artifact-service.env.op`: docs.
- `services/artifact-vault-projector/main.py`, `test_published.py`: private fetch, dispatcher, note link line; error-class tests; later-day republish pinned.
- `ops/systemd/artifact-vault-projector/{artifact-vault-projector.service,artifact-vault-projector.env.op}`: op-run unit, the projector's own refs, bridge recipe.
- `ops/systemd/redeploy-landed.py`, `test_redeploy_landed.py`: the projector watches its env directory.
- `ops/systemd/render-install.py`, `services/artifact-sidecar/test_sidecar.py`: the renderer keeps an `op run … --` wrapper.
- `ops/live/artifact-parity.py`, `test_artifact_parity.py`: private skipped in the published leg.
- `ops/live/artifact-service-private-proof.py`: reusable live proof (for 5.2).
- `ops/live/evidence/artifact-service-5-1/`: before-state, policies, policy file vs live, anonymous 403, proof output. No secret values.
- `_bmad-output/implementation-artifacts/epic-5-context.md`: compiled epic context.

**Review findings.** 34 findings: high 0, medium 0, low 23, false 11, maybe-false 0.
- **Patched:** 7 entries, all low (16 low rows grouped):
  - the proof's missing-key else-branch;
  - the later-day duplicate test;
  - NoSuchBucket made transient;
  - later-day private vault behaviour pinned by a test and a doc sentence;
  - a dead renderer condition;
  - the unit header;
  - the WATCH assertion.
- **Deferred:** none.
- **Rejected:** 7 low and 11 false. The reason for each is in the Review Triage Log. In short:
  - proof residue and rollback;
  - evidence noise;
  - the spec-scope row (its fix would edit this build's spec);
  - validator dead plumbing;
  - lag after an in-place supersede (pre-existing class);
  - render mangling of a unit that doesn't exist;
  - a proof exception abort;
  - an explicit HttpsVerifier map;
  - a parity test that can't fail;
  - a test name that overclaims.

**Follow-up review recommendation:** false. The patched counts are high 0 and medium 0; 7 low entries were patched.

**Verification:**
- agent-hooks targeted tests: 197 OK.
- Full agent-hooks suite: 521 passed, 1 failed. The failure is the pre-existing `test_hub_migration` copilot-path one.
- artifact-service: 641 passed.
- Vault projector: 188 passed.
- Parity plus `ops/systemd`: 113 passed.
- `mise run smoketest:schemas`: exit 0.
- Live proof: `ops/live/artifact-service-private-proof.py` 96/96, run on fe556b7. Checks covered:
  - the private page `published` with no URL fields;
  - the authenticated GET sha matching;
  - anonymous GET 403 (`anon-curl.txt`);
  - hubs unchanged;
  - duplicate, then supersede and prune;
  - the vault note present with no URL;
  - the projector credential scoped read-only to `artifact-private`;
  - no secret in replies, facts, Candystore or journals.
- The review patches touch no runtime path the proof exercises, except that `NoSuchBucket` is now transient. The projector was restarted on dadc15b and is active.

**Residual risks:**
- Proof artifacts remain in `artifact-private/bloodbank/private-*-page/` and in the DeLoDocs vault (`Projects/Bloodbank/2026-12-05/private-*`). Delete is story 5.3, and the vault never deletes.
- A private location re-captured on later days gets one dated vault folder per day, with older copies kept. This is pinned behaviour; story 5.2 (sidecar) should know about it.
- The projector now starts through `op run`. If op-router is down, the whole projector waits (it restarts every 5 seconds) until op-router is back.
- The proof's hub-unchanged check can false-fail if another publish to the same slug runs concurrently.
