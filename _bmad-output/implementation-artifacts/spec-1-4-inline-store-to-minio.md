---
title: 'Story 1.4: artifact-service inline store to MinIO'
type: 'feature'
created: '2026-12-04'
baseline_revision: 'f8c482b9b331878eb36d1acfaf50fb1af97de292'
status: 'done'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-1-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-1-3-bus-runtime-and-retention.md'
warnings: ['oversized']
deferred:
  - summary: >-
      The unit template restarts every 5 s forever when `op run` itself fails (op-router down, a ref that no longer resolves), because that exit is not covered by RestartPreventExitStatus and there is no StartLimit.
    evidence: |-
      Pre-existing: `op run` wrapped ExecStart since story 1.3. Story 1.4 adds the first real op:// refs, so a
      resolve failure is now possible. RestartSec=5 against the default StartLimitIntervalSec=10s / Burst=5
      never trips the start limit, so the loop is unbounded and polls op-router every 5 s. The unit is
      not installed yet, so nothing loops today. Settle it when story 1.7 installs the unit: add
      StartLimitIntervalSec/StartLimitBurst (or a longer RestartSec), and check how op-router reports a failed resolve.
    location: >-
      ops/systemd/artifact-service/bloodbank-artifact-service.service
    severity: low
---

<intent-contract>

## Intent

**Problem:** The live runtime (1.3) stores only into an in-memory fake, so no artifact that comes through the command exists at its deterministic URL. `run` without `--fake-storage` exits 2. There is no MinIO credential that only the service holds.

**Approach:** Add two adapters behind the existing ports. `adapters/s3_store.py` is a boto3 `Store`; it maps each host to a bucket (`minio-projects` → `projects`) and writes the bytes verbatim with `Content-Type` and `Cache-Control`. `adapters/https_verify.py` is a stdlib `Verifier`; it computes the sha256 of an anonymous https GET. `run` without the fake flag now runs real storage, with credentials from `op://` refs. Create a scoped MinIO user `artifact-service` that can write `projects` only, with a policy file, and save the "before" state. Prove it live with a reusable store proof. One level up: the bucket map and the verifier serve every MinIO host (adding share in 2.3 is one map entry plus a grant). The scoped-user pattern (policy file, vault item, before-snapshot) serves every writer credential in 5.4. The store proof serves the 1.5, 1.6 and 1.7 live proofs.

## Boundaries & Constraints

**Always:**
- boto3 is imported only inside `artifact_service/adapters/`. It is imported lazily, inside the client factory, so every test runs without it. Tests use a fake S3 client.
- `pipeline.py` keeps its AD-10 order, and the steps stay unchanged: write, verify, then prune. The adapters plug into the `Store` and `Verifier` ports.
- Object key `<slug>/<url_date>/<name>/<path>` in bucket `projects`. `ContentType` = `contract.content_type_for(media_type)`. `CacheControl` = `no-cache, no-transform`, the same as publish.py's `CACHE_CONTROL`. The body is exactly the materialized bytes, with no BOM added.
- The verifier sends no credentials. It GETs `<public_base>/<bucket>/<percent-encoded key>` with `Cache-Control: no-cache`. A 200 returns the sha256 hex, a 404 returns None, and anything else raises, so the pipeline treats it as transient.
- Credentials come from env `ARTIFACT_SERVICE_S3_ACCESS_KEY` / `ARTIFACT_SERVICE_S3_SECRET_KEY`, resolved by `op run` from `op://DeLoSecrets/<item-uuid>/...` refs. The endpoint is `ARTIFACT_SERVICE_S3_ENDPOINT` (default `https://s3.delo.sh`). Secrets are never written to `Settings`, logs, files or the transcript.
- MinIO user `artifact-service`. Its policy `artifact-service-projects-rw` allows `s3:ListBucket` and `s3:GetBucketLocation` on `projects`, plus `s3:PutObject` and `s3:DeleteObject` on `projects/*`, and nothing else. It is not the `delo` alias credential.
- Save the "before" MinIO state (users, policies, `projects` anonymous policy) before creating the user.

**Never:**
- Content policy, hubs or the 1.5 metrics. `AllowAllPolicy` stays until 1.5.
- Share or staging writes. A host without a bucket entry is a `Refusal` (`host_unavailable`), so the reply is `rejected` and nothing is written.
- Install or enable the unit, or leave a runtime running after the proof.
- Change schemas, `core/validate.py`, fixtures or `pipeline.py`.
- Call `/usr/bin/op`, or print a secret. Never write `sprint-status.yaml`.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Inline page | 2-file page (non-ASCII html + css), internal | objects at `projects/bloodbank/<date>/<name>/{index.html,assets/style.css}`; `text/html; charset=utf-8`, `text/css; charset=utf-8`; `no-cache, no-transform`; bytes verbatim; `published` | none |
| Verify mismatch | the GET returns different bytes | nak with backoff, no prune; delivery 20 → `failed` + dead letter | transient |
| Verify 404 / 5xx / network | object missing or GET error | treated as a mismatch (None) or as transient (raise) | transient |
| Republish, fewer files | head has 2 files, new manifest has 1 | the new object is verified, then the stale key is deleted | delete error → transient |
| Late resend | `Bb-Resend: 1`, `requested_at` < watermark, other bytes | `superseded`; the objects still hold the head's bytes | none |
| Unmapped host | audience external (minio-share) | `rejected` `host_unavailable`, nothing written | final |
| No credentials | `run` without the fake flag, S3 env unset | exit 2 with a message naming the env vars; no NATS connect, no ledger created | permanent (unit `RestartPreventExitStatus=2 3`) |
| Listing pages | more than 1000 keys under the prefix | every page followed via `ContinuationToken` | none |

</intent-contract>

## Code Map

- `services/artifact-service/artifact_service/pipeline.py` -- READ-ONLY. `Store.put(host,key,data,content_type)/list_keys(host,prefix)/delete(host,key)` (111-116), `Verifier.sha256(host,key)` (119-122), `_write`/`_verify`/`_prune` (439-462). A mismatch raises `TransientError` (454); a `Refusal` from any step becomes `rejected` (296-299).
- `services/artifact-service/artifact_service/contract.py` -- `content_type_for` (135-140), `entry_url` quoting (143-149), `DEFAULT_PUBLIC_BASE` (83), `CommandView.host/prefix` (232-248).
- `services/artifact-service/artifact_service/fake_storage.py` -- `MemoryStore`, `MemoryVerifier` and `AllowAllPolicy` stay. They are the template for the fake S3 client in tests.
- `services/artifact-service/artifact_service/__main__.py:63-88` -- `_run`. Real storage replaces the "exit 2 without the flag" branch here.
- `services/artifact-service/artifact_service/runtime.py:81-116` -- `Settings`. Add `s3_endpoint` and never credentials.
- `services/artifact-service/artifact_service/adapters/nats_bus.py:159-163` -- `Runtime(settings, ledger, store, verifier, policy)`. It is unchanged.
- `services/artifact-service/tests/test_main.py:84-97` -- the exit-2 test. It is now about missing credentials.
- `services/artifact-service/tests/conftest.py` -- `make_command(files=...)`, `FakeDelivery`, `FakeBus` and the pipeline builders. Reuse them.
- `~/code/skillex/all-skills/artifacts/scripts/publish.py:58` -- `CACHE_CONTROL = "no-cache, no-transform"`. Lines 169-183 show the legacy BOM hack, which the service does not copy because the charset travels in Content-Type.
- `ops/live/artifact-service-command-probe.py` -- precedent for nats-py reply waiting and `find_fact`. The new proof reuses its approach.
- `ops/systemd/artifact-service/{bloodbank-artifact-service.service,artifact-service.env.op}` -- the unit template and env file.
- `~/docker/stacks/persistence/minio/policies/` (repo `~/docker`) -- the policy home. Its README covers anonymous bucket policies only, so add a user-policy section. Admin alias `mc ... delo`.
- Candystore: `docker exec -i candystore-postgres psql -U candystore -d candystore -At -c "select ... from events where id = '<uuid>'"`.
- Vault: `op item create --vault DeLoSecrets --category "API Credential" --title ... username=... 'credential[concealed]=...' hostname=s3.delo.sh` (op-router native). This follows the precedent of "MinIO builds writer (mobile-deploy-hub)".

## Tasks & Acceptance

**Execution:**
- `services/artifact-service/artifact_service/adapters/s3_store.py` -- `BUCKETS = {"minio-projects": "projects"}`, `CACHE_CONTROL`, `StorageConfigError`, `S3Store(client, buckets)` (put_object with ContentType/CacheControl; list_objects_v2 loop; delete_object; unknown host → `Refusal("host_unavailable", ...)`), `make_client(env)` (checks credentials first, then lazily imports boto3: s3v4, path addressing, `us-east-1`, `request_checksum_calculation="when_required"`, bounded timeouts/retries).
- `services/artifact-service/artifact_service/adapters/https_verify.py` -- stdlib `HttpsVerifier(public_base, buckets, opener=urllib.request.urlopen, timeout=30)` per the Always rules; it hashes in chunks.
- `services/artifact-service/artifact_service/runtime.py` -- `Settings.s3_endpoint` from `ARTIFACT_SERVICE_S3_ENDPOINT`.
- `services/artifact-service/artifact_service/__main__.py` -- `run`: the fake flag keeps the 1.3 path. Otherwise build the S3 client (`StorageConfigError` → stderr message, exit 2, before any nats import or ledger creation), `S3Store`, `HttpsVerifier(settings.public_base)` and `AllowAllPolicy`. Update the docstring exit codes (2 = storage not configured).
- `services/artifact-service/tests/test_s3_store.py`, `tests/test_https_verify.py`, `tests/test_main.py` -- header tests (charset for text, none for binary; Cache-Control), verbatim bytes with no BOM for non-ASCII html, key layout, pagination, unknown host, `make_client` missing creds without importing boto3, verifier 200/404/5xx/URL quoting/no auth header, fake-S3 pipeline runs (verify mismatch → nak and no delete; delivery 20 → `failed` + dead letter; republish with fewer files → stale deleted after verify; late resend → `superseded`, objects unchanged), and run without creds → exit 2.
- `ops/systemd/artifact-service/*` -- add the endpoint and the two `op://DeLoSecrets/<uuid>/{username,credential}` refs to the env file. Rewrite the template comments (real storage by default; the fake drop-in is optional; still not installed or enabled by the repo).
- `~/docker/stacks/persistence/minio/policies/artifact-service-projects-rw.json` + README section -- the IAM policy. Commit those paths only and push the `~/docker` repo.
- MinIO and vault (live): save `ops/live/evidence/artifact-service-1-4/before-minio.json`. Generate the secret and store it with `op item create` ("MinIO projects writer (artifact-service)"). Read it back, then run `mc admin policy create` + `mc admin user add` + `mc admin policy attach`. Save `after-minio.json` (user info and policy; never a secret).
- `ops/live/artifact-service-store-proof.py` -- nats-py proof run with the runtime up. It builds contract-valid envelopes (assert_contract + validate_envelope) and sends them with `js.publish` (`Nats-Msg-Id` = command_id, optional `Bb-Resend`). The sequence is A (2 files), then A2 (1 file, fewer), then a late resend B (older `requested_at`). After each send it checks: the reply state; the anonymous GET sha256, Content-Type, Cache-Control and no BOM; the stale key returns 404; B is `superseded` and the bytes are still A2's; the fact id == idempotency_key with producer/service/basis/causationid; the fact is in Candystore. With S3 env set, it also checks the scope: a put to `share` is denied and the access key differs from the `delo` alias. It prints ids, states and digests only.
- `ops/live/evidence/artifact-service-1-4/proof-transcript.txt`, `services/artifact-service/README.md`, `~/code/skillex/all-skills/artifact-service/SKILL.md` (Story status row for 1.4; commit and push skillex).

**Acceptance Criteria:**
- Given `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider`, then all tests pass, and the boundary grep `grep -rnE "^\s*(import|from) (nats|boto3)" services/artifact-service | grep -v artifact_service/adapters/` prints nothing.
- Given the runtime started with `op run --env-file ops/systemd/artifact-service/artifact-service.env.op -- python3 -m artifact_service run` (no fake flag), when the store proof runs, then it exits 0. Every listed live check holds, and its transcript is saved under `ops/live/evidence/artifact-service-1-4/`.
- Given `mc admin user info delo artifact-service`, then the user is enabled with exactly the policy `artifact-service-projects-rw`, whose JSON equals the committed file. The vault item exists, its access key differs from the `delo` alias's, and the before and after snapshots are saved.
- Given the proof is finished, then no artifact-service runtime is running, and the unit is neither installed nor enabled.

## Spec Change Log

## Review Triage Log

### 2026-12-04 — Review pass
- verdicts: 35 findings — high 0, medium 1, low 28, false 6, maybe-false 0
- findings:
  - `[false]` `[reject]` (blind) boto3 is not declared as a dependency — `services/artifact-service/pyproject.toml` pins `boto3==1.44.18` beside nats-py and jsonschema, and the spine pins the same version.
  - `[low]` `[reject]` (blind) An old botocore raises TypeError on `request_checksum_calculation`, so the service exits 1 and restart-loops — the unit pins the mise python 3.14.4, whose botocore accepts it (the live proof built the real client with this Config twice); unlikely, and the fix adds an except branch.
  - `[low]` `[reject]` (blind) No startup probe of the credential, so a wrong secret dead-letters the first command — the vault item was read back and proven live; unlikely; a probe adds a startup call and an exit path.
  - `[low]` `[reject]` (blind) S3 errors are not classified permanent or transient, so AccessDenied burns 20 deliveries — by design: a credential or policy fault belongs to the service, not the command, so the answer must stay retryable `failed`, not a final `rejected` that a later resend would replay after the fix.
  - `[low]` `[patch]` (blind) The put-failure path has no test — added `test_a_put_failure_naks_and_sends_no_verify_request` (`fail_put` → one nak, nothing acked, no verify GET, nothing stored).
  - `[low]` `[defer]` (blind) An `op run` failure restart-loops every 5 s with no StartLimit — pre-existing since 1.3's template; the unit is not installed; deferred (low) to 1.7 with how to settle it.
  - `[low]` `[reject]` (blind) Retry timing (3 × 30 s) is not bounded against `ack_wait` 120 s, and there is no size cap or overall verify deadline — inline commands are capped at 512 KiB by the contract; `progress()` runs per object before each put and verify; a lapsed delivery is answered from the ledger and the in-flight drop.
  - `[false]` `[reject]` (blind) Re-running the proof within 2 minutes makes A `superseded` — A is sent without `Bb-Resend`, and AD-12 never supersedes a first attempt; a re-run about 10 minutes later went 46/46. Its leftover objects are real, verified artifacts with facts.
  - `[low]` `[reject]` (blind) The scope proof checks only a put to `share` — IAM is default-deny; the committed policy JSON equals the live policy (checked again in this review) and grants only List/GetBucketLocation on `projects` and Put/Delete on `projects/*`. Put and delete on any `projects` key is the service's job as the only writer.
  - `[low]` `[reject]` (blind) The live proof skips duplicate, rejected share and binary media — the fake-S3 pipeline tests cover all three; the story's ACs name only the cases the proof runs.
  - `[low]` `[reject]` (blind) Evidence leaks infra details (other buckets' names, the admin access key id) and `after-status.json` counts span two runs — the spec requires the before snapshot, nothing in it is a secret, and `--status` is ledger-wide by definition.
  - `[low]` `[reject]` (blind) `candystore_row` ignores docker failures and its UUID guard is an `assert` — an operator proof tool; a docker failure ends as a loud FAIL or traceback, and the proof never runs under `-O`.
  - `[low]` `[reject]` (blind) `--no-masking` in the proof command could expose the secret key — the proof prints ids, states and digests only, and masking corrupts its labels (the readable access key `artifact-service` appears in them).
  - `[low]` `[patch]` (blind) `test_cache_control_matches_publish_py` passes silently without publish.py — it now `pytest.skip`s, and the unrelated BUCKETS assertion moved to `test_a_new_host_is_one_map_entry`.
  - `[low]` `[patch]` (blind) Test and code hygiene (unused `class Core`, a weak field-name guard, duplicated endpoint default and bucket lookup) — deleted the unused class; the rest was rejected: one map (`BUCKETS`) is already shared, and a shared default would couple stdlib `runtime.py` to `adapters/`.
  - `[low]` `[reject]` (blind) No metrics for put/verify/prune failures — `commands_total` / `command_seconds` belong to story 1.5's metrics; a nak loop already shows as a dead letter at delivery 20.
  - `[low]` `[reject]` (edge) A TypeError/ValueError from Config or a malformed endpoint exits 1 instead of 2 — grouped with the old-botocore row; the endpoint is a fixed setting in the env file.
  - `[low]` `[reject]` (edge) ClientError codes are not mapped to a permanent refusal — same as the blind classification row.
  - `[low]` `[reject]` (edge) A truncated listing without a token returns a partial list, and a repeated token would loop — S3 and MinIO always send `NextContinuationToken` with `IsTruncated`; a partial list only leaves stale keys unpruned; guards add branches.
  - `[low]` `[patch]` (edge) Cache-Control parity test passes vacuously — grouped with the blind row; fixed.
  - `[low]` `[reject]` (edge) The proof crashes when docker is missing or psql hangs — same as the blind `candystore_row` row.
  - `[low]` `[reject]` (edge) `anonymous_get` crashes on a network error — an operator proof tool; a crash is loud and the run is repeated.
  - `[low]` `[reject]` (edge) An early `return 1` skips the summary and the scope checks — the failed check is printed right before the return; the run fails loudly.
  - `[false]` `[reject]` (edge) A reply without `data.state` raises KeyError — only the service publishes on `bloodbank.rpy.project.artifact.create`, and the reply schema requires `data.state` (same refutation as 1.3's probe).
  - `[medium]` `[patch]` (verification gap) The real-storage branch of `_run` is untested — added two `test_main.py` tests with `make_client` and `Runtime` stubbed. Credentials and endpoint set: the endpoint is passed through, and `S3Store` plus `HttpsVerifier` use the public base. `--fake-storage`: `MemoryStore`/`MemoryVerifier`, and `make_client` is never called.
  - `[low]` `[patch]` (verification gap) Cache-Control parity test passes silently — grouped with the blind row; fixed.
  - `[low]` `[patch]` (verification gap) Nothing ties `artifact-service.env.op` to the code's env names — added a stdlib test that parses the env file: the access and secret keys carry `op://DeLoSecrets/` refs and the endpoint is present. Its live-only scope half needs no deferral, because the proof's evidence and the policy check already cover it.
  - `[low]` `[reject]` (verification gap, other) Candystore SQL built by interpolation behind an `assert` — same as the blind `candystore_row` row.
  - `[low]` `[reject]` (verification gap, other) `after-minio.json` records the admin access key id — an access key id is not a secret, and the snapshot is the rollback record the spec asks for.
  - `[low]` `[reject]` (verification gap, other) The prune-order test patches the private `_opener` — it works and its ordering assertion is real; making it injectable adds surface.
  - `[low]` `[patch]` (intent) The Cache-Control parity test can skip silently — grouped with the blind row; fixed.
  - `[false]` `[reject]` (intent) `mise run smoketest:schemas` is not evidenced — run in this review: exit 0, before and after the patches.
  - `[false]` `[reject]` (intent) Policy equality is only a flag in the evidence — re-checked live in this review: the canonicalized `mc admin policy info` JSON equals `~/docker/.../artifact-service-projects-rw.json` (True).
  - `[low]` `[reject]` (intent) The unit's ExecStart path (shared checkout) is never exercised — as in 1.3: the unit stays a template until 1.7, and the loop does not push, so the proof ran from the loop clone in the foreground under the same `op run --env-file`.
  - `[false]` `[reject]` (intent) Real boto3 never accepts the Config the tests stub — the live runtime built the real boto3 1.43 client with exactly this Config in two proof runs (46/46 each).

## Design Notes

- **Retry on mismatch is the pipeline's.** The verifier only reports what it reads. A mismatch raises `TransientError`, which naks with backoff (1, 2, 4 ... s). The redelivery re-puts and re-verifies, and delivery 20 answers `failed` with a dead letter. That is AC2's "retries then failed", with no new loop.
- **No BOM.** publish.py prepends a BOM because `mc --attr` cannot carry `charset`. boto3 can, so the service stores the exact bytes and the receipt sha256 matches the sent bytes.
- **Unmapped host is `rejected`.** Retrying a write the credential can never make would burn 20 deliveries. Share joins in 2.3 as one `BUCKETS` entry plus a grant.

## Verification

**Commands:**
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass.
- `grep -rnE "^\s*(import|from) (nats|boto3)" services/artifact-service | grep -v "artifact_service/adapters/"` -- expected: no output.
- `mise run smoketest:schemas` -- expected: exit 0.
- `op run --env-file ops/systemd/artifact-service/artifact-service.env.op -- python3 ops/live/artifact-service-store-proof.py` (runtime up) -- expected: exit 0.
- `mc admin user info delo artifact-service --json` -- expected: status enabled, policy `artifact-service-projects-rw`.

## Auto Run Result

**Status: done.** Every acceptance criterion could be done by an agent: the MinIO user, policy and vault item were created by the loop. So no `operator_actions` are owed.

**Summary.** Inline `page` / `file` / `folder` commands now land in real MinIO. The service writes `projects/<slug>/<url_date>/<name>/<path>` with Content-Type, charset and publish.py's Cache-Control, stores the bytes verbatim with no BOM, and reads each object back over anonymous https with sha256 before it answers. Stale keys are pruned only after verification, and the fact carries the AD-10 fields. A put that fails or a hash that mismatches naks into the pipeline's own retry, and delivery 20 answers `failed`. The service writes as a dedicated MinIO user, `artifact-service`, with policy `artifact-service-projects-rw` (write on `projects` only), and its credentials are `op://` refs to vault item `pu2opum6bnvhqln5d3ucgjjbva`, not the `delo` admin alias. One level up:
- The bucket map and the https verifier serve every MinIO host, so `share` (2.3) is one `BUCKETS` entry plus a grant.
- The scoped-user pattern and the committed policy file in `~/docker` serve 5.4's credential work.
- The store proof (real objects, a resend and a scope probe) is the harness for the 1.5–1.7 live proofs.

**Files changed (since `f8c482b9b331878eb36d1acfaf50fb1af97de292`; bloodbank commits 7ae4f59, 52266df and this spec commit).**
- `services/artifact-service/artifact_service/adapters/s3_store.py` (new): the boto3 `Store` with the bucket map, Cache-Control, a paginated list, delete and `make_client`. `make_client` checks credentials before importing boto3 and drops the `Expect` header.
- `services/artifact-service/artifact_service/adapters/https_verify.py` (new, stdlib): an anonymous no-cache GET that returns a chunked sha256, or None on 404.
- `services/artifact-service/artifact_service/runtime.py`: `Settings.s3_endpoint`.
- `services/artifact-service/artifact_service/__main__.py`: real storage is the default. When storage is not configured it exits 2 before anything else starts.
- `services/artifact-service/tests/test_s3_store.py`, `tests/test_https_verify.py` (new) and `tests/test_main.py`.
- `ops/systemd/artifact-service/artifact-service.env.op` (endpoint plus `op://` refs) and `bloodbank-artifact-service.service` (`op run --no-masking`, comments).
- `ops/live/artifact-service-store-proof.py` (new) and `ops/live/evidence/artifact-service-1-4/` (before and after MinIO snapshots, after-status, a 46/46 transcript).
- `services/artifact-service/README.md`.
- Outside bloodbank, both pushed: `~/docker` 13f1ae4 adds `stacks/persistence/minio/policies/artifact-service-projects-rw.json` and the README section on user policies. skillex c714005 adds the artifact-service SKILL.md status row for 1.4.

**Review findings.** 35 findings: high 0, medium 1, low 28, false 6, maybe-false 0.
- **Patched entries:** 1 medium and 4 low.
  - Medium: VG1, the `_run` wiring tests for both real storage and `--fake-storage`.
  - Low:
    - the Cache-Control parity test now skips when it has nothing to compare (B14 / E4 / VG2 / A1);
    - a put-failure test (B5);
    - the unused test class is removed (B15);
    - a test that ties the env.op key names to the code (VG3).
  - Found during verification, outside the triage counts: `op run` masking hid the readable access key in the runtime logs. The fix is `--no-masking` in the unit ExecStart and the README.
- **Deferred (1):** B6. A failed `op run` restart-loops the unit every 5 s with no StartLimit. Severity low; this is the 1.3 template, to be settled when 1.7 installs the unit.
- **Rejected, with reasons:**
  - Old botocore TypeError and malformed Config or endpoint (B2 / E1): the pinned runtime builds this Config live.
  - No startup credential probe (B3): adds a call and an exit path for an unlikely fault.
  - ClientError not classified (B4 / E2): a credential or policy fault is the service's, so a retryable `failed` is correct.
  - Retry timing against ack_wait (B7): inline is capped at 512 KiB, progress is sent per object, and the ledger answers redeliveries.
  - Scope probe covers only `share` (B9): IAM is default-deny, and the live policy equals the committed file.
  - Unexercised live paths (B10): covered by the fake-S3 pipeline tests.
  - Evidence detail (B11 / VGO2): no secrets, and the snapshot is the rollback record.
  - `candystore_row`, network crashes and early return in the proof (B12 / E5 / E6 / E7 / VGO1): an operator tool that fails loudly.
  - `--no-masking` in the proof (B13): it prints no secret.
  - Metrics (B16): belong to 1.5.
  - Truncated or repeated continuation token (E3): S3 and MinIO always send the token.
  - Private `_opener` patch (VGO3): works, and making it injectable adds surface.
  - Unit path never exercised (A4): the unit stays a template until 1.7.
  - False (6):
    - boto3 dependency missing (B1);
    - A superseded on re-run (B8);
    - reply without a state (E8);
    - schemas smoketest unevidenced (A2);
    - policy equality unevidenced (A3);
    - real boto3 never exercised (A5).

**Follow-up review recommended: false.** No high entry was patched (patched: high 0, medium 1, low 4), and the medium patch adds tests only.

**Verification (2026-12-04, after the patches).**
- `python3 -m pytest tests -q -p no:cacheprovider`: 212 passed.
- The boundary grep printed nothing.
- `mise run smoketest:schemas`: exit 0.
- `op run --no-masking --env-file ops/systemd/artifact-service/artifact-service.env.op -- python3 ops/live/artifact-service-store-proof.py`, with the runtime in the foreground on real storage: 46/46 and exit 0, run twice (once by the dev pass, once again in review). It covers:
  - A (2 files, non-ASCII): published; the anonymous GETs match sha256, Content-Type, charset and Cache-Control; fact `12dd96f9-7ce8-5ba5-99d5-a0e0faf69601` is in Candystore.
  - A2 (1 file): published; the stale key returns 404 after prune; fact `b1d4e070-b1b3-52e8-a682-9d45e25eb1db` is in Candystore.
  - Late resend of B: answered `superseded`, and A2's objects stay live.
  - Scope: a put to `share` is denied, and the service access key is not the `delo` alias's.
- `mc admin user info delo artifact-service --json`: enabled, with policy `artifact-service-projects-rw`. The canonicalized live policy equals the committed file.
- The runtime is stopped. `systemctl --user status bloodbank-artifact-service` reports the unit as not found, so it is neither installed nor enabled.

**Residual risks.**
- Bloodbank commits 7ae4f59, 52266df and the spec commit are local by design; the orchestrator lands main.
- The proof leaves real, verified objects under `projects/bloodbank/2026-12-04/artifact-service-store-proof/`, and its rows stay in the real ledger and in Candystore.
- A wrong or rotated credential shows up only as nak retries that end in `failed` with a dead letter, because no startup probe exists.
- The verifier's chunked hashing of a large object is proven only by unit tests; the live objects were small.
