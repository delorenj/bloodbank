---
title: 'Story 1.5: artifact-service policy, hubs and metrics'
type: 'feature'
created: '2026-12-04'
baseline_revision: 'e104cc477745ca15fabbb65141af378eb91906ed'
status: 'done'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-1-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-1-4-inline-store-to-minio.md'
warnings: ['oversized', 'multiple-goals']
deferred:
  - summary: >-
      The content-policy patterns inherited verbatim from publish.py miss case variants (.ENV, ID_RSA, Credentials.json, x.PEM), armored PGP private-key blocks and other credential formats (.p12, .pfx, .npmrc, .netrc, .htpasswd, id_dsa, .kdbx, PuTTY .ppk).
    evidence: |-
      Pre-existing: publish.py REFUSE_FILES / KEY_MATERIAL (lines 61-62) have the same gaps today, and story 1.5 AC1
      requires the service to behave exactly like the legacy path (moved, not copied; parity-tested). Widening the
      rules is a policy change: make it once in artifact_service/policy.py (append to DEFAULT_RULES or widen the
      patterns with re.IGNORECASE and a PGP alternative) and either mirror it in publish.py with the parity tests
      updated, or land it after story 5.5 deletes the legacy copy.
    location: >-
      services/artifact-service/artifact_service/policy.py:37-38
    severity: low
  - summary: >-
      Hub page hrefs are HTML-escaped but not URL-quoted, so an entry path containing '#', '?', '%' or a space yields a broken link (the reply's index URLs are quoted, the page links are not).
    evidence: |-
      Pre-existing: publish.py build_indexes renders the same href (html.escape only), and story 1.5 AC2 requires
      byte-identical hub output to the legacy path (golden fixture plus live parity). Artifact names are slug-safe
      (^[a-z0-9][a-z0-9._-]*$) but entry paths are only safe_path. Fix in hubs.render_day by quoting name/entry in
      the href, deliberately regenerating tests/fixtures/hubs/*.html, once parity with the legacy renderer no
      longer binds (story 5.5) or with publish.py changed in the same commit.
    location: >-
      services/artifact-service/artifact_service/hubs.py:render_day
    severity: low
---

<intent-contract>

## Intent

**Problem:** The live service accepts every byte (`AllowAllPolicy`), never rewrites the day and project hub pages (`Ports.hubs` is None), and its textfile has no command counters, so moving a producer onto the command would publish credential files, leave the hubs stale and hide what the service did.

**Approach:** Move the content rules (`REFUSE_FILES`, `KEY_MATERIAL`) into `artifact_service/policy.py` and the hub renderer (`PAGE`, day/project rows) into `artifact_service/hubs.py`, byte-identical to `publish.py` for the same listing. Wire both into `run`, with the hub token from an `op://` ref. Add the AD-20 command metrics (state/kind/host labels only) and a log guard so journald never carries a token, an inline body or a presigned URL. One level up: the policy is a rule list every producer passes through (2.3 adds `internal_link` as one rule), the hub writer works over any store that lists objects (every project, every producer, never per client), and the log guard and metrics cover every command kind and host the service will ever carry.

## Boundaries & Constraints

**Always:**
- `policy.py` and `hubs.py` are stdlib-only. Runtime imports (nats-py, boto3) stay in `adapters/`. Tests run without them.
- Policy semantics equal `publish.py guard()`: `REFUSE_FILES` is matched against the basename of each file `path`, and `KEY_MATERIAL` is searched in the materialized bytes when they are under 5,000,000 bytes. The first file in manifest order wins, and the credential-name check comes before the key check for that file. Codes: `credential_file`, `key_material`. Messages are relative-path only, like `refusing to make <path> public: it looks like a credential file`.
- Policy runs where the pipeline already calls it (after materialize, before write). A refusal is `rejected` with nothing written, no prune, no hub rewrite and no fact.
- Hub output bytes equal `publish.py build_indexes()` for the same listing: same `PAGE` template, rows, sort and meta text. Listing rows use mc's `lastModified` form: Go RFC 3339 with nanoseconds, in the service's local time zone, trailing fraction zeros stripped, `Z` for UTC. Keys are `<slug>/<url_date>/index-<hub>.html` and `<slug>/index-<hub>.html` in the host's bucket, written with `contract.content_type_for("text/html")` and the store's Cache-Control. The returned URLs are quoted like `contract.entry_url`.
- Hubs run only for `minio-projects` with `options.index` true. The pipeline makes the rewrite best effort and serial per project; that code is unchanged.
- Hub token from env `ARTIFACT_SERVICE_HUB_TOKEN`. It must match `[0-9a-f]{12,64}`, and the env file carries `op://DeLoSecrets/osv2ikrkqowlquv6vkyn3xx6au/credential` (vault item "Artifacts hub token", the same token legacy publish.py uses). Real storage with the token missing or malformed exits 2 before NATS or the ledger is touched. `--fake-storage` without a token runs with no hubs. The token never enters `Settings`, logs or errors.
- Metrics (AD-20) go into the existing 30 s textfile: `artifact_service_commands_total{state,kind,host}` (counter), `artifact_service_command_seconds_sum/_count{kind}`, and `artifact_service_last_success_timestamp` (published or duplicate). These keep the existing label-free gauges. Count only answered, non-replayed outcomes. Label values come from closed sets, and anything else becomes `unknown`. No other label name ever appears.
- A logging filter on the service's root handler redacts the S3 secret key, the hub token, any share token value present in the env, and presigned query parameters (`X-Amz-Signature`, `X-Amz-Credential`, `X-Amz-Security-Token`) from every record. The `botocore`, `boto3`, `urllib3`, `s3transfer` and `nats` loggers are clamped to WARNING whatever `LOG_LEVEL` is (botocore DEBUG prints request bodies).

**Never:**
- Change `publish.py` behavior. The legacy path keeps its own `guard`/`build_indexes` until 5.5. Only a comment pointing at the canonical service copy is allowed.
- Add the share `internal_link` lint (story 2.3), new reply fields, schema or `core/validate.py` changes.
- Install or enable the unit, or leave a runtime running after the proof. Never write `sprint-status.yaml`, call `/usr/bin/op` or print a secret.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Credential name | file `.env`, `deploy/.env.prod`, `id_rsa.pub`, `x.pem`, `credentials.json`, `.s3cfg`, `.pgpass` | `rejected` `credential_file`; no put, no fact; ledger row final | final |
| Key material | `notes.txt` holding an OpenSSH private-key header line | `rejected` `key_material`; nothing written | final |
| Near miss | `environment.md`, `keys.txt`, `public-key.pem.txt` without a BEGIN line | `published` | none |
| Hub rewrite | page published, index on, other artifacts that day | day + project hubs rewritten; reply `indexes` carries both URLs | hub error → reply without `indexes`, still `published` |
| index false / share | `options.index: false` | no hub write, no `indexes` | none |
| Golden | fixed mc-style listing | service bytes == committed fixture == `publish.py` render | none |
| Missing hub token | real storage, `ARTIFACT_SERVICE_HUB_TOKEN` unset or not hex | exit 2, message names the env var, no NATS/ledger | permanent |
| Metrics | published, rejected-before-validation, replayed | counter rows `{state,kind,host}`; unknown kind/host for invalid; replay not counted | none |
| Log scrub | transient error whose text carries the secret, token or a presigned URL | log line redacted | none |

</intent-contract>

## Code Map

- `services/artifact-service/artifact_service/pipeline.py` -- `Policy.check(view, items) -> Refusal|None` (130-133), `Hubs.rewrite(view) -> dict|None` (136-140), `_rewrite_hubs` (464-481: host/index gate, project lock, best effort, shape check), policy call (349-351). `Outcome` (170-177) gains optional `kind`/`host` set wherever a `view` exists; nothing else changes.
- `services/artifact-service/artifact_service/fake_storage.py` -- `AllowAllPolicy` stays for tests. `MemoryStore` gains `list_objects(host, prefix)` that returns `(key, datetime)` with the put time.
- `services/artifact-service/artifact_service/adapters/s3_store.py` -- `list_keys` pagination (68-82). Add `list_objects` (same loop, `LastModified`), and keep `CACHE_CONTROL` and `BUCKETS`.
- `services/artifact-service/artifact_service/contract.py` -- `content_type_for` (135), `entry_url` quoting (143-149), `CommandView.slug/url_date/host/index/files` (196-246), `FileSpec.path`.
- `services/artifact-service/artifact_service/metrics.py` -- `render(snapshot)` with label-free `_GAUGES`. Extend it, and keep `write_textfile`/`remove_textfile`.
- `services/artifact-service/artifact_service/adapters/nats_bus.py` -- `Runtime.__init__(settings, ledger, store, verifier, policy)` (160), `Ports(...)` (187-192), `_handle` (264-272, time and record here), `_write_metrics` (274-291).
- `services/artifact-service/artifact_service/__main__.py` -- `_run` (63-102): add the hub token check next to the S3 credential check, plus `logging.basicConfig` and the guard. Update the docstring exit 2.
- `services/artifact-service/tests/conftest.py` -- `make_command(files=...)`, `FakeStore`, `FakeBus`, `FakePolicy`, rig `r`. `tests/test_main.py:166-235` -- the `wired` fixture and the env-file test, which need the hub ref and `Runtime(..., hubs=...)`.
- `~/code/skillex/all-skills/artifacts/scripts/publish.py` -- `REFUSE_FILES`/`KEY_MATERIAL` (61-62), `guard` (122-127), `PAGE` (244-259), `hub_token` (265-277), `build_indexes` (280-323; `listing()` rows `{key, lastModified}` relative to the listed prefix), `url_for` (207). Parity tests import it read-only and skip when it is absent.
- `ops/live/artifact-service-store-proof.py` -- the precedent for the new proof (envelope build, `js.publish` with `Nats-Msg-Id`, reply wait, anonymous GET, Candystore check).
- `ops/systemd/artifact-service/artifact-service.env.op` -- add the hub ref.
- Live facts: vault item `osv2ikrkqowlquv6vkyn3xx6au` field `credential` equals `~/.config/artifacts/hub-token` (checked without printing it). `mc ls --json` `lastModified` example: `2026-11-21T14:33:36.22-05:00`.

## Tasks & Acceptance

**Execution:**
- `services/artifact-service/artifact_service/policy.py` -- `REFUSE_FILES`, `KEY_MATERIAL`, `KEY_SCAN_LIMIT = 5_000_000`, `ContentPolicy.check` returning the first `Refusal`. Rules are an ordered tuple so 2.3 appends one.
- `services/artifact-service/artifact_service/hubs.py` -- `PAGE` (verbatim), `HUB_TOKEN_RE`, `HubConfigError`, `mc_time(dt, tz=None)`, `render_day(project, day, hub, rows) -> bytes`, `render_project(project, hub, rows) -> bytes`, and `StoreHubs(store, hub_token, public_base, tz=None).rewrite(view)` (list, render, put the day then the project hub, return both URLs).
- `services/artifact-service/artifact_service/metrics.py` -- `CommandStats` (thread-safe `record(state, kind, host, seconds, now)`, `snapshot()`), closed label sets, and render of the counter, summary and last-success gauge. Escape label values.
- `services/artifact-service/artifact_service/logscrub.py` -- `RedactingFilter(secrets)` plus `install(env)`, which attaches the filter to the root handlers and clamps the third-party loggers.
- `services/artifact-service/artifact_service/ledger.py` -- `last_success_time() -> str | None` (newest `updated_at` over `published`/`duplicate` rows) to seed the last-success gauge.
- `services/artifact-service/artifact_service/pipeline.py`, `fake_storage.py`, `adapters/s3_store.py`, `adapters/nats_bus.py`, `__main__.py` -- the wiring described in the Code Map. `run` passes `ContentPolicy()` and `StoreHubs` (or None in fake mode without a token).
- `services/artifact-service/tests/test_policy.py`, `test_hubs.py` (golden fixtures under `tests/fixtures/hubs/` generated once from `publish.py` render, plus a live-parity test that skips without publish.py), `test_metrics.py`, `test_logscrub.py` and `test_main.py` -- cover every I/O row. Add pipeline-level tests with the real `ContentPolicy` and `StoreHubs` over the fake store (nothing written on refusal, `indexes` in the reply, hubs list the new artifact). Add parity tests asserting `policy.REFUSE_FILES/KEY_MATERIAL.pattern` and `hubs.PAGE` equal publish.py's.
- `ops/systemd/artifact-service/artifact-service.env.op` and the unit comments -- add the hub ref.
- `ops/live/artifact-service-policy-hubs-proof.py` -- the proof runs with the runtime up and stores its transcript under `ops/live/evidence/artifact-service-1-5/`. It publishes a real page with index on, then checks: the reply is `published` with `indexes`; the anonymous day and project hub bytes equal the legacy `publish.build_indexes` render for the current listing, captured by patching its `upload_bytes` and using the `delo` read listing; the hubs list the page. It then sends a `.env` file command and a key-material command: both `rejected` with their codes, and the would-be URLs return 404. It prints ids, states and digests only.
- `services/artifact-service/README.md`, `~/code/skillex/all-skills/artifact-service/SKILL.md` (status row 1.5), and a comment in `~/code/skillex/all-skills/artifacts/scripts/publish.py` above `REFUSE_FILES` and `PAGE` -- commit and push skillex.

**Acceptance Criteria:**
- Given `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider`, then all tests pass, and the boundary grep `grep -rnE "^\s*(import|from) (nats|boto3)" services/artifact-service | grep -v artifact_service/adapters/` prints nothing.
- Given the runtime started with `op run --no-masking --env-file ops/systemd/artifact-service/artifact-service.env.op -- python3 -m artifact_service run`, when the proof runs, then it exits 0 with every check passing, and its transcript is saved.
- Given the runtime has run for at least 65 s, then `artifact-service.prom` was rewritten at least twice about 30 s apart, and every label in it is one of `state`, `kind`, `host`.
- Given the runtime's captured stderr from the proof run, then a grep finds no hub token, no S3 secret, no inline data from the proof commands and no `X-Amz-Signature`.
- Given the proof is finished, then no artifact-service runtime is running, and the unit is neither installed nor enabled.

## Spec Change Log

## Review Triage Log

### 2026-12-04 — Review pass
- verdicts: 34 findings — high 0, medium 0, low 22, false 12, maybe-false 0
- findings:
  - `[low]` `[patch]` (blind) `test_hubs_run_after_prune_and_before_the_commit` asserts nothing (filters out "commit", then asserts the last entry is not "commit") — rewritten: hub puts are tagged in the shared event log; the test asserts day hub before project hub, both after the last verify/list/delete, and the project hub before the ledger `commit`.
  - `[low]` `[defer]` (blind) `REFUSE_FILES` is case-sensitive (.ENV, ID_RSA, x.PEM publish) — pre-existing: publish.py has the identical pattern and AC1 demands legacy-identical behavior; deferred (policy widening belongs in one change to both copies or after 5.5).
  - `[low]` `[defer]` (blind) `KEY_MATERIAL` misses PGP private key blocks and other credential formats — same root cause and route as the case-sensitivity row (inherited rule set).
  - `[false]` `[reject]` (blind) Files over 5,000,000 bytes skip the key scan — unreachable today: the contract caps a serialized command at 512 KiB, and any `ref` file is answered `failed` (`staging_unavailable`) before policy runs; it becomes reachable with staging in epic 2 (noted under residual risks).
  - `[false]` `[reject]` (blind) The hub token leaves the service in replies, the ledger and probably Candystore — by design (spine: hub URLs travel only in replies, on the operational stream); Candystore ingests no `rpy` subjects (AD-19) and the ledger is a 0600 local file; the "never in logs or errors" claim is about logs, which the scrub and leak check cover.
  - `[low]` `[defer]` (blind) Hub hrefs are not URL-quoted — pre-existing legacy rendering, and AC2 requires byte-identical output; deferred with how to settle it.
  - `[low]` `[reject]` (blind) The golden fixture freezes legacy cosmetic quirks ("1 files", raw-string sort) — AC2 requires output identical to today's publish.py; changing it would break the parity the story exists to prove.
  - `[low]` `[reject]` (blind) Implicit time zone, duplicated `HUB_BUCKET`, no host guard in `StoreHubs` — the service runs on the same box and zone as mc's listing; the pipeline only calls hubs for `minio-projects` (`_rewrite_hubs` gate); importing the adapters' bucket map would couple stdlib `hubs.py` to `adapters/`.
  - `[false]` `[reject]` (blind) A hub failure leaves no trace — `pipeline._rewrite_hubs` logs `hub rewrite failed for <command_id> (<ExceptionType>)` at WARNING and the reply omits `indexes`; a hub-failure counter is not in AD-20.
  - `[false]` `[reject]` (blind) Two commands for one project can race the list-then-put — hub rewrites run under `Pipeline._project_lock(slug)` in the single service process; whole-project listing is exactly what legacy `build_indexes` does.
  - `[low]` `[reject]` (blind) Metrics lump rejection codes, naks are not counted, no alert rule — AD-20 fixes the label set to state/kind/host (a `code` label is out of contract); alerting lands with story 5.6.
  - `[low]` `[reject]` (blind) A missing hub token takes the whole service down (exit 2) — deliberate: degrading silently would leave every producer's hubs stale; the token is an `op://` ref resolved at start and rotation updates the vault item.
  - `[low]` `[patch]` (blind) `runtime-stderr.log` is cited as evidence but is not committed — `leak-check.txt` and the README now say the log was kept local (logs are never committed) and list the exact grep commands that produced the counts (secrets read with `op read`, never written).
  - `[low]` `[reject]` (blind) The live proof writes real artifacts and hubs, can race a concurrent publish, and parity tests skip without publish.py — the proof is an operator tool whose objects are real verified artifacts (1.4 precedent); a race fails loudly and is re-run; on this host no test skipped (`-rs` showed none).
  - `[low]` `[reject]` (edge) A large project's listing could outlast `ack_wait` — a redelivery of an in-flight `command_id` is acked away without work (AD-12); the bloodbank project (~700 objects) lists in one page; adding progress plumbing into the hub port adds surface.
  - `[false]` `[reject]` (edge) `StoreHubs.rewrite` with a `minio-share` view writes token-named hubs into share — `_rewrite_hubs` returns early unless `view.host == "minio-projects"`, the only caller.
  - `[low]` `[reject]` (edge) A zero-byte folder-marker key would render an empty entry — identical to legacy; the service never writes a marker key.
  - `[false]` `[reject]` (edge) Padding a key file to 5 MB bypasses the key rule — same refutation as the blind 5 MB row (512 KiB inline cap).
  - `[low]` `[defer]` (edge) Case variants and PGP blocks pass the policy — grouped with the blind case-sensitivity row (inherited rule set).
  - `[low]` `[reject]` (edge) Counter series are not pre-seeded at 0, so `increase()` misses the first event — pre-seeding 5x6x3 combinations adds 90 idle series; the standard textfile pattern accepts this.
  - `[false]` `[reject]` (edge) Unrecoverable payloads are acked but never counted — nothing is answered (no reply), and the spec counts answered, non-replayed outcomes only.
  - `[false]` `[reject]` (edge) `MAX(updated_at)` compares mixed-precision strings — `contract.iso()` always writes `%Y-%m-%dT%H:%M:%SZ` (no fraction), so string order is time order.
  - `[low]` `[reject]` (edge) A handler added after `install()` or a non-propagating logger bypasses the scrub — no code path adds handlers after start; nats-py and botocore log through propagation; `install` runs right after `basicConfig`.
  - `[low]` `[reject]` (edge) The proof aborts without a summary when mc or `build_indexes` fails — an operator tool that fails loudly (1.4 precedent).
  - `[low]` `[reject]` (edge) The proof's byte check can fail on a concurrent publish to the project — grouped with the blind proof row; re-run.
  - `[false]` `[reject]` (edge) A reply without `data.state` crashes the wait loop — only the service publishes on `bloodbank.rpy.project.artifact.create`, and the reply schema requires `data.state` (same refutation as 1.3/1.4).
  - `[false]` `[reject]` (edge) Per-command share tokens are not redacted from logs — share writes are refused (`host_unavailable`) until 2.3, the service never logs a body or key, and story 2.3's AC2 adds the journald token scan.
  - `[low]` `[reject]` (edge) A crash between commit and ack leaves that command uncounted — rare, and process counters reset on restart by design (Prometheus handles resets).
  - `[low]` `[patch]` (verification gap) The dead-lettered `failed` outcome's `kind`/`host` are never asserted — `test_exhausted_retries_reply_failed_and_dead_letter` now asserts `(outcome.kind, outcome.host) == ("page", "minio-projects")`.
  - `[low]` `[patch]` (verification gap, other) The hub ordering test is vacuous — grouped with the blind row; fixed.
  - `[false]` `[reject]` (intent) The spec frontmatter is not final and the spec is untracked — finalized to `done` and committed in this step.
  - `[false]` `[reject]` (intent) The skillex SKILL.md row and publish.py comments may not be pushed — `~/code/skillex` is at `3939ee2` == origin/main and `all-skills` `9da489b` is pushed (`git status -sb`: `main...origin/main`).
  - `[low]` `[patch]` (intent) `runtime-stderr.log` is gitignored, so committed evidence omits it — grouped with the blind evidence row; fixed by rewording.
  - `[low]` `[reject]` (intent) Live acceptance is reachable only through the recorded proof transcript — CI cannot reach live MinIO/NATS; the committed transcript is the story's DoD evidence, as in 1.3 and 1.4.

## Design Notes

- **Hub bytes, not headers.** Legacy hubs are served as `text/html` (mc cannot carry charset) and rely on `<meta charset>`. The service stores the same bytes with `text/html; charset=utf-8`. Parity is judged on bytes.
- **Time format is the parity hinge.** `meta` shows `lastModified[11:16]` and rows sort by the raw string, so `mc_time` must reproduce mc exactly:
  ```python
  local = dt.astimezone(tz)                      # tz None -> system zone (EST/EDT on big-chungus)
  frac = f"{local.microsecond:06d}".rstrip("0")
  off = "Z" if not local.utcoffset() else local.strftime("%z")[:3] + ":" + local.strftime("%z")[3:]
  return local.strftime("%Y-%m-%dT%H:%M:%S") + (f".{frac}" if frac else "") + off
  ```
- **Metrics are process counters.** Prometheus handles resets. The last-success gauge is seeded at start from the ledger (its newest `published`/`duplicate` `updated_at`), so a restart does not look like a stall.

## Verification

**Commands:**
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass.
- `grep -rnE "^\s*(import|from) (nats|boto3)" services/artifact-service | grep -v "artifact_service/adapters/"` -- expected: no output.
- `mise run smoketest:schemas` -- expected: exit 0.
- `op run --no-masking --env-file ops/systemd/artifact-service/artifact-service.env.op -- python3 ops/live/artifact-service-policy-hubs-proof.py` (runtime up) -- expected: exit 0.

## Auto Run Result

**Status: done.** Every acceptance criterion could be done by an agent: the hub-token vault item already existed (`osv2ikrkqowlquv6vkyn3xx6au`, equal to the legacy token) and the live proof ran in the foreground. No `operator_actions` are owed.

**Summary.** The service now enforces the content policy, rewrites the hubs and exports its command metrics.
- **Policy:** credential-named files and private-key material are refused (`rejected`, `credential_file` / `key_material`) before anything is written. The rules are an ordered list in `policy.py`, parity-tested against publish.py's.
- **Hubs:** with `options.index`, the service rewrites the day and project hub pages in bytes identical to legacy `publish.py build_indexes` (golden fixture plus live check). The token comes from an `op://` ref, and the reply carries both `indexes` URLs.
- **Metrics:** the textfile gains `artifact_service_commands_total{state,kind,host}`, `artifact_service_command_seconds_sum/_count{kind}` and `artifact_service_last_success_timestamp` (seeded from the ledger). Labels come from closed sets.
- **Logs:** a redacting filter on the root handlers strips the S3 secret, the hub token, share tokens and presigned `X-Amz-*` parameters, and the boto/urllib3/nats loggers are clamped to WARNING.

One level up:
- Every producer that moves onto the command gets the same refusals and hubs with no client code.
- Story 2.3 adds `internal_link` as one appended rule.
- `StoreHubs` serves any project over any store that lists objects.
- The log guard and metrics cover every kind and host the service will carry.

**Files changed (since `e104cc477745ca15fabbb65141af378eb91906ed`; commit `268301e5122a43500ab9e588f0232cb3a64e1dee` plus the review commit).**
- `services/artifact-service/artifact_service/policy.py` (new): `ContentPolicy`, `REFUSE_FILES`, `KEY_MATERIAL`, `KEY_SCAN_LIMIT`.
- `services/artifact-service/artifact_service/hubs.py` (new): `PAGE`, `mc_time`, `render_day`, `render_project`, `StoreHubs`, `check_token`.
- `services/artifact-service/artifact_service/logscrub.py` (new): `RedactingFilter`, `install`.
- `services/artifact-service/artifact_service/metrics.py`: `CommandStats` and rendering of the counter, summary and last-success series.
- `services/artifact-service/artifact_service/ledger.py`: `last_success_time()`.
- `services/artifact-service/artifact_service/pipeline.py`: `Outcome.kind/host`.
- `services/artifact-service/artifact_service/fake_storage.py` and `adapters/s3_store.py`: `list_objects`.
- `services/artifact-service/artifact_service/adapters/nats_bus.py`: hubs port, metrics recording, last-success seed.
- `services/artifact-service/artifact_service/__main__.py`: hub-token check (exit 2), policy, hubs and log guard wiring.
- `services/artifact-service/tests/`: `test_policy.py`, `test_hubs.py` and `test_logscrub.py` are new. The metrics, main, nats-adapter, s3-store, pipeline and conftest tests are extended. Golden fixtures live in `tests/fixtures/hubs/`.
- `ops/systemd/artifact-service/artifact-service.env.op` gets the hub ref; the unit file's comments are updated.
- `ops/live/artifact-service-policy-hubs-proof.py` (new); `ops/live/evidence/artifact-service-1-5/` holds the transcript, metrics samples and leak check.
- `services/artifact-service/README.md`.
- Outside bloodbank, pushed: skillex `all-skills` `9da489b` (artifact-service SKILL.md 1.5 status row; comments in publish.py pointing at the canonical service copies) and skillex `3939ee2` (gitlink bump).

**Review findings.** 34 findings: high 0, medium 0, low 22, false 12, maybe-false 0.
- **Patched (low):**
  - The vacuous hub-ordering test now asserts the real sequence (blind 1 / VG other).
  - The dead-lettered `failed` outcome's kind/host are now asserted (VG1).
  - The evidence and README no longer cite an uncommitted log, and they list the grep commands (blind 13 / intent 3).
- **Deferred (2, low, both pre-existing in publish.py and bound by parity):**
  - The inherited policy pattern set misses case variants, PGP keys and other credential formats.
  - Hub hrefs are not URL-quoted.
- **Rejected, with reasons:**
  - **Legacy parity required by AC1/AC2:** the golden quirks, the folder marker, and the 5 MB scan, which is unreachable at the 512 KiB inline cap.
  - **By design:**
    - hub URLs travel in replies only, and Candystore never ingests `rpy`;
    - a missing hub token exits 2;
    - AD-20 fixes the label set;
    - no counter pre-seeding;
    - a crash undercount is acceptable for per-process counters.
  - **Guarded elsewhere:** the project lock serializes hub rewrites; the pipeline host gate keeps share out of hubs; in-flight redeliveries are dropped; `iso()` uses a fixed format; share is refused until 2.3; only the service publishes replies.
  - **Operator-tool robustness of the proof:** it fails loudly and is re-run.
  - **No handler is added after `install()`.**
  - **Live acceptance can only be shown by the committed transcript.**
  - **Spec process rows:** the frontmatter is finalized here, and skillex is pushed.

**Follow-up review recommended: false.** No high or medium entry was patched (patched: high 0, medium 0, low 3).

**Verification (2026-12-04).**
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider -rs`: 311 passed, none skipped, so the publish.py parity tests ran. This held both before and after the review patches.
- The boundary grep printed nothing.
- `mise run smoketest:schemas`: exit 0, before and after the patches.
- Live proof: `op run --no-masking --env-file ops/systemd/artifact-service/artifact-service.env.op -- python3 ops/live/artifact-service-policy-hubs-proof.py`, with the runtime in the foreground on real MinIO/NATS (dev pass), gave 33/33.
  - Page `1be8ea15-…`: `published`, with `indexes`. The day and project hubs return 200 with `text/html; charset=utf-8` and `no-cache, no-transform`. Their bytes equal the legacy `build_indexes` render: day sha256 `45c1eeea…`, project `41914d72…`. The fact is in Candystore.
  - `deploy/.env.prod`: `rejected` `credential_file`.
  - `notes.txt` with a key header: `rejected` `key_material`.
  - Both would-be URLs return 404.
- The textfile was sampled three times about 30 s apart (runtime up 79 s). The only labels are `state`, `kind` and `host` (`metrics-samples.prom`).
- Leak check over the runtime stderr, transcript and metrics: 0 hub token, 0 S3 secret, 0 `X-Amz-Signature`, 0 inline data.
- The runtime was stopped (SIGTERM) and the textfile removed. `systemctl --user is-enabled bloodbank-artifact-service` reports not-found, so the unit is neither installed nor enabled.
- The review patches touch tests and evidence text only, so the live proof was not re-run.

**Residual risks.**
- The bloodbank commits are local by design (the clone is ahead/behind `origin/main`); the orchestrator lands main.
- The proof leaves real, verified objects under `projects/bloodbank/2026-12-04/artifact-service-policy-hubs-proof/`, their ledger rows and fact. It also rewrote the shared `bloodbank` hub pages, which is the same content legacy would write.
- The 5 MB key-scan limit becomes reachable once staging refs land (epic 2). Story 2.1/2.2 must decide whether oversized files are scanned in windows or refused.
- The hub token is mandatory with real storage. A wrong or missing vault ref stops the unit with exit 2, and it will not restart.
- Per-process counters reset on restart; the last-success gauge is seeded from the ledger.
