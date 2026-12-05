---
title: 'Story 4.1: Projector consumes project.artifact.published'
type: 'feature'
created: '2026-12-05'
status: 'done'
baseline_revision: '0eac473e3a6e426b2d4d753ab9664d0caa83a6c1'
review_loop_iteration: 1
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md'
  - '{project-root}/docs/event-naming.md'
warnings: ['oversized']
deferred:
  - summary: >-
      A republish of the same name and url_date with different bytes mixes versions in one vault folder (old index.html kept, new bytes at index-<sha8>.html, relative links resolve to the old siblings).
    evidence: |-
      The no-clobber and deterministic -<sha8> rules apply unchanged by epic AC3 and AD-16, so the sink never replaces its own earlier projection. The created input has always behaved this way for revisions. Owner decision needed: keep it, use a whole-folder <name>-<manifest8> sibling when any file conflicts, or let the sink replace files it wrote itself (tracked in projections).
    location: >-
      services/artifact-vault-projector/main.py Projector.commit_published / VaultWriter.write
    severity: medium
  - summary: >-
      Nested file-where-a-directory-is-needed substitution (a regular file named `assets` inside the artifact folder sends `assets/style.css` to `assets-<sha8>/style.css`) has no test; only the artifact-folder level is pinned.
    evidence: |-
      VaultWriter._walk substitutes every component from subst_from on (index >= subst_from), and commit_published passes subst_from = len(project_parts) + 1. TwoInputTests plants a clash only at the artifact folder itself; a regression to index == subst_from would pass every test and turn a nested clash into MappingError -> retry-exhausted hold. Review pass 2 verification-gap layer.
    location: >-
      services/artifact-vault-projector/test_published.py TwoInputTests (add a case with a pre-made file at <folder>/assets)
    severity: low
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
  - L239 `safe_filename`, L156 `_SAFE_NAME_RE` -- created input only. Do NOT use `_SAFE_NAME_RE` for the published input (it refuses `_static/`, `_next/` and non-ASCII names that artifact-service legitimately publishes, and its `$` lets a trailing newline through). Published manifest segments and the artifact name use the **published safe-segment rule** in Design Notes; unsafe = `unsafe-path` hold, never a fallback to "artifact".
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
- `services/artifact-vault-projector/main.py` (review loop 1 amendments, on top of the above):
  - Published safe-segment rule (Design Notes) replaces `_SAFE_NAME_RE` for manifest segments and the artifact name.
  - Hold superseding: when `reproject_iter` / its async twin / `--hold-retry` re-handle a held envelope and the result is a different durable terminal state (`held` with another `hold_kind`, or `deadletter`), resolve the original hold with `{"superseded_by": <new kind>}`, so a fact never has two unresolved holds and a mapped slug stops being rescheduled.
  - Retry exhaustion (published input only): naks back off, `delay = min(5 * 2**(num_delivered-1), 300)` from `msg.metadata.num_delivered`; when a published message's result is `error` and `num_delivered >= 10` (the consumer's `max_deliver`), record a durable hold `retry-exhausted` (reason = the error detail; no secrets) and ack. `--hold-retry` re-handles `retry-exhausted` holds like `fetch-mismatch`. Created-input behavior is unchanged.
  - `UrllibFetcher.fetch`: one `except` arm for the transient family (no duplicate arms).
- `services/artifact-vault-projector/test_published.py` -- new tests (pytest-runnable, fake fetcher, tmp vault) covering every matrix row, the URL builder against the fixture's `entry_url`, `url_date` vs `published_at` (America/New_York day rollover), held-then-mapped re-projection, and Runtime routing with fake msgs (published msg acked on projected/held/deferred, nak on transient error; created msg still routed to the old path). Review loop 1 additions:
  - `RuntimeConnectTests`: fake `nats.connect` + fake js recording `consumer_info` (raise not-found) and the `config` handed to `pull_subscribe`; assert per input `durable_name`, `filter_subject`, `ack_wait` (created 30, published 300) and `deliver_policy` (NEW by default, ALL with `backfill=True`); `inputs=("created",)` creates only the created durable; empty inputs raise `ValueError`.
  - Safe-segment rule: `_static/app.css`, `_next/x.js` and a non-ASCII file name are fetched and written; a segment with a newline or other control character, a backslash, `.`/`..`/empty, or a leading `.` is an `unsafe-path` deadletter with nothing written.
  - Hold superseding: unmapped -> mapped -> fetch-mismatch leaves exactly one unresolved hold (`fetch-mismatch`) and the slug is no longer in `held_slugs()`.
  - Retry exhaustion: a transient error at `num_delivered` 1 naks with delay 5, at 3 with 20; at 10 it records one `retry-exhausted` hold and acks; `--hold-retry` re-projects it once the fetcher succeeds. FakeMsg carries `metadata.num_delivered`.
  - No unused imports.
- `.bmad-loop/policy.toml` -- add a `[verify]` command running `cd services/artifact-vault-projector && /home/delorenj/.local/share/mise/installs/python/3.14.4/bin/python3.14 -m pytest -q -p no:cacheprovider .` so these tests gate the loop.
- `ops/systemd/artifact-vault-projector/artifact-vault-projector.service` -- document the two inputs and new env knobs (commented defaults); no behavioral change needed.
- `~/code/skillex/all-skills/artifact-service/SKILL.md` and `~/code/33GOD/33god-platform/components/artifact-service.yaml` -- record 4.1 status (vault sink consumes the fact for `minio-projects`; notes pending 4.2). Commit and push those repos (`git -C <repo> commit -- <paths>`; bump the skillex gitlink in its parent if that is the existing practice).
- Live proof -- from this clone, with the production mapping, vault root and state DB and `ARTIFACT_VAULT_INPUTS=published`, run `main.py --once` (creates the durable, or reuses the existing `bloodbank-artifact-vault-published` one), publish a small page through the service with `publish.py` under a mapped project, run `main.py --once` again, and paste the commands, output and the resulting vault folder listing (+ sha256 of a file vs the fact) into this spec under the Auto Run Result. Evidence files go under `ops/live/evidence/artifact-service-4-1/`. Review loop 1: re-run it with a fresh name (e.g. `vault-sink-proof-4-1b`) whose folder includes a `_static/app.css` file, and capture the **full, unabridged** `main.py --status` JSON output (no grep, no trailing empty headers) into the evidence; replace the attempt-1 evidence files rather than appending fragments.

**Acceptance Criteria:**
- Given the projector is running with default env, when a `project.artifact.published` fact for a mapped `minio-projects` artifact arrives, then its files appear byte-identical under `<mapped Projects/<Name>>/<url_date>/<name>/` and `--status` counts the projection.
- Given the old `artifact.created` durable is consuming in the same process, when both inputs deliver, then each keeps working and no vault path is written twice or overwritten.
- Given a real publish through artifact-service, when the clone's projector drains the published durable, then the folder exists in the DeLoDocs vault (live proof captured).

## Spec Change Log

### 2026-12-05 — review loop 1 (bad_spec)
- **Triggering findings:** (1) the Code Map told the implementer to reuse `_SAFE_NAME_RE` for published segments, so `_static/`, `_next/` and non-ASCII names that artifact-service legitimately publishes were dead-lettered, while a trailing newline slipped through `$` (blind hunter, edge-case hunter, intent auditor); (2) transient errors only naked with a fixed 5 s delay, so an outage longer than ~50 s exhausted `max_deliver=10` and lost the fact with no hold (edge-case hunter); (3) re-projecting a held fact into a different terminal state left the original hold unresolved (edge-case hunter, verification-gap); (4) nothing asserted the `ConsumerConfig` each input's durable is created with (verification-gap); (5) the live-proof evidence was trimmed and lacked the `--status` output (blind hunter, verification-gap).
- **Amended:** Code Map `_SAFE_NAME_RE` bullet; Tasks: a review-loop-1 amendment block for `main.py`, added test cases for `test_published.py`, and the live-proof re-run requirement; Design Notes: the published safe-segment rule and the `retry-exhausted` rationale. The intent-contract was not touched.
- **Known-bad state avoided:** real site folders permanently dead-lettered; control characters in vault file names; facts silently lost after a MinIO outage of about a minute; facts with two unresolved holds that keep `--status` red and re-fetch on every resolver sweep; a regressed durable filter or deliver policy passing every test.
- **KEEP (attempt 1 worked; re-derive from it, do not start over):** apply `_bmad-output/implementation-artifacts/spec-4-1-attempt-1.patch` first (`git apply`). It holds the whole attempt-1 code: the prepare/fetch/commit split with `PublishedPlan`/`FetchOutcome`, the `Fetcher` seam and `UrllibFetcher`, `object_url` mirroring `contract.entry_url`, `VaultWriter._walk` with `subst_from`/`subst_token` for file/folder clashes, `handle_async` and `reproject_aiter`, one `_pump` per input under `asyncio.gather`, `parse_inputs`, the `--plan` rules and docstring, the unit comments, the `policy.toml` verify line, and the 41 tests in `test_published.py`. Then make only the amendments above. Attempt 1's doc commits in skillex (946e334, gitlink b540e55) and 33god-platform (c8d9d88) already landed; update them only if the amendments change what they say. The `bloodbank-artifact-vault-published` durable already exists in production (NEW policy, drained up to the attempt-1 proof fact).
- **Baseline note:** the original story baseline was `142d4fe980bceac377d996ff6c77fafc8a079c1b`. Attempt 1 was commit `8a2089b`, and its code was reverted in the commit that records this entry.
## Review Triage Log

### 2026-12-05 — Review pass
- verdicts: 46 findings — high 0, medium 10, low 28, false 8, maybe-false 0
- attempt-1 patch saved at `_bmad-output/implementation-artifacts/spec-4-1-attempt-1.patch` (route: bad_spec loopback 1)
- findings:
  - `[false]` `[reject]` Repeated `--hold-retry` adds duplicate holds — `add_hold` ids are uuid5(`kind:event_id`) with `ON CONFLICT DO NOTHING`, so the same kind for the same fact never adds a row. The cross-kind case is real and logged separately (superseded holds).
  - `[false]` `[reject]` No `seen` re-check between prepare and commit crashes on the PK — `ProjectorState.record` is `INSERT OR IGNORE`, so a second commit of the same fact is a no-op, not an exception.
  - `[low]` `[reject]` `ack_wait` 300 s vs a batch of 8 handled serially — needs a slow multi-file fetch over 300 s on LAN MinIO; a redelivered copy then dedupes on `seen`. Rare and harmless, and the fix adds heartbeat machinery.
  - `[low]` `[reject]` Commit-phase file writes run on the loop thread — this is the chosen design (Design Notes), and the created input does the same; local writes of at most 64 MiB are short.
  - `[medium]` `[bad_spec]` The `unsafe-path` rule (`_SAFE_NAME_RE`) dead-letters `_next/`, `_static/` and non-ASCII names the service accepts — amended: published safe-segment rule in Design Notes, Code Map bullet replaced, tests added.
  - `[medium]` `[defer]` A republish under the same name and date mixes versions in one folder (`index.html` old, `index-<sha8>.html` new) — real, but it is the pre-existing no-clobber/`-<sha8>` rule the epic says must apply unchanged, and the created input has always behaved this way for revisions. Deferred for an owner decision.
  - `[low]` `[reject]` A short body without Content-Length and silent redirects — MinIO always sends Content-Length, so http.client raises IncompleteRead (transient). A wrong-bytes redirect fails the sha check. Recoverable with `--hold-retry`.
  - `[false]` `[reject]` The 60 s live criterion is not shown — that criterion belongs to story 4.3's AC. Story 4.1's DoD is "a real publish produces the folder in the vault", which the live proof shows.
  - `[low]` `[bad_spec]` Live-proof evidence is hand-trimmed: `--status` is missing or grepped — folded into the amended live-proof task (full unabridged `--status`, evidence replaced).
  - `[false]` `[reject]` Docs not finished: the skillex gitlink was uncommitted and the logs were empty — the gitlink was committed and pushed in this run (skillex b540e55), and the logs are filled by this review.
  - `[low]` `[reject]` The fetch URL is rebuilt from config instead of `entry_url` — the default equals the service's `DEFAULT_PUBLIC_BASE`, and drift surfaces as retryable `fetch-mismatch` holds. The `url_date or date_folder` part is false: `url_date` is schema-required for `minio-projects`.
  - `[medium]` `[bad_spec]` `Runtime.connect` and `_subscribe` untested (blind hunter test gap) — same root as the verification-gap finding; `RuntimeConnectTests` added to Tasks.
  - `[low]` `[reject]` `--plan` and `--status` output untested — informational output; a regression is visible on first use.
  - `[low]` `[reject]` "Sibling folder at any depth" untested — an in-fact file/folder clash needs a manifest that holds both `a` and `a/b`, which the service's duplicate checks make unlikely.
  - `[low]` `[reject]` No test for a nested symlink or a repeated failing `--hold-retry` — the symlink refusal is pre-existing `_walk` behavior, tested on the created path; a repeated failing retry is idempotent (the hold id is stable).
  - `[low]` `[reject]` The `published_at` fallback test patches `validate_envelope` — the fallback is unreachable for `minio-projects` until 4.2, so a direct unit test is the right size.
  - `[low]` `[reject]` `except (ContractViolation, Exception)` is redundant — it mirrors the created path verbatim and has no behavioral effect.
  - `[low]` `[bad_spec]` `UrllibFetcher.fetch` has two identical `except` arms — folded into the amendment block (one arm).
  - `[low]` `[reject]` `existing = b""` sentinel in `VaultWriter.write` — it works, and the alternative restructures tested code for style only.
  - `[low]` `[reject]` `_ensure_dir_walk` is now a one-line wrapper — the existing callers keep their name; no harm.
  - `[low]` `[bad_spec]` Unused `import copy` in `test_published.py` — folded ("no unused imports").
  - `[low]` `[reject]` Code Map line numbers are stale — the fix would only edit this spec.
  - `[low]` `[reject]` `deferred` facts have no counter — story 4.2 replaces deferral with notes on the next story; 4.3's parity leg measures the gap.
  - `[low]` `[reject]` Rolling back with `ARTIFACT_VAULT_INPUTS=created` leaves the published durable accumulating — the stream's 7-day `max_age` bounds it, and re-enabling resumes from it, which is the intended rollback.
  - `[medium]` `[bad_spec]` Transient errors exhaust `max_deliver` in about 50 s and the fact is lost with no hold — amended: exponential nak backoff plus a durable `retry-exhausted` hold on the last delivery.
  - `[low]` `[reject]` A transient 403 is treated as permanent — anonymous MinIO 403 means a policy denial, which is not transient, and the hold is retryable with `--hold-retry`.
  - `[medium]` `[bad_spec]` `_SAFE_NAME_RE.match` lets a trailing newline through `$` — same root as the safe-name finding; the new rule rejects every control character.
  - `[low]` `[reject]` A regular file at the date-folder component naks forever — a pre-existing created-path behavior; a file named `YYYY-MM-DD` in a project dir is not a realistic state. The new `retry-exhausted` hold makes it visible anyway.
  - `[low]` `[reject]` The deterministic sibling name is itself a directory — it needs a directory literally named `<stem>-<sha8><suffix>`; not met in practice.
  - `[medium]` `[bad_spec]` Re-projecting a held fact into a different terminal state leaves the original hold unresolved — amended: hold superseding.
  - `[low]` `[reject]` An exception mid `reproject_iter` or `--hold-retry` aborts the loop — the pre-existing iterator behavior. The Runtime caller logs and contains it, and a CLI failure is loud.
  - `[low]` `[reject]` An invalid `ARTIFACT_VAULT_FETCH_TIMEOUT_S` crashes startup — a loud failure on bad operator config is correct behavior. `0` is an operator error with an obvious log.
  - `[low]` `[reject]` Redirects are followed off-host — the sha256 check makes any foreign bytes a `fetch-mismatch`; the only exposure is an anonymous GET to a host MinIO redirected to.
  - `[low]` `[reject]` The NATS connection leaks when the second subscribe fails — the process exits and systemd restarts it; nothing persistent leaks.
  - `[false]` `[reject]` One failing pump hangs the process — `asyncio.gather` propagates the first exception out of `run()`, `asyncio.run` cancels the rest and the unit restarts, the same as the single-pump code before.
  - `[low]` `[reject]` Pointer-only facts are deferred before the mapping check, so unmapped videos are not held — notes and their mapping are story 4.2's scope (the intent excludes notes from 4.1), and 4.3 backfill covers facts without a row.
  - `[medium]` `[bad_spec]` `_next` and dotfile site folders are dead-lettered for good (edge-case hunter) — same root as the safe-name finding. Hidden segments stay unsafe by the intent-contract.
  - `[low]` `[reject]` A write error after N-1 files leaves a partial folder with no row — replay is idempotent, and the new `retry-exhausted` hold makes the final failure visible. Rare (symlink or race).
  - `[medium]` `[bad_spec]` `Runtime.connect` / `_subscribe` `ConsumerConfig` not asserted (verification-gap, pre-verified) — `RuntimeConnectTests` added to Tasks.
  - `[medium]` `[bad_spec]` unmapped -> mapped -> fetch-mismatch leaves the unmapped hold (verification-gap other) — same root as hold superseding.
  - `[low]` `[bad_spec]` The evidence `--status` is empty or grepped (verification-gap other) — same as the blind hunter's evidence finding.
  - `[low]` `[reject]` Projector tests run only through the bmad-loop `[verify]`, with no mise or CI task — the repo's existing pattern for this service; not caused by the story.
  - `[false]` `[reject]` The live proof is not the production daemon (intent auditor) — loop stories prove from the clone by convention. `ops/systemd/redeploy-landed.py` restarts the unit when the epic lands, so no human step is owed.
  - `[false]` `[reject]` No `operator_actions` (intent auditor) — nothing in 4.1 needs a human; the deploy is the landing script's job.
  - `[false]` `[reject]` The skillex gitlink is uncommitted (intent auditor) — committed and pushed (b540e55).
  - `[medium]` `[bad_spec]` `_next` and non-ASCII names are dead-lettered (intent auditor) — same root as the safe-name finding.

### 2026-12-05 — Review pass 2 (after loop-1 re-derivation)
- verdicts: 34 findings — high 0, medium 2, low 28, false 4, maybe-false 0
- findings:
  - `[medium]` `[patch]` Hold-kind cycling loses the fact (edge-case hunter): fetch-mismatch -> missing-target supersedes hold F; a later re-handle back to fetch-mismatch hit `add_hold`'s `ON CONFLICT DO NOTHING` on the resolved F while `settle_hold` resolved the current hold, so every hold ended resolved with no projection. Fixed: `add_hold` re-opens a resolved hold on conflict (`DO UPDATE SET resolution = NULL ... WHERE holds.resolution IS NOT NULL`); test `test_a_fact_cycling_back_to_a_superseded_hold_kind_reopens_it` fails without the fix.
  - `[low]` `[patch]` Segment length counted characters, not bytes (edge-case hunter + verification-gap): `'日' * 200` passed the rule and hit ENAMETOOLONG -> error -> retry-exhausted instead of an immediate `unsafe-path`. Fixed: `_MAX_SEGMENT_BYTES = 200` over `segment.encode("utf-8", "surrogatepass")`; CJK/accented boundary cases added to `test_unsafe_segment_rule_directly`.
  - `[medium]` `[defer]` Republish of the same name and date mixes versions (blind hunter) — carried from pass 1; owner decision, already in `deferred`.
  - `[low]` `[defer]` Nested substitution is unpinned (verification-gap) — added to `deferred` with the exact test to write.
  - `[low]` `[reject]` Truncated body becomes a permanent hold (blind + edge) — carried: MinIO always sends Content-Length, so http.client raises IncompleteRead (transient).
  - `[low]` `[reject]` Redirects are unconstrained (blind + edge) — carried: the sha256 check makes foreign bytes a `fetch-mismatch`.
  - `[low]` `[reject]` Deferred facts leave no durable trace (blind) — carried: 4.2 adds notes, 4.3 backfill re-projects every fact without a row.
  - `[low]` `[reject]` No per-fact fetch deadline vs `ack_wait` 300 / batch 8 (blind + edge) — carried: a redelivered copy dedupes on `seen`.
  - `[low]` `[reject]` An existing durable may have a smaller `max_deliver` than `MAX_DELIVER` (blind + edge, two rows) — the production durable `bloodbank-artifact-vault-published` was created by this code with `max_deliver` 10 (verified in loop 1); an operator-edited durable is out of scope.
  - `[low]` `[reject]` Permanent vault errors (symlink refusal, no slug) are retried as transient (blind) — carried shape: the `retry-exhausted` hold makes the end state visible; the created path behaves the same.
  - `[low]` `[reject]` `msg.metadata` failure falls back to delivered=1 (blind) — nats-py parses metadata from the JetStream reply subject; it does not raise for a JetStream message.
  - `[low]` `[reject]` Live evidence thinner than claimed / no new hold kinds exercised live / `--status` rc=1 (blind + edge) — carried: rc=1 comes from 63 pre-existing `unmapped` holds of other projects, the proof fact projected cleanly, and the new hold kinds are unit-tested by design.
  - `[low]` `[reject]` `policy.toml` hard-codes the interpreter path (blind) — matches the existing sidecar `[verify]` line; the loop policy is host-local.
  - `[low]` `[reject]` Code-quality nits: redundant `except`, `assert` under `-O`, long comment, `folder_path` from the first file (blind) — mirrors the created path; no behavioral effect (the artifact folder is above every nested substitution).
  - `[low]` `[reject]` `--hold-retry` blocks the loop and skips `unsafe-path` (blind) — a one-shot CLI with no pumps running; `unsafe-path` is a terminal deadletter by the intent-contract.
  - `[low]` `[reject]` Little observability for the new input (blind) — 4.3's parity `vault` leg is the measure; per-input metrics are not in 4.1's scope.
  - `[low]` `[reject]` Rollout/migration story incomplete (blind) — epic-4 context covers it: DeliverPolicy NEW + 4.3 backfill, overlap ends with 5.2.
  - `[false]` `[reject]` Frontmatter stale (blind) — `review_loop_iteration` counts loopbacks (one), and `baseline_revision` is the loop-1 revert commit per the Spec Change Log.
  - `[low]` `[reject]` One poison hold crashes `--hold-retry` (edge) — carried: a CLI failure is loud; the byte-length patch removes the ENAMETOOLONG trigger.
  - `[false]` `[reject]` `--hold-retry` crashes on an unmapped slug (edge) — the loop already skips `held_slug not in writer.mapping`.
  - `[low]` `[reject]` Category C* rejects ZWJ/ZWNJ and unassigned codepoints (edge) — the approved rule (Design Notes); such names are rare in on-disk filenames and land as a visible `unsafe-path` deadletter, never silently.
  - `[low]` `[reject]` `add_hold` raising on the last delivery kills the pump (edge) — sqlite locked/disk full is fatal for every path; the unit restarts loudly.
  - `[false]` `[reject]` `url_date` passing strptime but not `_DATE_RE` (edge) — the schema pins `url_date` to `^[0-9]{4}-[0-9]{2}-[0-9]{2}$`.
  - `[low]` `[reject]` Bad base URL or timeout config (edge) — carried: loud failure on bad operator config.
  - `[low]` `[reject]` A file named like the date folder (edge) — carried from pass 1.
  - `[low]` `[reject]` Two unresolved holds after a redelivery into another kind (edge) — needs a recreated durable or backfill (4.3 scope); `--hold-retry` settles them.
  - `[false]` `[reject]` Intent audit (intent auditor) — no defect: the diff implements the library capability with live proof; deploy is `ops/systemd/redeploy-landed.py`'s job, so no `operator_actions`.

## Design Notes

Why prepare/fetch/commit: the repo bans sync I/O in event handlers and the state DB connection is single-thread; fetching in a worker thread while every sqlite access stays on the loop thread satisfies both. A folder is all-or-nothing at the verify step (every file fetched and checked before the first write); a crash during the write step is safe because each file write is idempotent.

Why `deferred` (ack, no row) for pointer-only facts: 4.2 adds the note on the same branch, and 4.3's backfill re-projects every fact without a row, so nothing is lost; a hold would turn `--status` red for every video.

Why `fetch-mismatch` is a hold, not a nak: a location republished with other bytes, or deleted, never matches again; retrying only burns `max_deliver` and hides the gap. The hold keeps the envelope for a later `--hold-retry` style replay.

**Published safe-segment rule** (manifest path segments and `data.artifact.name`): a segment is unsafe when it is empty, `.` or `..`, starts with `.`, is longer than 200 UTF-8 bytes (filesystems cap names in bytes; review pass 2), or contains `/` (name only), `\` or any character whose `unicodedata.category` starts with `C` (control, format, surrogate, private, unassigned; this covers `\n`, `\x00`, `\t`). Everything else is accepted, including a leading `_`, spaces and non-ASCII letters. This mirrors what artifact-service accepts on the command (`core/validate.py` `_create_safe_path`: no control character, no backslash, no empty/`.`/`..` segment) plus the contract's "hidden is unsafe" row, so a fact the service published is only refused for a reason the vault really cannot hold.

Why `retry-exhausted`: JetStream stops redelivering after `max_deliver` without moving the message anywhere, so a MinIO outage longer than the nak budget would otherwise lose the fact to the vault silently with `--status` green. Exponential nak delays stretch the budget to roughly 25 minutes, and the final failure becomes a visible, retryable hold. A write failure after some files landed takes the same path; replay is safe because every file write is idempotent.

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

**Status: done.** No human-only action is owed: `ops/systemd/redeploy-landed.py` restarts `bloodbank-artifact-vault-projector.service` when the epic lands.

**Summary:** `services/artifact-vault-projector` gains a second input, a JetStream durable on `bloodbank.evt.project.artifact.published`. For `minio-projects` it fetches each manifest file by anonymous https GET in a worker thread, length- and sha256-checks all of them, then writes under `<mapped project>/<url_date>/<name>/` with the existing mapping, hold, no-clobber and `-<sha8>` rules. Pointer-only hosts are deferred to 4.2. Holds added: `fetch-mismatch`, `unsafe-path`, `retry-exhausted` (exponential nak backoff, hold on the last delivery), with hold superseding and re-opening so a fact never ends with every hold resolved and no projection. Both inputs run in one process (`ARTIFACT_VAULT_INPUTS`, default `created,published`). Belsky level: the fact-only fetch/verify/write path is the reference shape for every later sink, and it serves every producer basis.

**Files:** `services/artifact-vault-projector/main.py`, `services/artifact-vault-projector/test_published.py`, `ops/systemd/artifact-vault-projector/artifact-vault-projector.service` (comments), `.bmad-loop/policy.toml` (`[verify]`), `ops/live/evidence/artifact-service-4-1/01..06`, this spec, `epic-4-context.md`, `spec-4-1-attempt-1.patch`. Other repos (pushed): skillex `artifact-service/SKILL.md` 99d70d5 (+ gitlink 0576cd2), 33god-platform `components/artifact-service.yaml` 0c0fab4.

**Review:** two passes, one bad_spec loopback. Pass 1: 46 findings (10 medium) — amended spec and re-derived. Pass 2: 34 findings — 2 patched (hold re-open on kind cycling, UTF-8 byte segment limit), 2 deferred (republish version mixing, nested-substitution test), 30 rejected with reasons in the Review Triage Log. No high finding, so `followup_review_recommended: false`.

**Verification (after pass-2 patches):** projector `test_published.py` + existing: 90 passed, 18 subtests; sidecar `test_sidecar.py` 184 passed; `mise run smoketest:schemas` exit 0; agent-hooks 505 passed (1 deselected); `ops/live` parity OK. Both new pass-2 tests fail with the `main.py` fix stashed.

**Live proof:** `vault-sink-proof-4-1b` (with `_static/app.css`) published through artifact-service and projected from the fact alone into `Projects/Bloodbank/2026-12-05/vault-sink-proof-4-1b`; vault sha256 equals the fact manifest and the https GET (evidence `01..06`, full `--status` in `06`; its rc=1 is 63 pre-existing `unmapped` holds of other projects).

**Residual risks:** republish of the same name and date mixes versions in one folder (deferred, owner decision); live proof ran `--once` from the loop clone, the long-running unit picks the code up at landing; the 60 s end-to-end criterion is story 4.3's.

### Review loop 1 re-derivation (2026-12-05)

Applied `spec-4-1-attempt-1.patch`, then the amendments: published safe-segment rule (`unicodedata` category C*, backslash, `/`, hidden, empty, `.`/`..`, over 200 chars; `_static`, `_next`, non-ASCII accepted), hold superseding (`Projector.settle_hold`, used by `reproject_iter`, `reproject_aiter` and `--hold-retry`), exponential nak backoff plus a `retry-exhausted` hold on the last delivery (`MAX_DELIVER` = 10; `--hold-retry` re-handles it), one transient `except` arm in `UrllibFetcher.fetch`. Tests: `test_published.py` 89 passed (RuntimeConnectTests, safe-segment, superseding, retry-exhaustion added); sidecar 184 passed; agent-hooks 505 passed; `smoketest:schemas` exit 0; `ops/live` parity 49 OK. Docs: skillex 99d70d5 (+ gitlink 0576cd2), 33god-platform 0c0fab4.

Live proof (production mapping, vault root `~/code/DeLoDocs`, production state DB, `ARTIFACT_VAULT_INPUTS=published`, existing durable `bloodbank-artifact-vault-published` reused). Evidence files: `ops/live/evidence/artifact-service-4-1/01..06`.

#### 01-once-before

```
$ ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json ARTIFACT_VAULT_INPUTS=published ARTIFACT_VAULT_RESOLVE=off python3 services/artifact-vault-projector/main.py --once   # before the publish
2026-12-05 02:50:46,227 [artifact-vault-projector] INFO connecting nats://127.0.0.1:4222 inputs=published created=bloodbank-artifact-vault-projector@bloodbank.evt.project.artifact.created published=bloodbank-artifact-vault-published@bloodbank.evt.project.artifact.published
2026-12-05 02:50:46,229 [artifact-vault-projector] INFO subscribed; projecting
rc=0
```

#### 02-publish

```
$ publish.py /tmp/proof41b --name vault-sink-proof-4-1b --project bb
{
  "project": "bb",
  "project_source": "--project",
  "date": "2026-12-05",
  "name": "vault-sink-proof-4-1b",
  "files": 3,
  "entry_url": "https://s3.delo.sh/projects/bb/2026-12-05/vault-sink-proof-4-1b/index.html",
  "verified": 3,
  "ok": true,
  "state": "published",
  "command_id": "f3c14e29-003c-4a3d-b5b0-d6cee654e60d",
  "idempotency_key": "72ec7805-7ecc-5aee-9694-dc5d90a2a8f4",
  "event_ids": [
    "72ec7805-7ecc-5aee-9694-dc5d90a2a8f4"
  ],
  "date_index_url": "https://s3.delo.sh/projects/bb/2026-12-05/index-<hub-token>.html",
  "project_index_url": "https://s3.delo.sh/projects/bb/index-<hub-token>.html"
}
https://s3.delo.sh/projects/bb/2026-12-05/vault-sink-proof-4-1b/index.html
rc=0
```

#### 03-once-drain

```
$ (same env) python3 services/artifact-vault-projector/main.py --once   # drain after the publish
2026-12-05 02:50:57,456 [artifact-vault-projector] INFO connecting nats://127.0.0.1:4222 inputs=published created=bloodbank-artifact-vault-projector@bloodbank.evt.project.artifact.created published=bloodbank-artifact-vault-published@bloodbank.evt.project.artifact.published
2026-12-05 02:50:57,458 [artifact-vault-projector] INFO subscribed; projecting
2026-12-05 02:50:57,539 [artifact-vault-projector] INFO projection kind=projected :: written: 3 files at Projects/Bloodbank/2026-12-05/vault-sink-proof-4-1b (3 written)
rc=0
```

#### 04-vault-listing-and-sha

```
$ find /home/delorenj/code/DeLoDocs/Projects/Bloodbank/2026-12-05/vault-sink-proof-4-1b -type f | sort
./_static/app.css
./assets/style.css
./index.html

$ sha256sum of the vault files
6ab6960ba0ce4da2e08cb540c69f350ae08ca0234110cfa465a7cdf91076e0ef  index.html
ba789a2cc83d9609ed2e428e4bbe36241f4e256750dd7cf4f29534744d9ebf78  _static/app.css
b706cde03a18b296dff21c6bdbb1464b81a750f46c0c9e9c3f2d91199e82b26a  assets/style.css

--- anonymous https GET of the same objects
index.html 6ab6960ba0ce4da2e08cb540c69f350ae08ca0234110cfa465a7cdf91076e0ef  -
_static/app.css ba789a2cc83d9609ed2e428e4bbe36241f4e256750dd7cf4f29534744d9ebf78  -
assets/style.css b706cde03a18b296dff21c6bdbb1464b81a750f46c0c9e9c3f2d91199e82b26a  -
```

#### 05-fact-vs-vault

```
$ the fact read back from JetStream (BLOODBANK_EVENTS) and compared with the vault files
fact id 72ec7805-7ecc-5aee-9694-dc5d90a2a8f4 host minio-projects url_date 2026-12-05 origin.basis artifact_service stream seq 14447961
_static/app.css    fact sha256 ba789a2cc83d9609ed2e428e4bbe36241f4e256750dd7cf4f29534744d9ebf78 bytes 29 | vault sha256 ba789a2cc83d9609ed2e428e4bbe36241f4e256750dd7cf4f29534744d9ebf78 bytes 29 | match=True
assets/style.css   fact sha256 b706cde03a18b296dff21c6bdbb1464b81a750f46c0c9e9c3f2d91199e82b26a bytes 15 | vault sha256 b706cde03a18b296dff21c6bdbb1464b81a750f46c0c9e9c3f2d91199e82b26a bytes 15 | match=True
index.html         fact sha256 6ab6960ba0ce4da2e08cb540c69f350ae08ca0234110cfa465a7cdf91076e0ef bytes 128 | vault sha256 6ab6960ba0ce4da2e08cb540c69f350ae08ca0234110cfa465a7cdf91076e0ef bytes 128 | match=True
```

#### 06-status

```
$ (same env) python3 services/artifact-vault-projector/main.py --status   # full, unabridged
{
  "vault_root": "/home/delorenj/code/DeLoDocs",
  "mapping": {
    "bb": "Projects/Bloodbank",
    "33god": "Projects/33GOD",
    "greeninbetween": "Projects/green-in-between",
    "holocene": "Projects/Holocene",
    "flume": "Projects/Flume",
    "james-brennan": "Projects/james-brennan",
    "skillex": "Projects/skillex",
    "navi": "Projects/Navi",
    "transcription-queue": "Projects/HeyMa",
    "client-portal": "Projects/Client Portal",
    "deckard": "Projects/deckard",
    "delodocs": "Projects/ObsOps",
    "delonet": "Projects/DeLoNET",
    "dresscode": "Projects/dresscode",
    "earshot": "Projects/Earshot",
    "genesis": "Projects/Genesis",
    "gruvato": "Projects/gruvato",
    "infra": "Projects/Infrastructure",
    "milkshake": "Projects/Milkshake",
    "sidepiece": "Projects/Sidepiece",
    "slowburns": "Projects/SlowBurns",
    "ssbnk": "Projects/Ssbnk",
    "tiktoktrivia": "Projects/TikTokTrivia",
    "tolt": "Projects/TowerOfLostThings",
    "tonnybox": "Projects/tonnybox",
    "voxxy": "Projects/Voxxy",
    "wingman": "Projects/Wingman",
    "zshyzsh": "Projects/zshyzsh",
    "candybar": "Projects/Candybar",
    "candystore": "Projects/33GOD",
    "lost-things-forge": "Projects/TowerOfLostThings",
    "tower-of-lost-things": "Projects/TowerOfLostThings",
    "vinyl": "Projects/HeyMa",
    "tower-of-dumb-things": "Projects/TowerOfLostThings",
    "pjangler": "Projects/33GOD",
    "px": "Projects/33GOD",
    "intelliforia": "Projects/Intelliforia",
    "mobile-deploy-hub": "Projects/Mobile Deploy Hub",
    "monitoring": "Projects/33GOD",
    "storefront": "Projects/Storefront"
  },
  "missing_targets": {},
  "projections": {
    "33god": 1232,
    "bb": 105,
    "candybar": 120,
    "candystore": 38,
    "client-portal": 152,
    "deckard": 36,
    "delodocs": 11,
    "delonet": 10,
    "dresscode": 20,
    "earshot": 427,
    "flume": 241,
    "genesis": 26,
    "greeninbetween": 1510,
    "gruvato": 1227,
    "holocene": 778,
    "infra": 180,
    "intelliforia": 2,
    "james-brennan": 334,
    "lost-things-forge": 608,
    "milkshake": 45,
    "mobile-deploy-hub": 167,
    "monitoring": 4,
    "navi": 356,
    "pjangler": 221,
    "px": 71,
    "sidepiece": 4,
    "skillex": 54,
    "slowburns": 20,
    "ssbnk": 23,
    "storefront": 5,
    "tiktoktrivia": 4,
    "tolt": 1140,
    "tonnybox": 4,
    "tower-of-dumb-things": 110,
    "tower-of-lost-things": 7,
    "transcription-queue": 224,
    "vinyl": 12,
    "voxxy": 34,
    "wingman": 5,
    "zshyzsh": 2
  },
  "unresolved_holds": 63,
  "unresolved_hold_kinds": [
    "unmapped"
  ]
}
rc=1
```

## Epic 4 gate amendments (2026-12-05)

- **Hidden and over-long files are skipped per file, not dead-lettered per fact.** The matrix row "Unsafe path ... hidden" is superseded: a leading `.` segment (`.memlog.md`, `.source.yaml`, `.git/`) or a segment over 200 UTF-8 bytes is not copied; the rest of the fact and its pointer note land and the note lists what stayed at the link. A fact with ONLY such files gets its note and no folder. `unsafe-path` is now reserved for malformed paths (empty, `.`/`..`, `/`, backslash, any C* character) and a malformed artifact NAME (a hidden or over-long name too, since it names the folder and the note). `--hold-retry` re-projects `unsafe-path` holds under these rules.
- **Republish.** The sink records (vault_path, sha256) of every file it writes (`vault_files`). A republish replaces an untouched owned file in place (tmp + fsync + rename), removes owned files the new manifest dropped, and keeps a `-<sha8>` sibling only for a file a human edited. The Obsidian plugin's `pipeline-status:` frontmatter (prepended to new .md files) is not an edit. Closes DW-33.
- **One folder, one artifact.** A second artifact whose folder is owned by another artifact lands in `<name>-<id8>` (the artifact id, so a republish of that artifact finds the same sibling).
- **Re-projection obeys the backfill budget** (`--max-files`, `--max-bytes`, `--rate`): `--hold-resolve-map`, `--resolve --apply`, `--hold-retry` and the live resolver (`ARTIFACT_VAULT_REPROJECT_*`, continued every 60 s) never release a hold backlog in one burst.
