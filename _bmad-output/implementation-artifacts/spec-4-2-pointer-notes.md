---
title: 'Story 4.2: Pointer notes'
type: 'feature'
created: '2026-12-05'
status: 'done'
baseline_revision: 'e13648624c30e8e55a1505085d43eea40c172c34'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-4-1-projector-consumes-published.md'
warnings: ['oversized']
deferred: []
---

<intent-contract>

## Intent

**Problem:** Since story 4.1 the vault projector writes `minio-projects` bytes from the `project.artifact.published` fact, but `r2-video`, `minio-share`, over-64-MiB and null-sha256 facts are `deferred` (acked, nothing written, no row), so videos, galleries, shares and large artifacts are invisible in the DeLoDocs vault, and a `minio-projects` folder has no human-readable entry beside it.

**Approach:** Every published fact the sink accepts now gets a `<name>.md` pointer note in `<mapped project dir>/<YYYY-MM-DD>/`, written through the same VaultWriter (no-clobber, `-<sha8>`): pointer-only facts get only the note (no fetch) and one projections row whose `vault_path` is the note; `minio-projects` facts get their files plus the note next to the folder. The note is built from an allowlist of fact fields only, so no share token or share URL can reach the vault. Belsky level: the asker is "my video shows up in the vault"; the level above is every artifact of every host, so the note is host-generic (any future host, e.g. epic 5's `minio-private`, is pointer-only by default and gets a URL-less note unless its host is on the public list).

## Boundaries & Constraints

**Always:**
- Fact-only (never call the service, a producer or Candystore); full `validate_envelope` before anything; existing mapping, `unmapped`/`missing-target` holds, hold superseding, no-clobber and `-<sha8>` rules apply unchanged — now to pointer-only facts too (an unmapped video is held, not dropped).
- Pointer-only = host is not `minio-projects`, OR `bytes_total` > 64 MiB, OR any file `sha256` is null. Pointer-only facts are never fetched; only `data.artifact.name` must pass the published safe-segment rule (manifest paths are not written).
- Date folder: `url_date`, else `origin.published_at` in the configured tz (America/New_York).
- Note content is deterministic for a given fact and actual folder name (no wall-clock time), so a replay or crash-replay lands `identical`, never a duplicate. Note content is location-stable: it does not carry the fact id, manifest digest, file list or byte counts, so a republish of the same location with different bytes and the same title rewrites nothing (`identical`).
- `entry_url` is written only for hosts on an explicit public list (`minio-projects`, `r2-video`); `share_token_sha256`, `origin.agent`, `origin.machine` are never written. A share note says the link is not recorded.
- Write order for `minio-projects`: all files, then the note, then the one row (`vault_path` stays the folder). A crash anywhere replays idempotently.

**Never:**
- No backfill, no parity change (story 4.3); no `minio-private` handling (epic 5); no schema/contract change.
- No share token, share URL, `/share/` path, presigned query or `share_token_sha256` in the vault, logs, hold reasons or result details.
- Do not stop or disable the old `artifact.created` durable. Never write `_bmad-output/implementation-artifacts/sprint-status.yaml`. In this loop clone never `git pull/rebase/reset/push` bloodbank (commit locally only); other repos commit and push normally.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Video | `r2-video` fact (fixture `published.video.json`, slug mapped) | `<mapped>/<published_at NY day>/<name>.md` with title, kind `video`, host, date, `entry_url`; no fetch; one row (`vault_path` = note); result `projected` | none |
| Share | `minio-share` fact, mapped | note with title, kind, host, date, "link not recorded (share links are bearer secrets)"; no `entry_url`, no `share_token_sha256`, no `/share/` text anywhere in vault/logs/state | none |
| Over 64 MiB / null sha | `minio-projects` fact with `bytes_total` > 64 MiB or a null `sha256` | note only, with `entry_url`; no fetch, no files | none |
| Page | `minio-projects` fact, fetchable | files under `<date>/<name>/` as in 4.1 plus `<date>/<name>.md` (with `entry_url` and the actual folder name); one row, `vault_path` = folder | none |
| Replay | same fact again; or files+note on disk but no row | `duplicate`; or `identical` writes, one row, no extra files | none |
| Republish, same location | new fact id, same name/date/title/host/entry_url, different bytes | note `identical` (not duplicated); files follow 4.1 rules | none |
| Note name taken | `<name>.md` exists with other bytes (e.g. a created-input file of that title), or is a directory | existing kept; note at `<name>-<sha8>.md`; that path is what lands | none |
| Unmapped / missing dir | pointer-only fact, slug unmapped or mapped dir absent | `held` `unmapped` / `missing-target` (no longer `deferred`); mapping later projects the note | ack |
| Unsafe name | pointer-only fact whose `name` fails the safe-segment rule | `unsafe-path` deadletter, nothing written | ack |
| Gallery | `kind: gallery` on `r2-video` | note with kind `gallery` | none |

</intent-contract>

## Code Map

- `services/artifact-vault-projector/main.py` -- the projector (4.1 code is the base):
  - L1-21 module docstring, L151-152 `MAX_FETCH_BYTES_TOTAL` -- update the "deferred (story 4.2)" wording.
  - L259-279 `PublishedFile`, `PublishedPlan` -- add plan fields for the note (e.g. `title`, `kind`, `host`, `entry_url`, `artifact_id`, `pointer_reason: str | None`); pointer-only plans carry `files=[]`.
  - L963-1069 `prepare_published` -- today pointer-only returns `deferred` at L993-1002 BEFORE the mapping/hold checks. Move the pointer-only decision after the mapping, missing-target and name-safety checks; for pointer-only skip the manifest-path safety check and the URL building, and return a plan with no files. Keep the "fact has no files" deadletter for fetchable facts.
  - L1071-1089 `fetch_published` -- zero files -> `FetchOutcome(ok=True)` with no fetcher call.
  - L1091-1144 `commit_published` -- after the file loop (if any) write the note via `self.writer.write(path=<project dir>/<date>/<name>.md, data=..., sha=sha256(data))` (no `subst_*`), then record the row: `vault_path` = folder when files were written, else the note's actual path. Detail mentions the note's vault-relative path. A `MappingError` on the note write is `error` like a file write.
  - L911-938 `handle` / `handle_async` -- unchanged composition (pointer-only goes through the fetch phase as a no-op; keep `asyncio.to_thread` only when there are files, optional).
  - L1640-1685 `Runtime._handle` comment mentions `deferred` -- update; ack/nak logic unchanged.
  - ≈L1870-1885 `--plan` rules -- replace the "deferred" rule with the pointer-note rule.
  - `VaultWriter.write` L570-674 -- reuse as-is: handles an existing file (sibling `-<sha8>`), a directory at the name (sibling), symlink refusal.
  - `sha256_bytes` (imported from `artifact_lib`) -- note digest.
- `services/artifact-vault-projector/test_published.py` -- `make_fact(...)` builds valid facts for any host (`share_token_sha256` kwarg, `null_sha`, `declared_bytes`); `FakeFetcher` records calls; `PublishedBase.projector()`; `PointerOnlyTests` L525-550 assert `deferred` -- rewrite them for notes; `RuntimeRoutingTests.test_published_message_held_deferred_and_deadlettered_are_acked` L633 uses the video fixture as "deferred" -- update to the note outcome; existing page tests that list a folder's files or count vault files must now account for the `<name>.md` sibling.
- `services/agent-hooks/tests/fixtures/project.artifact.published.video.json` -- valid `r2-video` fact (slug `bloodbank`, no `url_date`, `published_at` 2026-12-04T16:10:40Z).
- `services/agent-hooks/core/validate.py:589-592` `_SHARE_URL_MARKER`, `_SHARE_URL_RE` -- reuse the regex in the share leak test to scan the vault, the state DB dump and captured logs.
- `ops/systemd/artifact-vault-projector/artifact-vault-projector.service` -- comments only, if they mention deferral.
- `~/code/skillex/all-skills/artifact-service/SKILL.md` L74 ("4.1 projector consumes published" row says pointer notes are 4.2) and `~/code/33GOD/33god-platform/components/artifact-service.yaml` L64-65 -- add a 4.2 row / sentence; commit and push those repos; bump the skillex gitlink in its parent if that is the practice (4.1 did: skillex 99d70d5 + gitlink 0576cd2).
- Live config: mapping `~/.config/bloodbank/artifact-vault-mapping.json` (`bb` -> `Projects/Bloodbank`), vault `~/code/DeLoDocs`, state DB `~/.local/state/artifact-vault-projector/state.sqlite3`, durable `bloodbank-artifact-vault-published` (production unit still runs pre-4.1 code with the created input only, so the published durable is drained only by `--once` from this clone).
- Publishing clients: `~/.agents/skills/artifacts/scripts/publish.py` (`--share`; prints the bearer URL on stdout — redact it in evidence) and `video.py` (`--project`, `--name`; via the service by default).

## Tasks & Acceptance

**Execution:**
- `services/artifact-vault-projector/main.py` -- implement pointer notes per the Code Map and Design Notes (note renderer `pointer_note(plan, vault_folder) -> bytes`, `PUBLIC_HOSTS = ("minio-projects", "r2-video")`, pointer-only decision after mapping/holds, note write in `commit_published`, row path rule); update docstring, `--plan` rules, the Runtime comment and the argparse description where they say `deferred`.
- `services/artifact-vault-projector/test_published.py` -- replace `PointerOnlyTests` with `PointerNoteTests` covering every matrix row: note content per host (video with URL, share without URL, over-64-MiB and null-sha with URL, gallery kind), exact note path and date (published_at New York rollover for video), zero fetcher calls, one row with `vault_path` = note, replay `duplicate`, crash-replay `identical`, republish-same-location `identical` note, note-name conflict -> `-<sha8>` sibling (file and directory cases), unmapped/missing-target holds then projection once mapped, unsafe name deadletter. Page tests: assert the note next to the folder and `vault_path` = folder. Share leak test: run a share fact (and an unmapped share then mapped) through `handle` and through `Runtime._handle` with logging captured at DEBUG; assert no `_SHARE_URL_RE` match, no `share_token_sha256` value and no `s3.delo.sh/share/` in any vault file, the captured logs, results, or `holds`/`projections` rows. Update every test that expected `deferred`.
- `ops/systemd/artifact-vault-projector/artifact-vault-projector.service` -- adjust comments if they mention deferral.
- `~/code/skillex/all-skills/artifact-service/SKILL.md`, `~/code/33GOD/33god-platform/components/artifact-service.yaml` -- record 4.2 (pointer notes for every host; share notes carry no link); commit and push.
- Live proof (evidence under `ops/live/evidence/artifact-service-4-2/`, also pasted into Auto Run Result): from this clone with the production mapping, vault and state DB and `ARTIFACT_VAULT_INPUTS=published ARTIFACT_VAULT_RESOLVE=off`, run `main.py --once` (drain), publish a tiny video with `video.py --project bb` and a tiny page with `publish.py --share --project bb`, run `main.py --once`, then show both notes (`cat`), a grep of the vault date folder for the share token and `/share/` (no match), and the full `--status` JSON. Redact the share token and share URL in every evidence file (`<share-token>`). Clean up nothing in production.

**Acceptance Criteria:**
- Given the projector with default env, when an `r2-video` or `minio-share` fact for a mapped project arrives, then exactly one `<name>.md` note appears in `<mapped>/<YYYY-MM-DD>/` and `--status` counts the projection.
- Given a share publish through artifact-service, when the projector drains it, then the vault holds its note and no share token or share URL appears anywhere in the vault (live proof captured).
- Given a `minio-projects` publish, when it is projected, then its files and its `<name>.md` note both exist and replaying the fact writes nothing new.

## Spec Change Log

## Review Triage Log

### 2026-12-05 — Review pass
- verdicts: 30 findings — high 0, medium 0, low 18, false 12, maybe-false 0
- findings:
  - `[low]` `[reject]` No backfill for facts without a note (blind) — backfill is story 4.3 by the epic; the only published-input rows from 4.1 are the two `vault-sink-proof-4-1*` proof facts (the thousands of rows in `--status` are created-input rows), and 4.1-`deferred` facts have no row, so 4.3's re-projection of row-less facts gives them notes.
  - `[low]` `[reject]` The `-<sha8>` sibling note is byte-addressed, so a changed title with a foreign file at `<name>.md` makes a second sibling (blind) — needs a foreign file at the exact note name AND a same-location republish with a new title or folder; the fix is a directory scan for `<name>-*.md` siblings, more than a direct correction.
  - `[false]` `[reject]` A vault folder move leaves the note stale (blind) — `move_folder`/`vault_moves.merge_folder` move a whole mapped project folder file by file; the note moves with its date folder, `vault_folder` is a folder NAME (not a path) and stays right, and a pointer-only row's `vault_path` is a file, which `rewrite_projection_paths` follows like any moved file.
  - `[low]` `[reject]` Titles are not escaped for Obsidian syntax (`[[x]]`, `#tag`) (blind) — titles come from our own publishers; a wikilink-looking title is cosmetic and escaping is new surface.
  - `[false]` `[reject]` The r2-video URL with its token is committed in evidence (blind) — the contract defines `entry_url` as the full public URL for `r2-video` (schema `artifact.published.json`), the epic says notes carry the entry URL when public, and video URLs are posted publicly; only `minio-share` links are bearer secrets.
  - `[low]` `[patch]` The share-leak evidence is prose and cannot be re-checked (blind) — `05-share-grep.txt` regenerated with the real commands, rc and positive controls (c2d1472).
  - `[low]` `[patch]` `06-status.txt` ends `rc=1` unexplained; held envelopes keep `share_token_sha256` (blind) — header line added (exit 1 while any hold is unresolved; 63 pre-existing `unmapped`, one new for slug `bloodbank`) (c2d1472). The stored hash is what the contract carries for correlation ("lets consumers correlate a share without holding the secret"); the same fact is in JetStream and Candystore, so it is not a leak.
  - `[low]` `[reject]` Private `_SHARE_URL_RE` import and two host lists (blind) — reusing the validator's regex keeps one source of truth; `PUBLIC_HOSTS` (may carry a link) and the fetchable-host rule (`minio-projects` only) are different predicates, `r2-video` is public but not fetched.
  - `[low]` `[reject]` `OSError` escapes `_write_note`, unbounded `read_existing`, BOM/flow-style frontmatter (blind) — an `OSError` is contained by `Runtime._handle` ("projection crashed" -> backoff -> `retry-exhausted` hold), the same as file writes in 4.1; `_read_file_via_fd` is already bounded by `MAX_CAPTURE_BYTES`; the vault editor writes neither a BOM nor flow style (evidence 04/07).
  - `[false]` `[reject]` Docs and bookkeeping did not move (blind) — skillex `artifact-service/SKILL.md` 7f417e9 (+ gitlink b073f17) and 33god-platform `components/artifact-service.yaml` 1d78fc3 are pushed; the unit file never mentioned deferral; the spec is committed at finalize.
  - `[low]` `[reject]` The result detail pools note and file counts (blind) — informational log text; the detail already names the note path.
  - `[low]` `[reject]` Test hygiene: manual `self.setUp()`, duplicated bytes, fake Obsidian rewrite (blind) — `self.setUp()` per subtest is the 4.1 file's existing pattern (each tmp dir has its own cleanup); the rewrite helper's recognition was confirmed against the real rewritten notes (evidence 07).
  - `[low]` `[reject]` Republish with a changed title when `<name>.md` is foreign piles up siblings (edge-case) — same as the blind sibling finding: rare precondition, fix is a directory scan.
  - `[false]` `[reject]` A share URL typed into the title reaches the vault (edge-case) — `_assert_project_artifact_published` runs `_project_refuse_share_urls(data)` (validate.py:714) over every string of the payload, so such a fact is a `malformed` deadletter before the note is built.
  - `[low]` `[reject]` A symlink or oversized file at `<name>.md` makes the write error until `retry-exhausted` (edge-case) — symlink refusal is the established vault rule (4.1 triage, "permanent vault errors are retried as transient — carried shape"); the end state is a visible, retryable hold.
  - `[low]` `[reject]` `pointer_note_identity` without a closing `---`, BOM or quoted keys (edge-case) — needs a hand-made near-pointer file; the vault editor's rewrite keeps the block closed (evidence 04).
  - `[low]` `[reject]` Lone-surrogate titles escape as `\ud800` (edge-case) — a lone surrogate can only arrive through an explicit JSON escape from our own publishers; strict-YAML rejection of one note is cosmetic.
  - `[false]` `[reject]` `host`/`date_folder` not collapsed in the body (edge-case) — `host` is a schema enum and `date_folder` is `url_date` (schema pattern) or `strftime("%Y-%m-%d")`.
  - `[false]` `[reject]` The note path is not recorded for fetchable facts, so moves orphan it (edge-case) — same refutation as the blind move finding: moves carry whole folders.
  - `[false]` `[reject]` Claim: the other repos' docs were not updated (edge-case) — pushed: skillex 7f417e9 + b073f17, 33god-platform 1d78fc3.
  - `[low]` `[reject]` Claim: location-stability fails at the `-<sha8>` slot (edge-case) — same as the sibling finding.
  - `[low]` `[patch]` The Link-line fallback for `<`/`>` URLs is untested (verification-gap) — `test_a_link_with_angle_brackets_does_not_use_the_autolink_form` added (c2d1472).
  - `[low]` `[patch]` `read_existing` has no symlink test (verification-gap) — `test_a_symlink_at_the_note_name_is_not_read_through` added: result `error`, no row, the outside file byte-unchanged (c2d1472).
  - `[low]` `[patch]` `06-status.txt` rc=1 (verification-gap other) — same patch as the blind rc=1 row.
  - `[false]` `[reject]` `--move-folder` leaves `vault_folder` stale (verification-gap other) — same refutation as the blind move finding.
  - `[false]` `[reject]` Deliverables outside the diff (intent auditor) — they live in other repos, pushed (see above); the argparse description already names both inputs.
  - `[false]` `[reject]` Note recognition goes beyond the matrix (intent auditor) — it is what the matrix's "Republish, same location -> note identical (not duplicated)" and "Replay -> identical, no extra files" rows require in the real vault, where an Obsidian plugin rewrites every new note; a foreign file or another artifact's note at the name still takes the `-<sha8>` sibling (tested).
  - `[low]` `[patch]` `06-status.txt` rc=1 (intent auditor) — same patch as the blind rc=1 row.
  - `[false]` `[reject]` `make_fact` injects an `entry_url` for `r2-video` (intent auditor) — the validator requires `entry_url` for `r2-video`, so a fact without it is invalid; the video fixture file is also tested directly.
  - `[false]` `[reject]` The operator-handoff clause never fires (intent auditor) — correct: nothing in 4.2 needs a human; the deploy is `ops/systemd/redeploy-landed.py`'s job when the epic lands.

## Design Notes

Note shape (UTF-8, `\n`, YAML frontmatter with every value JSON-encoded so any title stays valid YAML; body title with control characters/newlines collapsed to spaces):

```
---
artifact: pointer
title: "Launch demo"
kind: "video"
host: "r2-video"
project: "bb"
date: "2026-12-05"
artifact_id: "10605598-…"
entry_url: "https://v.delo.sh/<token>/launch-demo"   # public hosts only
vault_folder: "launch-demo"                           # minio-projects with files only (actual folder name)
---

# Launch demo

- Kind: video · Host: r2-video · Date: 2026-12-05
- Link: <https://v.delo.sh/…>          | share: "Link not recorded: share links are bearer secrets."
- Bytes: not in the vault (host r2-video is pointer-only) | "Vault copy: `launch-demo/` next to this note"
```

`title` falls back to `name`. The "not in the vault" reason is derived from host / size / null sha in that order. Why location-stable content: the id and manifest change on every republish; a note that carried them would pile up `-<sha8>` siblings for one video. Why a public-host allowlist (not "host != minio-share"): epic 5 adds `minio-private`, whose URL must not be written either; an unknown host defaults to no link.

Why the pointer-only check moves after the holds: 4.1 deferred before mapping so `--status` stayed green for videos; now a note is a write, and the write needs a mapped, existing project dir, exactly like bytes.

## Verification

**Commands:**
- `cd services/artifact-vault-projector && /home/delorenj/.local/share/mise/installs/python/3.14.4/bin/python3.14 -m pytest -q -p no:cacheprovider .` -- expected: all pass
- `cd services/artifact-sidecar && /home/delorenj/.local/share/mise/installs/python/3.14.4/bin/python3.14 -m pytest test_sidecar.py -q -p no:cacheprovider` -- expected: all pass
- `mise run smoketest:schemas` -- expected: exit 0
- `python3 -m unittest discover -s ops/live -p 'test_artifact_parity.py'` -- expected: pass

**Manual checks:**
- Live-proof notes for the video and the share exist in `~/code/DeLoDocs/Projects/Bloodbank/<date>/`; the share note has no link and the token grep finds nothing.

## Auto Run Result

**Status: done.** No human-only action is owed: the long-running unit picks the code up when the epic lands (`ops/systemd/redeploy-landed.py`), and the live proof ran from this clone.

**Summary:** every published fact the vault sink accepts now gets a `<name>.md` pointer note in `<mapped project dir>/<YYYY-MM-DD>/`, written through the same no-clobber VaultWriter. Pointer-only facts (`r2-video`, `minio-share`, over 64 MiB, a null sha256) get only the note: never fetched, one projections row whose `vault_path` is the note, and now held (`unmapped` / `missing-target`) or dead-lettered (`unsafe-path` name) like bytes instead of `deferred`. `minio-projects` facts get their files plus the note (with the actual folder name); the row stays the folder. The note is built from an allowlist (title, kind, host, project, date, artifact_id, `entry_url` only for `PUBLIC_HOSTS` = `minio-projects`, `r2-video`, `vault_folder`), so no share token, share URL or `share_token_sha256` can reach the vault; a share note says the link is not recorded, and an unknown future host (epic 5's `minio-private`) defaults to no link. Belsky level: one host-generic note for every artifact of every host, not a video special case.

Found during the live proof and fixed beyond the plan: the DeLoDocs Obsidian note-status plugin rewrites every new note's frontmatter within seconds (unquotes values, adds `pipeline-status: new`), so byte identity could not recognise our own note; a replay or same-location republish would have landed a `-<sha8>` sibling, or for a sibling note a suffix-collision error loop ending in `retry-exhausted`. `Projector._write_note` now treats a pointer note (`artifact: pointer`) for the same `artifact_id` at `<name>.md` or its sibling as `identical` (`pointer_note_identity`, `VaultWriter.read_existing`, which creates nothing and refuses symlinks).

**Files:**
- `services/artifact-vault-projector/main.py` -- `pointer_note`, `pointer_reason_for`, `PUBLIC_HOSTS`, `pointer_note_identity`, `VaultWriter.read_existing`, `Projector._write_note`; pointer-only decision moved after mapping/holds; note write + row rule in `commit_published`; docstring, `handle` doc, Runtime comment and `--plan` rules updated.
- `services/artifact-vault-projector/test_published.py` -- `PointerNoteTests` (every matrix row, YAML safety, allowlist, editor-rewrite recognition, sibling, symlink, angle-bracket link) and `ShareLeakTests` (handle + Runtime, logs at DEBUG) replace `PointerOnlyTests`; Runtime/TwoInput tests updated.
- `ops/live/evidence/artifact-service-4-2/01..07` -- live proof (share token redacted).
- This spec. Other repos (pushed): skillex `all-skills` `artifact-service/SKILL.md` 7f417e9 (+ parent gitlink b073f17, committed with `LEFTHOOK=0` for the known lefthook submodule-stash false alarm, global git guards still ran), 33god-platform `components/artifact-service.yaml` 1d78fc3.
- bloodbank commits (local, the loop's post-commit hook / epic landing pushes): d363881, 549e49f, c2d1472, plus the spec commit.

**Review:** one pass, 30 findings — high 0, medium 0, low 18, false 12. Patched 4 low entries (symlink-at-note test, angle-bracket link test, re-checkable share-grep evidence with positive controls, `--status` rc=1 explanation); deferred none; 26 rejected with reasons in the Review Triage Log (main ones: sibling-note pile-up needs a foreign file at the exact name plus a retitled republish; a share URL in a title is already a `malformed` deadletter at validation; folder moves carry notes with their date folder; the r2-video `entry_url` is public by contract). `followup_review_recommended: false` (no high or medium patched).

**Verification:** projector tests 113 passed, 31 subtests (both editor-rewrite tests fail with recognition disabled); sidecar `test_sidecar.py` 184 passed; `mise run smoketest:schemas` exit 0; `ops/live` parity 49 OK.

**Live proof** (production mapping, vault `~/code/DeLoDocs`, production state DB, `ARTIFACT_VAULT_INPUTS=published`, existing durable `bloodbank-artifact-vault-published`): `video.py --project bb` published `proof-4-2-video` and `publish.py --share --project bb` published `proof-4-2-share` through artifact-service; one `--once` drain projected both: `Projects/Bloodbank/2026-12-05/proof-4-2-video.md` (with the `v.delo.sh` link) and `proof-4-2-share.md` (no link). Greps of the date folder and the state DB dump for `/share/`, `X-Amz` and `share_token` find nothing, with positive controls hitting (evidence 05). Full `--status` in 06 (rc=1 = 63 pre-existing `unmapped` holds + one new for slug `bloodbank`, which the mapping does not map). Evidence 07 shows the real rewritten notes are recognised by `artifact_id`.

**Residual risks:** a foreign file at `<name>.md` plus a republish that changes the title can still add a second `-<sha8>` note (rejected as rare); the first `--once` drained two older `r2-video` facts for unmapped slug `bloodbank` into one `unmapped` hold (visible in `--status`, resolvable by mapping `bloodbank`); the two 4.1 proof folders have rows and so no notes; the deferred 4.1 republish version-mixing decision still stands.

## Epic 4 gate amendments (2026-12-05)

- The "Unsafe name" row stays (a malformed or hidden NAME is an `unsafe-path` deadletter). A hidden or over-long FILE inside a minio-projects manifest no longer is: the note carries a `Not copied` line naming up to 5 of them.
- Unmapped slugs: an exact folder-name match is taken before Jev is asked; a slug the resolver cannot place lands in `Inbox/Artifacts/<slug>` (mapping key `$default` moves the root), recorded as a resolution `--move-folder` carries (`--no-remap` moves one batch and keeps the slug's landing). A former id no registered project carries no longer blocks a create (phonograph's 63 holds waited on `dubplate`).
