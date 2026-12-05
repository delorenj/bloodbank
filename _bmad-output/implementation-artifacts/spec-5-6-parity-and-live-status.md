---
title: 'Story 5.6: Parity and live status'
type: 'feature'
created: '2026-12-05'
baseline_revision: '300112cfb4ce7c98322b667ca302903cf93ae1ae'
status: 'done'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-5-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-5-5-lock-writes-retire-legacy.md'
warnings: ['oversized']
deferred:
  - 'Vacuous-clean canary: require at least one covered post-cutover service write (or a per-bucket listing floor) during the soak, so an empty listing cannot count as clean.'
  - 'Audit coverage keys on max(ledger.updated_at) with no write-kind column; a later non-write ledger transition can mask a direct rewrite, and ledger pruning would cause false direct_write misses.'
  - 'Soak stall signal: alert when the zero streak stays at 0 for N days, and file tickets for the two known blockers (sidecar loop-clone attribution holds, hook-leg unpaired calls).'
  - 'Hook leg Candystore query timed out at 180 s during the live run while a concurrent artifact-parity run was active; concurrent runs have no lock.'
  - summary: >-
      The ops/live test suites (artifact-parity, live-gate) and the promtool rule test run in no mise task or CI step.
    evidence: |-
      mise.toml unittest discover entries cover only agent-hooks and cli/tests; .github/workflows/ci.yml has no ops/live step; spec-2-4 already records the same gap for ops/live. The unattended live gate (flip plus push) and the streak it reads are therefore guarded only by hand-run tests. Pre-existing for the whole ops/live tree; the fix is repo-wide wiring (a smoketest:live-ops task chained into smoketest:ops or CI, plus an automated promtool run).
    location: >-
      mise.toml, .github/workflows/ci.yml, ops/live/
    severity: medium
---

<intent-contract>

## Intent

**Problem:** Since the 5.5 lock (`ops/live/artifact-lock-cutover.json`, `2026-12-05T15:21:59Z`) the service is the only writer, but `artifact-parity.py`'s `published` leg still compares storage with Candystore events instead of auditing for direct writes. Nothing measures `artifact_parity_zero_streak_days`, nothing alerts when it resets, and nothing flips the Atlas record to `live` when the 7-day soak passes. So "done" for I-16 is not measured.

**Approach:**
- Rebuild the `published` leg as a cutover audit against the service's own sqlite (`location` + `ledger`).
- Track a zero streak per leg and overall in parity state, export it, and ntfy once per reset.
- Add a Prometheus rule file for the reset and for a stale parity run.
- Add a generic, scripted live gate (`ops/live/live-gate.py` plus one gate file per component) that a daily Candybar runs. When the streak reaches 7 days it flips the Atlas record, drops the marked "under construction" blocks from both skills, marks I-16 complete, and commits and pushes.
- Belsky level: the asker is "artifact-service needs its soak gate". The level above is any Atlas component whose `live` status is gated on a measured streak: the gate script reads a per-component JSON gate file, so the next component adds a file, not code.

## Boundaries & Constraints

**Always:**

*`published` leg becomes an audit*
- Read the cutover from `--cutover-file` (default `ops/live/artifact-lock-cutover.json`, field `cutover_utc`). A missing or unparseable file is a leg `error`.
- Storage locations come from these listings:
  - MinIO `projects`: `<project>/<date>/<name>/`, using the existing `minio_artifacts` rules (hubs, hidden and legacy `<project>/<uuid>/` layouts skipped).
  - `share`: `<token>/<name>/`.
  - `artifact-private`: `<slug>/<name>/`.
  - R2: `video.py --list` names.
- `artifact-private` is listed with an ephemeral `MC_HOST_<alias>`, built in a child env from the vault projector's read-only item (`ARTIFACT_PARITY_PRIVATE_OP_ITEM`, default `2azj69rbv4w5e46jk5vaz8e4s2`, fields `username`/`credential`, endpoint `https://s3.delo.sh`). Model it on `ops/live/rootbg.py`. It is never written to a file, argv or output.
- Service location keys, matching `contract.py:284-297`:
  - `minio-projects|<p>|<date>|<name>`;
  - `minio-share|<sha256(token)>|<name>`;
  - `minio-private|<slug>||<name>`;
  - `r2-video|<name>`.
- Read the service sqlite (`--service-db`, `mode=ro`): `location(location, artifact_id, deleted)` and `max(ledger.updated_at)` grouped by `artifact_id`.
- Classify each storage location whose newest object is newer than the cutover:
  - **`direct_write`**: no `location` row, or its `artifact_id` has no ledger row. Id `<host>:<p>/<date>/<name>`, `minio-share:<name>@<sha12>`, `minio-private:<slug>/<name>` or `r2-video:<name>`.
  - **`write_after_ledger`**: newest object newer than that artifact's last ledger `updated_at` plus `--republish-slack-minutes` (30). Id suffix `#after-ledger`.
  - **`present_after_delete`**: the location is `deleted=1` but objects remain. Id suffix `#after-delete`.
  - Otherwise covered.
- Locations whose newest object is younger than grace count as pending, never a miss. Locations not newer than the cutover count in the detail as `pre_cutover_locations`. Post-cutover objects in a non-standard layout count in the detail as `nonstandard_layout_objects_after_cutover`, never a miss.
- The leg no longer queries Candystore; facts are the `command` leg's job. The share token never appears in output; only its sha256 prefix may.

*`sidecar` leg*
- It is already rebased on commands (5.2). Keep its semantics. Fix the stale "vs artifact.created" wording in the Candybar manifest comment.

*Zero streak (`<state_dir>/streak.json`)*
- Updated only on a run that covers every leg in `ALL_LEGS` and writes state (not `--no-state`).
- Per leg:
  - ok with 0 missing: `zero_since` stays, or becomes `now` if unset;
  - ok with misses: `zero_since = null`;
  - `error`: unchanged, unless the leg's `last_ok` is older than `--streak-max-gap-hours` (6) or unset, in which case `zero_since = null` (a blind leg is not a clean leg).
- Overall: `zero_since` is the latest leg `zero_since` when every leg has one, else `null`. A running overall streak that becomes `null` is a reset. A reset increments `resets` and records `last_reset_at`, `last_reset_streak_days` and `last_reset_legs`.
- Metrics, appended to the existing textfile (labels are leg names only):
  - `artifact_parity_zero_streak_days` (overall, float days);
  - `artifact_parity_leg_zero_streak_days{leg}`;
  - `artifact_parity_zero_streak_resets_total` (counter).
  - Partial runs export the stored state unchanged. No state means 0.
- Reset alert: with `--alert` and state enabled, when `resets > reset_alerted` send ONE ntfy (`artifact-parity: zero streak reset`) naming the lost days and legs. On success set `reset_alerted = resets`. A failed or silent ntfy retries next run. This is separate from the new-miss dedupe.

*Prometheus (`~/code/33GOD/monitoring`)*
- New `prometheus/rules/artifact-parity.yml`, listed in `prometheus/prometheus.yml`:
  - `ArtifactParityZeroStreakReset`: `increase(artifact_parity_zero_streak_resets_total[2h]) > 0`, severity `warning`;
  - `ArtifactParityStale`: `time() - artifact_parity_last_run_timestamp_seconds > 10800` for 15m, severity `warning`.
- `prometheus/tests/artifact_parity_test.yml` for both rules, passing under `promtool test rules` (in the `prometheus` container).
- Hot-reload, then read the loaded group back from `/api/v1/rules`.
- Commit and push `monitoring`, then bump the 33GOD pointer for it.

*Live gate*
- `ops/live/live-gate.py --gate ops/live/live-gates/<id>.json [--apply] [--no-git]`.
- Gate file fields:
  - `id`, `initiative`, `streak_state` (`~` allowed), `min_days`, `max_state_age_hours`, `marker`;
  - `atlas_record`, `initiatives`, `initiative_heading`, `marker_files` (absolute with `~`).
- Exit codes:
  - 2: state missing, unreadable, or its `last_full_run` is older than `max_state_age_hours`;
  - 0: not met (a JSON summary with the streak and what blocks it);
  - when met: apply, or print the plan without `--apply`;
  - 1: an apply step failed.
- Apply steps, each idempotent:
  1. Delete every `<marker> begin` … `<marker> end` line block (marker lines included) in `marker_files` and `atlas_record`.
  2. Set the Atlas top-level `status:` to `live` and add one header comment line naming the date and streak. Verify with `yaml.safe_load` that `status == "live"`.
  3. Insert `**Status (<date>, scripted live gate): complete.** …` with a `<!-- <marker> complete -->` line directly under `initiative_heading`, unless it is already present.
  4. For every touched repo: `git add -- <paths>`, `git commit -- <paths>`, then `git push || (git pull --rebase --autostash && git push)` (the atlas-drift pattern). If the repo has a superproject, commit and push its gitlink the same way.
- Gate file `ops/live/live-gates/artifact-service.json`:
  - `initiative` `I-16`, `min_days` 7, `max_state_age_hours` 3, marker `live-gate:I-16`;
  - files: `~/code/skillex/all-skills/artifact-service/SKILL.md`, `~/code/skillex/all-skills/artifacts/SKILL.md`, `~/code/33GOD/33god-platform/components/artifact-service.yaml`, `~/code/33GOD/_bmad-output/planning-artifacts/initiatives.md`.
- Markers placed now (skillex, then 33GOD):
  - artifact-service SKILL: the whole `## Construction status` section (gaining a 5.6 row); the intro clause pointing at it; the "Building I-16" bullet; the soak sentence in "Verify parity"; and the last line, which becomes a marked note that the gate removes these blocks.
  - artifacts SKILL: a marked one-line soak note in the I-16 banner.
  - Atlas yaml: the stale header comment block (`# live-gate:I-16 begin/end`).
  - Update "Verify parity" outside the markers for the audit, streak metrics and gate.
- Candybar `~/code/33GOD/.candybars/artifact-live-gate.candybar.toml`:
  - exec, daily `40 9 * * *`, workdir 33GOD root;
  - argv `/bin/sh -c` that exits 0 with a "not landed" line when `bloodbank/ops/live/live-gate.py` is absent (the epic lands it in the shared checkout), else runs `python3 -I` on it with `--gate bloodbank/ops/live/live-gates/artifact-service.json --apply`;
  - `on_failure` ntfy like artifact-parity;
  - register, read back, `candybar run --wait`, commit and push.

**Never:**
- Never flip the Atlas record, drop the markers or mark I-16 complete by hand in this story (the streak is 0 today).
- Never write `sprint-status.yaml`. Do not `git pull/rebase/reset/push` this repo (loop mode).
- No secret in any file, argv, log or evidence. No ids in metric labels.
- No change to the service, sidecar, vault projector, MinIO policies or credentials. Never restart the full stack, n8n or hermes-gateway.
- Do not fix the sidecar's loop-clone attribution holds or the hook leg's interrupted-call noise here (record them as soak risks).

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Service write after cutover | location row + ledger row, objects older than ledger update | covered | — |
| Direct write | `projects/p/2026-12-06/x/` newer than cutover, no location row | miss `minio-projects:p/2026-12-06/x` class `direct_write` | — |
| Rewrite over a service location | objects 2h newer than last ledger update | miss `…#after-ledger` | — |
| Pre-cutover object | newest mtime ≤ cutover | ignored, counted | — |
| Cutover file missing | — | leg `error` | streak not advanced for that leg |
| Private listing creds missing | `op read` fails | leg `error` | message names the item id only |
| Streak running, a leg misses | 3.2 days → miss | overall 0, `resets`+1, one ntfy | ntfy failure retries next run |
| Leg unreadable 7h | error runs only | that leg's `zero_since` cleared | — |
| `--legs published` run | partial | streak state untouched | — |
| Gate, streak 7.1 d, `--apply` | state fresh | files flipped, committed, pushed | push conflict → pull --rebase --autostash, else exit 1 |
| Gate, state 5 h old | — | exit 2 | Candybar on_failure pages |
| Gate rerun after flip | already live | no-op, exit 0 | — |

</intent-contract>

## Code Map

- `ops/live/artifact-parity.py`:
  - `Sources.mc_list` l.170 (add the private child-env path) and `r2_videos` l.191;
  - `minio_artifacts`/`nonstandard_recent`/`share_artifacts` l.324-374 (reuse);
  - `leg_published` l.377-460 (rewrite);
  - `build_report` l.896, `render_metrics` l.912 (append the streak blocks);
  - `send_ntfy` l.1002, `apply_alert` l.1021, `main` l.1096 (streak update plus reset alert), `parse_args` l.1061 (`--cutover-file`, `--streak-max-gap-hours`);
  - module docstring l.8-18 (published text).
- `ops/live/test_artifact_parity.py`: `FakeSources` l.38-98 (service db gets real `location`/`ledger` columns from `services/artifact-service/artifact_service/ledger.py` schema, loaded l.23-27; `mc_list` handles `artifact-private`); `PublishedLeg` l.111-196 (rewrite); `OutputsAndAlerts` (streak and metrics).
- `ops/live/artifact-lock-cutover.json`: the cutover (read only).
- `ops/live/rootbg.py`: the ephemeral `MC_HOST_` pattern.
- `services/artifact-service/artifact_service/contract.py:284-305`: location keys and storage prefixes (read only).
- `ops/systemd/artifact-vault-projector/artifact-vault-projector.env.op:11-13`: the private read item.
- New `ops/live/live-gate.py`, `ops/live/live-gates/artifact-service.json`, `ops/live/test_live_gate.py`.
- `~/code/33GOD/.candybars/artifact-parity.candybar.toml`: stale comments. New `artifact-live-gate.candybar.toml` beside it (33GOD tree is dirty; commit only these paths).
- `~/code/33GOD/monitoring/prometheus/{prometheus.yml,rules/,tests/}`: the container mounts this directory at `/etc/prometheus`; reload with `curl -X POST localhost:9472/-/reload`. `monitoring` is a 33GOD submodule.
- `~/code/33GOD/33god-platform/components/artifact-service.yaml`: header comment l.1-5, `status: partial`. `scripts/atlas.py:67` `STATUSES` contains `live`. atlas-drift re-renders `atlas.json` (do not render here).
- `~/code/33GOD/_bmad-output/planning-artifacts/initiatives.md:1129` `## I-16 …`; I-5 l.318 is the `**Status (…)**` precedent.
- `~/code/skillex/all-skills/artifact-service/SKILL.md` l.10, 38-93 (Construction status and its tables), 99, 145-153, 170; `artifacts/SKILL.md` l.18-24 banner. A submodule of `~/code/skillex`: bump the pointer.
- `~/code/33GOD/33god-platform/scripts/atlas-drift.sh:33-38`: the commit and push pattern.

## Tasks & Acceptance

**Execution:**
1. `ops/live/artifact-parity.py` and tests:
   - the audit `published` leg with private listing;
   - streak state, metrics and reset alert;
   - the new args and docstring.
   - Tests: the audit cutoff (pre/post cutover, legacy layout); each class; share/private/r2 keys; grace; cutover-file error; private listing failure → error; streak start/advance/reset/gap/partial-run; reset ntfy once, retry on failure; metrics render.
2. `ops/live/live-gate.py`, `live-gates/artifact-service.json`, `test_live_gate.py`. Tests cover:
   - marker strip;
   - Atlas flip with the YAML check;
   - initiative insert idempotent;
   - not-met, stale and met-dry-run exits;
   - `--apply --no-git`;
   - commit and push against a temp bare remote, including a superproject gitlink bump.
3. skillex `all-skills/artifact-service/SKILL.md` and `artifacts/SKILL.md`: markers, the 5.6 row, parity doc. Commit and push, then bump the skillex pointer.
4. 33GOD: Atlas yaml markers, both candybar manifests. Register `artifact-live-gate`, read it back, run it with `--wait`, commit and push only those paths.
5. monitoring: the rule file, its test, the `prometheus.yml` entry. Run promtool, reload, read back the rules, commit and push, bump the 33GOD pointer.
6. Live proof:
   - run the loop clone's `artifact-parity.py --alert --soft-exit` (all legs);
   - show the streak metrics in the textfile and through Prometheus `/api/v1/query`;
   - run `live-gate.py` (dry) and show exit 0 with "not met".

**Acceptance Criteria:**
- Given `artifact-parity.py`, when it runs, then the `published` leg reports post-cutover locations without a service location or ledger row as `direct_write` (pre-cutover and legacy-layout locations ignored), the `sidecar` leg compares captures to commands, and the textfile carries `artifact_parity_zero_streak_days`.
- Given the zero streak, when a running streak resets, then the hourly artifact-parity Candybar sends one ntfy, and Prometheus has `ArtifactParityZeroStreakReset` loaded (read back from `/api/v1/rules`).
- Given the `artifact-live-gate` Candybar, when `artifact_parity_zero_streak_days >= 7` on every leg, then the script, never a human, flips `artifact-service.yaml` to `live`, removes the `live-gate:I-16` blocks from both skills, marks I-16 complete in `initiatives.md`, and pushes. Below 7 it changes nothing.

## Spec Change Log

## Review Triage Log

Iteration 1 (4 layers: blind, edge-case, verification-gap, intent-alignment). Patches landed in loop clone `5a10221`, monitoring `c6d99af` and 33GOD `38d5bf3`.

- **patch** (live-gate): a rerun after a failed commit or push reported a no-op and never landed. It now checks dirty or unpushed target repos and the superproject gitlink, and lands them as `landed pending`.
- **patch** (live-gate): push on a detached HEAD now resolves the remote default branch, pushes `HEAD:refs/heads/<branch>`, and fetches and rebases before retrying.
- **patch** (live-gate): `relative_to` resolves both paths first.
- **patch** (live-gate): `load_gate` type checks.
- **patch** (live-gate): `required_legs` must be present, and a malformed leg entry blocks the gate. A test ties it to `ALL_LEGS` and to real `update_streak()` output.
- **patch** (live-gate): marker lines must match exactly.
- **patch** (live-gate): the completion text and runner name moved into gate fields.
- **patch** (live-gate): no regex fallback when PyYAML is missing.
- **patch** (parity): a gap between whole runs longer than `--streak-max-gap-hours` clears every leg and counts as a reset (`gap`).
- **patch** (parity): a corrupt `streak.json` counts as a reset (`state-unreadable`) instead of a silent zero.
- **patch** (parity): secrets are scrubbed before truncation.
- **patch** (parity): an unparseable ledger time is a miss, and the ledger max time is computed in Python.
- **patch** (parity): unparseable mtimes and non-standard share and private keys are counted in the detail.
- **patch** (parity): a delete younger than grace is pending, which closes the listing-vs-sqlite race.
- **patch** (parity, verification gap): a test builds location keys with the service's own `CommandView` and `DeleteView`.
- **patch** (parity + Prometheus): new metric `artifact_parity_last_full_run_timestamp_seconds`. `ArtifactParityStale` now uses it with `or absent(...)`, and promtool has an absent-series case.
- **defer**: vacuous-clean canary.
- **defer**: write-kind ledger coverage.
- **defer**: soak stall alert plus tickets for the two blockers.
- **defer**: hook-leg query timeout and concurrent runs. All four are in the frontmatter.
- **reject**: reset ntfy after an earlier non-alert run. Catching up is intended, and the Prometheus counter alert fires anyway.
- **reject**: `--no-state` exporting the stored streak. The spec's "no state means 0" refers to a missing file.
- **reject**: `LEFTHOOK=0` on gitlink commits. It is the established convention for submodule bumps.
- **reject**: removing the "not landed" Candybar guard. It is needed until the epic lands `live-gate.py` in the shared checkout.
- **reject**: intent reading B (awaiting-operator). The 7-day streak is a measured soak run by a Candybar, not a human action. AC3 is met by the scripted mechanism. The flip itself is forbidden by hand in this story.

### 2026-12-05 — Review pass
Follow-up pass (4 layers: blind, edge-case, verification-gap, intent-alignment) over the loop clone diff since `300112c` plus the skillex, monitoring and 33GOD commits. Patches are in the loop clone only.
- verdicts: 38 findings — high 0, medium 12, low 19, false 7, maybe-false 0
- findings:
  - Blind hunter:
    - `[low]` `[patch]` In `land()`, the gitlink commit message grows ("…: bump a: bump b") with two or more superprojects. Fix: the base message is computed once before the loop, and each bump uses its own `msg`. The new dirty-submodule test checks that the super commit subject has exactly one `: bump`.
    - `[false]` `[reject]` PyYAML missing under `/usr/bin/python3 -I` first fails on day 7. The verification-gap layer confirmed that PyYAML imports under the exact argv. The dry gate run in this pass also ran under `-I`.
    - `[medium]` `[patch]` A partial `--alert` run rewrites `streak.json`, which contradicts "updated only by a full run". Fix: `main()` runs `apply_reset_alert` and the post-alert streak write only when `full_run`. The new test `test_a_partial_alert_run_leaves_the_state_alone_even_when_it_is_corrupt` fails on the old code.
    - `[low]` `[reject]` An unreadable file sets `resets=1`, so the counter is not monotonic. When the old counter was 1, the `increase()` alert stays silent. The intent's alert is the ntfy, and that still fires. The Prometheus side is a second signal. Making the counter monotonic needs extra state for a rare corrupt-file case.
    - `[low]` `[reject]` Unclassifiable objects (non-standard layout, unparseable mtime) never count as misses. The intent says non-standard layouts count "in the detail …, never a miss". `mc` always emits parseable ISO mtimes, so promoting them to misses would add branches for a case that does not happen.
    - `[low]` `[reject]` The audit only checks one direction (no direct-delete check). The intent's class list is exhaustive ("Otherwise covered") and the problem it names is direct writes. The 5.5 MinIO policies already deny deletes to non-service users.
    - `[medium]` `[defer]` A direct overwrite within the 30-minute slack, or one behind a later ledger touch, counts as covered. Carried: same claim as the frontmatter deferral "Audit coverage keys on max(ledger.updated_at)". The code still reads as logged. The 30-minute slack is the intent's own value.
    - `[low]` `[reject]` Boundary mismatch: `nonstandard_recent` uses `>=` and `_count_stray` uses `>`. It only shifts a detail counter for an object stamped at exactly the cutover second, and never affects a miss.
    - `[low]` `[reject]` A successful flip sends no ntfy, and the "not landed" guard is silent. The intent requires the guard to exit 0 with a line. A flip shows up as commits on three remotes and in the atlas-drift render. A success page is a feature, not a defect.
    - `[medium]` `[defer]` Known soak blockers have no owner or ticket. Carried: same claim as the frontmatter deferral "Soak stall signal … file tickets for the two known blockers".
    - `[false]` `[reject]` The Candybar has no cwd and relative paths. The registered runner reads back `workdir: /home/delorenj/code/33GOD`, which is Candybar's project-root default (`project.py:259-261`), and `bloodbank/ops/live` exists there.
    - `[false]` `[reject]` The "UNDER CONSTRUCTION" banner is not marked. A grep of both skills finds no "construction" text outside `live-gate:I-16` blocks except the section the markers wrap, and the I-16 banner in `artifacts` says "live since story 5.5".
    - `[false]` `[reject]` `--window-days` is unused by the published leg but still printed. The command leg uses `window_days` (`artifact-parity.py:932,996`), so the report field is live. `PRIVATE_ENDPOINT` is the intent's fixed endpoint.
    - `[false]` `[reject]` A reset pages twice, and the stale and gate thresholds are not tied together. Both alert channels and both 3 h values are set by the intent.
  - Edge-case hunter:
    - `[medium]` `[patch]` A partial `--alert` run writes `streak.json`. Same root cause and fix as the blind-hunter row above.
    - `[low]` `[patch]` A truthy but unparseable leg `zero_since` is never repaired, so the overall streak stays null. Fix: `update_streak` keeps `zero_since` only when `parse_ts` succeeds, otherwise it starts it at `now`. Covered by the new test `test_an_unparseable_leg_start_is_replaced_by_a_clean_run`.
    - `[low]` `[reject]` Stray and unparseable-mtime objects are not misses. Same as the blind-hunter row: the intent mandates detail only.
    - `[low]` `[reject]` A future `cutover_utc` audits nothing. The cutover is a committed, past 5.5 record, and a typo guard adds a branch. The "empty listing counts as clean" half is carried in the vacuous-clean deferral.
    - `[medium]` `[defer]` The slack or a failed ledger row masks a direct write. Carried: write-kind ledger coverage deferral.
    - `[low]` `[reject]` Deleting `streak.json` restarts the soak silently. The intent says "No state means 0" for a missing file, and deleting the state dir is a deliberate operator act. Detecting it would need a heuristic cross-check.
    - `[false]` `[reject]` The gate flips while a leg is blind, or with a future `last_full_run`. The intent's streak rules keep a blind leg's `zero_since` for up to 6 h by design. The state is written by the same host's clock.
    - `[medium]` `[patch]` Unrelated dirt in the skills submodule makes `pending()` report "uncommitted", and `land()` then fails to commit. Every post-flip run exits 1 and pages. Fix: both `git status` calls use `--ignore-submodules=dirty`. Covered by the new test `test_unrelated_dirt_in_the_submodule_neither_blocks_the_flip_nor_the_noop_rerun`, which fails on the old code. Live `~/code/skillex` shows ` M all-skills` today.
    - `[low]` `[reject]` Unrelated unpushed commits are pushed, and `no-op` waits for them. Pushing the checked-out branch is the owner's standing rule and the atlas-drift pattern, and the following run is a no-op.
    - `[medium]` `[patch]` A rebase conflict leaves the shared checkout mid-rebase. Fix: `push()` runs the rebase with `check=False`, runs `git rebase --abort` on failure, then raises `GateError`. Covered by the new test `test_a_rebase_conflict_is_aborted_and_exits_1`, which fails on the old code.
    - `[low]` `[reject]` An `OSError` in the write loop gives a traceback and half-written files. The run still exits non-zero, so `on_failure` pages, and the rerun's `plan_edits` recomputes and finishes the remaining edits. Rollback machinery is not worth it for a disk-full case.
    - `[low]` `[reject]` A lone `end` marker or a nested `begin` leaves residue. The tracked files carry balanced, unnested markers, which the existing test `test_the_tracked_skill_and_atlas_files_strip_clean_with_the_strict_marker_match` checks. A guard adds branches.
    - `[low]` `[patch]` The commit message grows in the chain loop. Same root cause and fix as the blind-hunter row.
    - `[low]` `[reject]` CRLF Atlas or NaN gate numbers. The Atlas yaml is LF, and the gate file is authored in-repo. Guards add branches for inputs nobody writes.
    - `[false]` `[reject]` Candybar cwd or PyYAML under `-I`. Same refutation as the blind-hunter rows: the registered `workdir` is the 33GOD root, and PyYAML imports under `-I`.
    - `[medium]` `[patch]` The docstring claim "updated only by a run that covers every leg" was false for `--alert`. Same root cause as the partial-run row. It is true after the fix.
    - `[low]` `[reject]` The claim "every location newer than the cutover must be known" does not hold for non-standard layouts. The intent defines those as detail only, and the claim concerns standard locations.
  - Verification gap:
    - `[medium]` `[patch]` A dirty submodule blocks the post-flip no-op rerun. Same root cause and fix as the edge-case row, and the requested test was added.
    - `[medium]` `[defer]` The `ops/live` and promtool tests run in no mise task or CI step. This is pre-existing for the whole `ops/live` tree, and the fix is repo-wide wiring. Added to the frontmatter `deferred`.
    - `[medium]` `[patch]` (other finding) A partial `--alert` run writes `streak.json`. Same root cause and fix as the blind-hunter row.
  - Intent alignment:
    - `[low]` `[reject]` `ArtifactParityStale` has been firing since the rules loaded, because the shared checkout still runs the pre-5.6 script, which exports no `last_full_run`. This is the designed "never ran a full run" signal. It clears when the epic lands the loop clone code in the shared checkout, and that landing is the orchestrator's job.
    - `[medium]` `[patch]` Reading C2: a partial `--alert` run persists alert bookkeeping in `streak.json`. Same root cause and fix as the blind-hunter row, so the code now implements C1.
    - `[low]` `[reject]` The "generic" script carries artifact-specific defaults (`DEFAULT_COMPLETE_NOTE`, `DEFAULT_RUNNER`, and the script path in the commit body). Both are overridable gate fields. The path is the script's real location, so the next component only adds a gate file.
    - `[low]` `[reject]` The Candybar `run --wait` only exercised the "not landed" guard. The intent forbids a live flip now. The apply path is covered against temp bare remotes. The loop clone gate dry run against real state under `-I` exits 0 with `met: false`, re-run in this pass.

## Design Notes

- **Why the service sqlite and not Candystore.** "Only the service writes" is a storage-vs-service question. The service's `location` table is written in the same transaction as the ledger row, so a location with no row is by construction a write the service never made. Candystore coverage stays in the `command` leg.
- **Why markers.** The gate must remove "under construction" text unattended and idempotently. A begin/end line pair is the only shape a script can delete without guessing at prose; HTML comments are invisible in rendered Markdown, and `#` comments are inert in YAML.
- **Soak risks known today:** the sidecar leg holds 30 unresolved attribution holds and gains new ones from loop-clone writes (`~/code/bloodbank-loop` is not a registry path). The hook leg shows about 5 unpaired tool calls per 24 h. Until those are resolved the streak cannot start. That is the soak gate doing its job, not this story's scope.

## Verification

**Commands:**
- `python3 -m pytest ops/live -q -p no:cacheprovider` -- expected: all pass
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass
- `mise run smoketest:schemas` -- expected: exit 0
- `docker exec prometheus promtool test rules /etc/prometheus/tests/artifact_parity_test.yml` -- expected: SUCCESS
- `curl -s localhost:9472/api/v1/rules | jq '.data.groups[].rules[].name' | grep ArtifactParity` -- expected: both rules
- `python3 ops/live/artifact-parity.py --alert --soft-exit` then `grep zero_streak ~/.local/state/node-exporter-textfile/artifact-parity.prom` -- expected: the three metrics
- `python3 ops/live/live-gate.py --gate ops/live/live-gates/artifact-service.json` -- expected: exit 0, `met: false`
- `cd ~/code/33GOD/candybar && uv run candybar show artifact-live-gate -n 3` -- expected: registered, a terminal run


## Auto Run Result

**Status: done.** This was a follow-up review pass on a `done` spec.

**Summary of the implemented change (unchanged from the first pass)**
- In `artifact-parity.py`, the `published` leg is now a cutover audit against the service sqlite. It covers the private bucket through an ephemeral read-only `MC_HOST`.
- The script keeps a per-leg and overall zero streak. Gaps and a corrupt state file count as resets. It exports the streak and reset metrics and sends one ntfy per reset.
- Prometheus has `ArtifactParityZeroStreakReset` and `ArtifactParityStale` loaded.
- A generic scripted live gate (`ops/live/live-gate.py` plus a per-component gate JSON) is run daily by the `artifact-live-gate` Candybar. At 7 days on every leg it strips the `live-gate:I-16` blocks, flips Atlas to `live`, marks I-16 complete, and commits and pushes.

**Files changed in this pass (loop clone, committed locally; not pushed, per loop mode)**
- `ops/live/artifact-parity.py`: a partial `--alert` run no longer writes `streak.json`. A leg `zero_since` that cannot be parsed is restarted, not kept.
- `ops/live/live-gate.py`:
  - unrelated dirty content inside a submodule no longer blocks a commit or keeps the gate in "pending" (`--ignore-submodules=dirty`);
  - a failed rebase is aborted before the gate raises;
  - the gitlink bump message no longer grows across superprojects.
- `ops/live/test_artifact_parity.py`: two regression tests (a partial alert run on a corrupt file, and an unparseable leg start).
- `ops/live/test_live_gate.py`: two regression tests (a dirty submodule on flip and on rerun, plus the bump subject; a rebase conflict that is aborted). All four new tests fail on the pre-patch code.

**Review findings:** 38 in total.
- Patched: 6 entries (12 rows). The entries are partial-run streak write (medium), dirty submodule (medium), rebase abort (medium), unparseable `zero_since` (low) and gitlink message growth (low).
- Deferred: 1 new (the `ops/live` and promtool tests are not in mise or CI, medium). Four rows were carried onto existing deferrals.
- Rejected: 19 rows, each with its reason, in the 2026-12-05 Review pass entry of the Review Triage Log. Twelve of them are low: non-monotonic reset counter, unclassifiable objects, one-direction audit, boundary `>=`/`>`, no success ntfy, future cutover, deleted state file, unrelated unpushed commits, `OSError` mid-write, unbalanced markers, CRLF/NaN, and the claim scope for non-standard layouts. The other seven are false: PyYAML under `-I`, Candybar cwd (twice), the construction banner, `window_days`, the double page, and the gate flipping while a leg is blind.
- Intent-alignment rejects (low): `ArtifactParityStale` is firing until the epic lands, the defaults are artifact-specific, and the Candybar run only exercised the guard branch.

**Follow-up review recommended: false.** This was a follow-up pass and it patched no `high`. Patched counts by verdict: high 0, medium 3, low 2.

**Verification**
- `python3 -m pytest ops/live -q`: 211 passed, plus 35 subtests. With the source patches stashed, the 4 new tests fail.
- Service tests: 687 passed.
- `mise run smoketest:schemas`: exit 0.
- `promtool test rules artifact_parity_test.yml`: SUCCESS.
- `/api/v1/rules`: `ArtifactParityZeroStreakReset` is ok and inactive. `ArtifactParityStale` is ok and firing, as expected until the epic lands the script in the shared checkout.
- Live `artifact-parity.py --alert --soft-exit` from the loop clone:
  - `published` audit ok with 0 missing, 8 locations expected after the cutover, 521 before it, and every non-standard counter at 0;
  - the textfile carries `artifact_parity_zero_streak_days`, the per-leg streak, `resets_total` and `last_full_run`;
  - it exited 2 because the hook leg's Candystore query timed out at 180 s (the known deferral).
- `python3 -I ops/live/live-gate.py --gate ops/live/live-gates/artifact-service.json`: exit 0, `met: false`.

**Residual risks**
- The streak cannot start while the sidecar leg holds 31 attribution holds and the hook leg times out or shows unpaired calls. This is deferred.
- `ArtifactParityStale` keeps firing until the epic lands 5.6 in the shared `~/code/33GOD/bloodbank` checkout.
- The `ops/live` suites are guarded only by hand runs. This is deferred.
