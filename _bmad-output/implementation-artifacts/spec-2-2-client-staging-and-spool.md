---
title: 'Story 2.2: Client staging and spool'
type: 'feature'
created: '2026-12-04'
status: done
baseline_revision: '342a0334d84cf673d317e2697f6915b4f465563e'
skillex_baseline_revision: 'e78c67b4c430afc07891b6fe4228a3def37c116a'
review_loop_iteration: 0
followup_review_recommended: true
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-2-context.md'
warnings: ['oversized']
deferred: []
operator_actions:
  - "Install the MinIO client mc on the Mac (carries-macbook-air, ssh alias mac), for example with `brew install minio/stable/mc`, so it is on the PATH of the account that publishes."
  - "On the Mac, add the mc alias delo for https://s3.delo.sh with an access key that can stat and write the artifact-staging bucket (take the key from Bitwarden, folder DeLoSecrets), then confirm `mc alias list delo --json` prints status success."
  - "On the Mac, copy bloodbank's ops/live/artifact-service-client-staging-proof.py and every .py file from ~/code/skillex/all-skills/artifacts/scripts into one directory, run `ARTIFACTS_SCRIPTS=<that directory> /usr/bin/python3 artifact-service-client-staging-proof.py --stage-only-mib 200`, and confirm it ends with `3 ok, 0 failed` (a 200 MiB blob staged to artifact-staging/sha256/<hex>, HEAD size equal); save the output as ops/live/evidence/artifact-service-2-2/stage-only-200mib-mac.txt."
---

<intent-contract>

## Intent

**Problem:** `ARTIFACTS_VIA_SERVICE=1 publish.py` refuses any input whose command would exceed 512 KiB serialized ("staging arrives in epic 2"), although the service (story 2.1) now reads `sha256:` refs from the private `artifact-staging` bucket. Nothing on the client stages blobs, keeps blob copies across an outage, or re-stages before a resend.

**Approach:** Make the generic command client in `bus.py` claim-check aware, for every producer (publish.py now, video/gallery in epic 3): publish.py inlines files smallest-first while the command fits 512 KiB and turns the rest into refs. The spool keeps the command plus 0600 copies of each ref blob until a terminal reply. Every send (first or resend) runs a staging step first: `mc stat` HEAD, skip the PUT only if the blob is there, the right size and staged under 24 h ago, else `mc cp` from the spool copy. Staging trouble yields `pending`, and spool growth is capped.

## Boundaries & Constraints

**Always:** stdlib-only python that parses as 3.9 (macOS system python); staging uses `mc` with alias `${ARTIFACTS_MC_ALIAS:-delo}` and the fixed bucket `artifact-staging` (epic 2 gate: no bucket knob), key `sha256/<hex>`; the alias is confirmed (`mc alias list <alias> --json`) before any staging call, because `mc` treats an unknown alias as a local path. Blob copies in the spool are taken before anything is sent, and staging reads only them, never the source file, so a source edited mid-run cannot become `digest_mismatch`. Spool dirs 0700, files 0600. `sends`/`last_sent_at` advance only on a PubAck. An inline-only command behaves exactly as in story 1.6: no `mc` call and the same spool entry keys. The flag unset keeps the legacy path byte-identical. Commit skillex files with path-limited commits (`git -C ~/code/skillex/all-skills commit -- <paths>`; that tree has other agents' untracked files), push, then bump the gitlink in `~/code/skillex` and push.

**Never:** no content policy in the client (AD-14); no change to the service, the schema or `validate.py`; no `--share` (story 2.3); no default-flag change (story 2.5); no credential written anywhere and no MinIO alias or credential provisioned on another machine; never delete staged blobs (ILM is the only reaper); never write `sprint-status.yaml`.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Fits inline | small page/folder | unchanged 1.6 command, no `mc` call | none |
| Split | folder > 512 KiB | smallest-first inline until the next would overflow; the rest `ref` = `sha256:<sha256>`; command ≤ 524288 bytes, passes `assert_contract` | none |
| Stage | ref blob absent | `mc cp` spool copy → `alias/bucket/sha256/<hex>`, then HPUB | none |
| Skip fresh | HEAD success, size equal, `lastModified` < 24 h | no PUT | none |
| Restage stale | HEAD ≥ 24 h old or size differs | PUT again | none |
| Staging unreachable | alias missing, `mc` missing, HEAD error other than "Object does not exist", PUT fails or times out | receipt `pending`, ok:true, exit 0, URL last; entry + blobs kept, `sends` unchanged, `last_error` set; no HPUB | other ref entries skipped for the rest of the run; inline entries still resend |
| Missing-blob reply | `failed`/`staged_blob_missing` | entry kept, marked `restage`; next due resend forces PUT (no HEAD skip), same `command_id`, `Bb-Resend` | exit 1 for that run (as 1.6) |
| Resend | any due ref entry, `--replay` | staging runs before each HPUB | — |
| Terminal reply | published/duplicate/superseded/rejected | entry and its blob copies removed (`.rejected/` slim record has no bytes) | — |
| Spool blob lost | local copy missing and HEAD not fresh | entry → `.rejected/` `spool_blob_missing` | notice on later runs |
| Spool full | spool use + new blobs > `${ARTIFACTS_COMMAND_SPOOL_MAX_MB:-2048}` MiB | exit 1 local error naming the cap and `bus.py --pending`; nothing spooled or sent | — |
| Too many files | > 2000 files, or ref metadata alone > 512 KiB | exit 1, clear message, nothing spooled | — |

</intent-contract>

## Code Map

- `~/code/skillex/all-skills/artifacts/scripts/bus.py` -- generic command client. `MAX_COMMAND_BYTES` (L59, comment says inline-only), `build_create_command` (L836: takes `(rel, bytes, media_type)`, sets `inline` per file; extend with staged rows `(rel, sha256, size, media_type)` → `ref`), `command_spool_put` (L941), `_send_entry` (L1092: the single HPUB point for first send and resend, so staging goes in front of it), `resolve_reply` (L1013: unlink/reject points where blob copies must go too), `_reject_entry` (L978), `resend_due` (L1132), `submit_command` (L1166), `pending_commands`/`command_status` (L1066/L1079), `replay` (L1215). `command_entries` only reads `*.json` directly under the spool dir, so a `blobs/` subdir is invisible to it.
- `~/code/skillex/all-skills/artifacts/scripts/publish.py` -- `via_service_publish` (L381): the oversize refusals at L389-L396 and L411-L413 go, replaced by the split. `--dry-run` keeps refusing only > 2000 files. Docstring L28-L36 and `LEGACY_HINT` (L369) still say staging is not served. `mc()` (L171) is the legacy helper; staging gets its own runner in bus.py.
- `~/code/skillex/all-skills/artifacts/scripts/test_publish_service.py` -- `FakeService` (L87), `Harness` (L215: env, short timeouts, `use()`), `forbid_legacy` (L257), `gate` (L285: bloodbank `assert_contract` + `validate_envelope` when the checkout exists). `test_dry_run_refuses_oversize_like_a_real_run` (L564) and `test_oversize_share_and_too_many_files_refuse_locally` (L649) encode the old refusal and must change. `test_spool_permissions_and_no_index_option` (L706) pins the inline entry key set. `Portable` (L1003) enforces 3.9 syntax and stdlib only.
- `services/artifact-service/artifact_service/pipeline.py` -- READ-ONLY. `_materialize` (L493) re-hashes refs. `_run` maps `StagedBlobMissing` → `failed` retryable non-final (L321). Resends with the same `Nats-Msg-Id` inside the stream's duplicate window (NATS default 2 min; `compose/nats/streams.json` sets none) are deduped, so a missing-blob retry belongs on the backoff resend, never an immediate resend.
- `schemas/bloodbank/project/artifact.create.json` -- READ-ONLY. `command_file` requires exactly one of `inline`/`ref`; `ref` pattern `^sha256:[0-9a-f]{64}$`, equal to `"sha256:" + sha256`.
- `ops/live/artifact-service-staging-proof.py`, `ops/live/artifact-service-e2e-proof.py` -- patterns for live proofs (reply wait by `causationid`, anonymous sha256). `ops/systemd/artifact-service/bloodbank-artifact-service.service` header -- the throwaway loop-clone drop-in, because the enabled unit runs the shared checkout without 2.1's staging.
- `mc stat --json` on big-chungus: success → `{"status":"success","lastModified":"2026-12-04T18:04:27-05:00","size":3145728,...}`. Missing → rc 1, `error.cause.message == "Object does not exist"`. Unknown alias in `mc alias list X --json` → rc 1, `status: error`.
- The Mac `carries-macbook-air` (ssh `mac`, python 3.9.6): `mc` is NOT installed and there is no `delo` alias, so the epic's "existing delo alias" is false there.
- `~/code/skillex/all-skills/artifacts/SKILL.md` (L193-L219, via-service section) and `~/code/skillex/all-skills/artifact-service/SKILL.md` (story table L60-L62) -- docs to update.

## Tasks & Acceptance

**Execution:**
- `~/code/skillex/all-skills/artifacts/scripts/bus.py` -- add: `STAGING_BUCKET` env default, `STAGE_FRESH_SECONDS = 86400`, `SPOOL_MAX_MB` env default 2048. Add `StagingError` and `SpoolFull`, plus an mc runner with timeouts (stat 30 s; cp `120 + bytes/262144` s; missing binary/timeout → `StagingError`). Add per-command blob copies at `<spool>/blobs/<command_id>/<hex>`: copy streamed with sha256 into a `blobs/.new-<rand>/` dir, renamed to the command id when the command is built. Add `spool_usage()` + room check, and a `build_create_command(..., staged=[...])` that emits `ref` rows. Add `stage_entry(path, entry, stager)`: alias check once per run, HEAD-fresh skip unless `restage`, PUT from the spool copy, clear `restage`; circuit breaker: after one `StagingError`, skip the rest of the run's ref entries. `_send_entry` stages first (both sends). `submit_command` stages before connecting; a `StagingError` returns `pending` with the detail. `resolve_reply` sets `restage` on `staged_blob_missing`, and removal/reject also removes `blobs/<cid>`. Add GC of orphan `blobs/.new-*` and `blobs/<cid>` without an entry, both after 1 h. `--pending` rows gain `staged_files`; `--status` commands block gains `spool_bytes`, `spool_cap_bytes`. Lost local copy → `.rejected/` `spool_blob_missing`. -- the reusable claim-check client.
- `~/code/skillex/all-skills/artifacts/scripts/publish.py` -- in `via_service_publish`, sort files by (size, rel). Read them in order while the running raw total is ≤ 512 KiB; the rest are staged. Compute the all-ref skeleton size, then inline candidates smallest-first while each exact delta keeps the command ≤ 512 KiB; stop at the first that does not fit. Check room, copy staged blobs into the spool, build, then assert size. Remove the oversize refusals; keep > 2000 files. `SpoolFull` → exit 1 with its message. Receipt gains `"staged": <n>` only when n > 0. Update the docstring and `LEGACY_HINT` wording. -- AC1, AC5, AC6.
- `~/code/skillex/all-skills/artifacts/scripts/test_publish_service.py` -- a `FakeMc` (objects with lastModified, call log, modes: no alias, no binary, HEAD error, PUT fail) patched over the bus mc runner. Tests: split order + contract gate (refs and inline), stage, skip fresh, restage stale, size-mismatch restage, unreachable → pending (no HPUB, entry + blobs kept), circuit breaker, missing-blob reply → forced restage on the next resend with the same command_id and `Bb-Resend`, restage-on-every-resend via `replay()`, blobs removed on published and on rejected, lost blob → `.rejected`, spool cap, alias-missing never calls `cp`, source edited after spooling still stages the spooled bytes, inline-only path calls no mc. Replace the two oversize tests (dry run: oversize prints the plan; > 2000 files still refuses). -- I/O matrix.
- `ops/live/artifact-service-client-staging-proof.py` (bloodbank) -- reusable live proof. Builds a > 5 MiB folder (index.html + random binaries) in a temp dir. Runs `ARTIFACTS_VIA_SERVICE=1 publish.py` with a temp `ARTIFACTS_COMMAND_SPOOL` and expects `state: published`, `staged ≥ 1`, anonymous sha256 equal for every file and an empty spool (no entry, no blobs). Then reruns the same bytes and expects `duplicate`. `--stage-only-mib N` instead stages one N MiB blob via `bus` staging, and is used for the Mac. Prints ids, states and digests only.
- `ops/live/evidence/artifact-service-2-2/` -- proof output from big-chungus (service on the loop clone through the documented drop-in, removed afterwards). Mac evidence: the client test suite under the Mac's `/usr/bin/python3` 3.9 (copied to a temp dir, removed after), and a Mac run with no `mc` showing `pending`, exit 0, URL last, entry kept (temp spool, removed after).
- `~/code/skillex/all-skills/artifacts/SKILL.md`, `~/code/skillex/all-skills/artifact-service/SKILL.md` -- via-service section: refs, staging, spool cap, `staging` pending, env vars; story table 2.2 row.

**Acceptance Criteria:**
- Given a folder over 5 MiB on big-chungus and the service running this epic's code, when `ARTIFACTS_VIA_SERVICE=1 publish.py` runs, then the receipt is `published` with `staged ≥ 1`, every file's anonymous sha256 equals the source, and the command spool holds no entry and no blob copies afterwards.
- Given the client test suite, when run with python3 on big-chungus and with `/usr/bin/python3` (3.9) on the Mac, then every I/O-matrix row is covered and green.
- Given a host where staging cannot work (no `mc` or no alias), when publishing an over-limit folder, then the receipt is `pending` (exit 0, URL last line) and the spool keeps the command and the blob copies.
- Given the Mac with `mc` and a `delo` alias installed by the operator, when `ops/live/artifact-service-client-staging-proof.py --stage-only-mib 200` runs there, then a 200 MiB blob stages to `artifact-staging/sha256/<hex>` and the HEAD reads back the same size (operator-owed if the Mac still lacks `mc`/alias).

## Spec Change Log

## Review Triage Log

### 2026-12-04 — Review pass
- verdicts: 39 findings — high 0, medium 11, low 25, false 3, maybe-false 0
- findings:
  - `[low]` `[reject]` (blind) Credential-named files over the inline limit are staged before the service refuses them, and the blob stays 10 d in the bucket — real, but such files are tiny and travel inline in everyday use; the bucket is private, and the fix is a service-side delete on policy reject (spec Never: no service change) or client policy code (AD-14).
  - `[medium]` `[patch]` (blind) Staging other entries inside `resend_due` can hold a small publish for minutes — `Stager` gained a deadline; `resend_due` sets it to the publish's send budget and every mc timeout is cut to what is left (a cut-off upload stays `pending`, naming `--replay`); `--replay` has no deadline. Test `test_a_publish_never_waits_out_another_entrys_upload`.
  - `[low]` `[patch]` (blind) "Size is no longer a limit" overclaims — artifacts/SKILL.md now says "no longer capped at 512 KiB (the spool cap and 2000 files still are)".
  - `[low]` `[patch]` (blind) The spool-cap message points at `--pending`/`--replay`, which cannot drain while staging is down — message and SKILL.md now say entries waiting on staging drain only once mc and its alias work, and that `.rejected/` records count and are safe to delete; an abandon command or TTL is new public surface, not taken.
  - `[medium]` `[patch]` (blind) `head_fresh` matched one exact mc string — new `_missing_object` reads `NoSuchKey` anywhere in the error, or "object/key does not exist" (not a bucket message); test with the live-captured mc JSON plus variants.
  - `[low]` `[reject]` (blind) Freshness trusts size and age, not content — needs a same-size corrupt object in MinIO or a bit-rotted spool copy, and the service's re-hash still refuses it; a re-hash before every skip or PUT is more than a direct correction.
  - `[low]` `[patch]` (blind) `_fresh` accepts stamps up to an hour ahead, undocumented — comment added: that hour is clock skew between the host and MinIO.
  - `[low]` `[patch]` (blind) `ARTIFACTS_COMMAND_SPOOL_MAX_MB=inf` crashes with OverflowError — `math.isfinite` guard; test covers inf, 1e999, nan, -inf, abc, 0, -5, empty.
  - `[low]` `[reject]` (blind) The receipt's `staged` counts ref files even when the state is `pending` — the spec defines `staged: <n>` that way and `state` says whether anything went; renaming it would edit this build's spec.
  - `[low]` `[patch]` (blind) `--dry-run` comment claims the same refusals as a real run — comment and SKILL.md now say dry run refuses only >2000 files (the file-list and spool-cap checks need the input read).
  - `[low]` `[patch]` (blind) Envelope `id` and `command_id` key blob dirs interchangeably — `command_self_check` now refuses an envelope whose `id` differs from `command_id`; tested.
  - `[low]` `[reject]` (blind) A breaker-skipped entry's `last_error` is overwritten with the run's cause — that is the current reason it did not go, and one small file write per skipped entry is negligible.
  - `[low]` `[patch]` (blind) Test gaps — added: `copy_blobs` failing mid-copy and a spool write failing after the copy (no blob copies remain), the self-check ref rules and bad digests, and the real `mc_run`. Concurrency races, KeyboardInterrupt, symlinks and the 24 h boundary during a live resend are not added (no defect shown).
  - `[medium]` `[patch]` (blind) Live evidence covers the happy path only and the 200 MiB path never ran — `--stage-only-mib 200` now ran on big-chungus (3 ok), the full live proof was re-run on the patched client (13 ok), and `McRunReal` drives the real `mc_run` against a stub mc; `staged_blob_missing` from the real service remains a residual risk.
  - `[low]` `[reject]` (blind) Evidence names the Mac's hostname and /tmp paths, and the proof hardcodes paths — a single-operator private repo; the temp dirs were removed, and the proof's scripts path is overridable with `ARTIFACTS_SCRIPTS`.
  - `[medium]` `[patch]` (edge) Many tiny files: an all-ref skeleton over 512 KiB was refused although all-inline fits (a 1.6 regression) — the split now lets the budget start negative, takes tiny files whose inline row is smaller than their ref row, and refuses only if the smallest form is still over. Test `test_tiny_files_inline_when_their_ref_rows_alone_would_be_over` (2000 files; all-ref 577 KB, sent all-inline).
  - `[low]` `[patch]` (edge) `spool_cap_bytes` crashes on inf — same fix as the blind row.
  - `[medium]` `[patch]` (edge) A missing key in other mc wording is read as an outage, so the entry stays `pending` forever — same `_missing_object` fix.
  - `[medium]` `[patch]` (edge) A lost local copy with the blob still in the bucket (over 24 h old) was rejected — `Stager.head` now returns fresh/stale/None; on a lost copy a right-size stale blob sends as is, and only an absent blob (or `restage`) rejects. The message and docs say "no longer holds it". Tests cover both branches.
  - `[low]` `[patch]` (edge) Rejecting on a stale snapshot after another run resolved the entry — `stage_entry` re-reads the entry before `_reject_entry` and raises `EntryDropped` without a `.rejected/` record; tested.
  - `[medium]` `[patch]` (edge) Resend staging is not bounded by the budget — same deadline fix as the blind row.
  - `[false]` `[reject]` (edge) A `--replay` inside the duplicate window after `staged_blob_missing` wastes the PUT and loses the reply — the PUT lands and the entry stays spooled, so the next resend past the window HEAD-skips (fresh) and is delivered; nothing is lost.
  - `[low]` `[patch]` (edge) `gc_blobs` could collect a `.new-*` copy still being written for over an hour — the age is now the newest mtime of the dir and its files (the `.part` file is touched while it is written); tested.
  - `[low]` `[reject]` (edge) Two concurrent publishes can both pass `check_spool_room` — the cap is a soft disk guard, concurrent large publishes are rare, and a post-copy re-check adds a branch for an overshoot of one publish.
  - `[low]` `[patch]` (edge) The SpoolFull remedy omits `.rejected/` and stuck staging — reworded (same change as the blind cap row).
  - `[low]` `[patch]` (edge) The dry-run comment is wrong — reworded (same change as the blind row).
  - `[low]` `[patch]` (edge) The SKILL.md claim about a lost copy plus a stale bucket was false — both SKILL.md files now describe the stale-sends/absent-rejects rule.
  - `[medium]` `[patch]` (edge) The 200 MiB AC is evidenced only at 20 MiB — 200 MiB stage-only on big-chungus recorded (`stage-only-200mib-big-chungus.txt`); the Mac leg is in `operator_actions`.
  - `[medium]` `[patch]` (verification-gap) The real `mc_run` and mc JSON parsing are never executed — `McRunReal` (stub mc on PATH): no binary, hang leading to timeout, alias ok or unknown, stat missing/fresh/stale/wrong size/AccessDenied, cp failure.
  - `[low]` `[patch]` (verification-gap) No test that blob copies are cleaned after a failure that follows the copy — `test_a_failure_after_the_copy_leaves_no_blob_copies` (spool write OSError; fsync OSError mid-copy).
  - `[low]` `[patch]` (verification-gap) The new self-check rules have no negative test (filed as defer) — cheap enough to land now: `test_self_check_refuses_malformed_ref_rows`.
  - `[false]` `[reject]` (verification-gap) The suites are not wired into any task — `mise run test:artifacts` in all-skills/mise.toml (f5671d9) runs this directory's pytest.
  - `[low]` `[reject]` (verification-gap) The first-send `EntryDropped` branch in `submit_command` is untested — a fresh entry's copy was made moments before; practically unreachable, as the reviewer notes.
  - `[low]` `[reject]` (intent) The spec frontmatter lacks `status: awaiting-operator`/`operator_actions` — that is this run's finalize step (now written), not a code defect.
  - `[medium]` `[patch]` (intent) AC4 evidence is big-chungus at 20 MiB, not the Mac at 200 MiB — 200 MiB staged on big-chungus; the Mac leg needs mc and an alias that only the operator may provision, so it is listed in `operator_actions`.
  - `[medium]` `[patch]` (intent) Real-stack paths are tested only with fakes — real `mc_run` tests, a re-run live proof on the patched client and the 200 MiB stage; `staged_blob_missing`/restage and the resend cut-off against the real service stay residual risks.
  - `[low]` `[reject]` (intent) The Mac run skips the bloodbank validator — by design: that checkout is not on the Mac; contract validity is gated on big-chungus (`gate()`), and the Mac run proves 3.9 and stdlib behavior.
  - `[low]` `[reject]` (intent) The dry run shows no staging preview — the spec says dry run refuses only >2000 files and reads nothing; a preview would read the input.
  - `[false]` `[reject]` (intent) Skillex pushes, drop-in removal and Mac cleanup are unverifiable — verified: all-skills 4ab8e33 and 1ae854c and skillex 04285f3 and 42e8ba2 are on origin/main, the drop-in dir is gone and the unit runs the shared checkout again, and `ls` of each Mac temp dir reports no such file.

## Design Notes

Per-command blob dirs (not one shared content-addressed pool) cost duplicate disk when two pending commands carry the same blob. They remove a race, though: with a shared pool, one run resolving the last referencing entry could delete a blob that another run has copied but not yet spooled. A dir is deleted with its entry, which keeps "held until a terminal reply" exact.

Exact inline sizing without O(n²) serialization: an all-ref skeleton has a fixed length (sha fields are 64 hex whatever the bytes), and swapping a row's `"ref":"sha256:<64>"` (79 bytes) for `"inline":{...}` changes the size by a delta computed from the same serializer `command_body` uses. Greedy over smallest-first candidates, then one real `command_size` check.

Missing-blob retries ride the normal backoff (≥ 20 min), never an immediate resend: JetStream dedupes the same `Nats-Msg-Id` inside its duplicate window, so an instant resend would be dropped silently.

## Verification

**Commands:**
- `cd ~/code/skillex/all-skills/artifacts/scripts && python3 -m pytest -q -p no:cacheprovider .` -- expected: all pass
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass (no service change)
- `mise run smoketest:schemas` -- expected: exit 0 (no contract change)
- `~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-client-staging-proof.py` -- expected: every check ok, exit 0 (service on this code)

## Auto Run Result

**Status: awaiting-operator** — every agent-doable part is done and committed. The Mac 200 MiB staging leg (AC4) needs `mc` and a `delo` alias on the Mac, and only the operator may provision them (see `operator_actions`).

**Summary.** `bus.py` is now a claim-check client for every producer (publish.py now, video and galleries in epic 3):
- Ref blobs are copied (streamed, hashed, 0600) into `command-spool/blobs/<command_id>/` before anything is sent.
- Every send, first or resend, stages first: alias confirmed once, `mc stat` HEAD (fresh, stale or absent), then `mc cp` from the spool copy.
- Staging trouble is `pending`, with entry and copies kept. A circuit breaker skips the run's other ref entries, and a publish's resends are bounded by its send budget.
- `staged_blob_missing` forces a re-PUT on the next resend.
- Copies leave with the entry on any terminal reply. A lost copy rejects only when the bucket no longer holds the blob.
- Orphan copies are collected after 1 h, and the spool is capped at 2048 MiB.

`publish.py` inlines files smallest-first by exact serialized delta and stages the rest. The only refusals left are >2000 files and a file list that is still over 512 KiB in its smallest form.

**Files changed**
- `skillex/all-skills/artifacts/scripts/bus.py`: claim-check client (copies, Stager, stage_entry, GC, cap, restage, self-check ref and id rules).
- `skillex/all-skills/artifacts/scripts/publish.py`: `split_for_command`, refusals removed, receipt `staged`, SpoolFull exit 1.
- `skillex/all-skills/artifacts/scripts/test_publish_service.py`: FakeMc, the I/O matrix (`Staging`) and the real `mc_run` against a stub mc (`McRunReal`). 113 tests across the directory.
- `skillex/all-skills/artifacts/SKILL.md` and `artifact-service/SKILL.md`: the via-service staging docs and the 2.2 story row.
- `ops/live/artifact-service-client-staging-proof.py`: the reusable live proof, full or `--stage-only-mib N`.
- `ops/live/evidence/artifact-service-2-2/`:
  - big-chungus: the live proof (initial run and after review), 20 and 200 MiB stage-only.
  - Mac: the 3.9 suite (113 OK) and the no-mc `pending` run.
- Commits: all-skills 4ab8e33 and 1ae854c, skillex gitlink 04285f3 and 42e8ba2 (pushed).

**Review findings.** 39 findings: 0 high, 11 medium, 25 low, 3 false.
- Patched entries by verdict: 11 medium and 15 low.
- Deferred: none.
- Rejected (13; reasons in the Review Triage Log):
  - credential blobs staged before refusal (private bucket; would need a service change)
  - content re-hash on skip
  - the receipt `staged` field name (spec-defined)
  - the breaker overwriting `last_error`
  - evidence hostname and paths
  - the `--replay` duplicate-window waste (false)
  - the spool-room race
  - the "suites not wired" claim (false: `mise run test:artifacts`)
  - the first-send `EntryDropped` test
  - the frontmatter status (finalize writes it)
  - the Mac validator skip
  - the dry-run staging preview
  - the claim that pushes and cleanup are unverifiable (false: each was checked)

**Follow-up review recommended: true.** First pass, with two or more medium entries patched. The unverified risk is behavior that only fakes exercise:
- the resend-budget cut-off killing a real `mc cp` mid-upload, and what MinIO keeps at the key;
- a lost copy whose stale blob still sits in the bucket being sent as is to the real 2.1 service;
- `staged_blob_missing` leading to a restage against the real service.

**Verification**
- `python3 -m pytest -q -p no:cacheprovider .` in artifacts/scripts: 113 passed, 64 subtests. `mise run test:artifacts` gave the same.
- The Mac's `/usr/bin/python3` 3.9.6 ran `unittest test_publish_service test_bus`: 113 OK, 2 skipped (bloodbank validator absent).
- `services/artifact-service` pytest: 347 passed. No service change.
- `mise run smoketest:schemas`: exit 0.
- The live proof on the patched client, with the service on the loop clone through the throwaway drop-in (removed afterwards, unit back on the shared checkout), gave 13 ok and 0 failed:
  - published, staged=3, every file's anonymous sha256 equal, spool empty;
  - the rerun returned `duplicate`.
- `--stage-only-mib 200` on big-chungus: 3 ok.

**Residual risks**
- AC4 on the Mac is operator-owed.
- The real-service paths named above are tested only with fakes.
- A pending entry that can never stage holds its copies until mc works or the operator deletes them; there is no abandon command.
- Credential-named blobs over 512 KiB that the service refuses stay up to 10 d in the private staging bucket.

## Operator Confirmation

Confirmed 2026-12-05: the external actions this story owed were carried out.

- Install the MinIO client mc on the Mac (carries-macbook-air, ssh alias mac), for example with `brew install minio/stable/mc`, so it is on the PATH of the account that publishes.
- On the Mac, add the mc alias delo for https://s3.delo.sh with an access key that can stat and write the artifact-staging bucket (take the key from Bitwarden, folder DeLoSecrets), then confirm `mc alias list delo --json` prints status success.
- On the Mac, copy bloodbank's ops/live/artifact-service-client-staging-proof.py and every .py file from ~/code/skillex/all-skills/artifacts/scripts into one directory, run `ARTIFACTS_SCRIPTS=<that directory> /usr/bin/python3 artifact-service-client-staging-proof.py --stage-only-mib 200`, and confirm it ends with `3 ok, 0 failed` (a 200 MiB blob staged to artifact-staging/sha256/<hex>, HEAD size equal); save the output as ops/live/evidence/artifact-service-2-2/stage-only-200mib-mac.txt.

_Appended by the bmad-loop orchestrator (`bmad-loop confirm`, #335): a human confirmed these external actions out of band, and the story was advanced from `awaiting-operator` to `done`._
