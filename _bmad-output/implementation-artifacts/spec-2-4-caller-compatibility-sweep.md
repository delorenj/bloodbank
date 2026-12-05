---
title: 'Story 2.4: Caller compatibility sweep'
type: 'chore'
created: '2026-12-04'
status: 'done'
baseline_revision: 'e2e6b918955ca6313005323cf7b0857f6ed79a76'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-2-context.md'
warnings: ['oversized']
deferred:
  - summary: >-
      The ops/live harness tests (test_artifact_caller_compat.py, like the sibling test_artifact_parity.py and test_bb41_consumer_retirement.py) run in no mise task or CI step, so the anchor-drift and verdict guards protect only when run by hand.
    evidence: |-
      mise.toml and .github/workflows/ci.yml discover only services/* and cli/tests; grep for test_artifact_caller_compat / ops/live finds no task. The gap is a convention of the whole ops/live directory, predating this story; close it for every ops/live test in one change.
    location: >-
      mise.toml (unittest tasks), .github/workflows/ci.yml, ops/live/test_*.py
    severity: medium
---

<intent-contract>

## Intent

**Problem:** Story 2.5 flips `publish.py` to the service by default, but nobody has shown that the scripts that shell `publish.py` survive the via-service receipt: no `event`/`entry_content_type` keys, new `state`/`command_id`, `pending` with exit 0 and no index URLs, a stderr `pending:` notice. `bus.py --pending` also shows no age for a spooled command.

**Approach:** Prove every caller one level up, for any script that shells `publish.py`, not only the nine named ones. Add a reusable receipt fixture to the artifacts skill. It installs a `publish.py` stand-in under a scratch HOME that runs the real `publish.py` code with only the bus round trip replaced. Add a bloodbank harness that runs each caller's real parse path against `published`, `duplicate`, `pending` and `rejected` receipts and writes the per-caller proof table. Fix any caller that fails in its own repo. Add ages to `bus.py --pending`. Run the atlas and factory publishers once against the live service.

## Boundaries & Constraints

**Always:** Callers run their real code, either the whole entry point or the exact block extracted from the current file by anchors, and a missing anchor fails loudly. The stand-in refuses to run unless `ARTIFACTS_VIA_SERVICE=1`, so a probe can never fall into the legacy upload path. `pending` comes from the real `bus.submit_command` against an unreachable bus URL, and the spool goes under the scratch HOME. Clients stay stdlib-only and parse on Python 3.9. Commit only the touched paths in each repo (`git -C <repo> commit -- <paths>`), push, and bump the skillex `all-skills` gitlink. For the live proof, use the loop-clone drop-in only while it runs (staged refs need epic 2 code), remove it afterwards, and record the receipts in the evidence.

**Never:** Change the flag default (that is 2.5). Write or revert `sprint-status.yaml`. Touch other agents' dirty files in shared repos. Let a probe publish to real storage, except in the `--live` mode. Copy caller parse code into the harness (extract it from the file instead). Print credentials or share tokens.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Published | stand-in state `published` | every caller gets the https URL and its success path; harness row `ok` | — |
| Duplicate | state `duplicate` | same as published (ok:true, exit 0, URL last) | — |
| Pending (service down) | bus URL unreachable | publish.py exit 0, `state: pending`, URL last, no index keys; every caller gets the URL and succeeds; spool entry exists under scratch HOME | — |
| Rejected | state `rejected` | publish.py exit 1, no stdout URL; every caller takes its failure path (no URL accepted) | caller's own error message/exit |
| Anchor drift | a caller file no longer contains its extraction anchor | harness row `error: anchor not found`, harness exits 1 | — |
| Legacy guard | stand-in run without `ARTIFACTS_VIA_SERVICE=1` | stand-in exits 2 with a clear message, nothing uploaded | — |
| `--pending` | one spooled command | row has `entry_url`, `spooled_at`, `age_seconds` (≥0 int), `sends`, `due_in_seconds` | — |

</intent-contract>

## Code Map

- `~/code/skillex/all-skills/artifacts/scripts/publish.py` -- READ-ONLY: `via_service_publish` L440-L533 builds the receipt. published/duplicate get `verified`, `ok`, `state`, `command_id`, `idempotency_key`, `event_ids` and index URLs (when the reply has them). pending/superseded get `ok`, `state`, `command_id`, `idempotency_key` and a stderr `artifacts: pending:` line. rejected/failed print `service_failure` JSON on stderr and exit 1. stdout is the JSON receipt, then the URL. The legacy receipt (L612-L622) carries `entry_content_type` and `event`, which via-service does not.
- `.../scripts/bus.py` -- `bus_urls()` L127 (env + `DEFAULT_URLS` fallback, so pending needs `bus_urls` patched, not only the env), `submit_command` L1637 (pending on unreachable bus), `pending_commands` L1517 (add `spooled_at`/`age_seconds`, from `entry["spooled_at"]` as `command_status` L1540 does), `main --pending` L1744.
- `.../scripts/test_publish_service.py` -- `make_reply(cmd, state)` L46: the service-shaped reply to reuse in the stand-in (check that it imports without pytest; move it into the fixture module if not, and have the test import it from there).
- `.../scripts/test_bus.py` -- the home for the `--pending` age test.
- Callers (parse path → probe):
  - `~/code/33GOD/33god-platform/scripts/atlas.py` `cmd_hubs` L974-L1012: last stdout line + rc. Probe: `atlas.py hubs --publish --out <tmp> --skillex <fake>`, where the fake prints a captured real `skillex graph --json --context catalog` envelope.
  - `.../scripts/atlas-drift.sh` L67-L68: `tail -1` + `case https://*`. Probe: extract the `URL="$(python3` … `esac` block, run it in bash with `OUT`.
  - `.../scripts/factory-forge.sh` L225-L234: `tail -1` + `case`. Probe: extract `SHOWCASE_URL=""` … the `fi` before `ledger shipped`, with `PY`, a stub `FORGE` (`showcase` exits 0), `RUN`, `ID`, `PUBLISH`.
  - `~/code/33GOD/33god-platform/waybill/waybill/publish.py` `publish()` L44-L93: JSON receipt `ok is True` + `entry_url`. Probe: call `publish(file)` with `WAYBILL_PUBLISH_SCRIPT` set to the stand-in.
  - `~/code/skillex/all-skills/asks-ledger/scripts/asks.py` `cmd_publish` L546-L570: rc + last line. Probe: `asks.py publish <copy of test_asks.ledger fixture>` with HOME = scratch.
  - `~/code/33GOD/holocene/apps/api/src/reviews.ts` `defaultPublisher` L102-L109: last line, `JSON.parse` of the lines before it, `ok` and `entry_url === url`, using `/usr/bin/python3` (3.13). Probe: `node --import tsx` in `apps/api`, calling `defaultPublisher` with `HOLOCENE_PUBLISH_PY` set to the stand-in.
  - `~/code/tolt/tools/owner-desk/build.mjs` L129: `execFileSync` with stdio inherit, so only the exit code counts. Probe: copy `build.mjs` + `classify.mjs` into `<tmp>/tools/owner-desk/` (ROOT is then tmp), put a fake `px` on PATH that returns empty JSON, and set HOME = scratch.
  - `~/code/green-in-between/native/tools/qa/match_live.py` (`PUBLISH`, `PUBLISH_URL`), with its parse in `match_two_device.default_publish` L499-L509: last line + `startswith(PUBLISH_URL)` + rc. Probe: import with HOME = scratch, ctx = `SimpleNamespace(runner=android_novice.subprocess_runner)`.
  - `.../qa/android_novice.py` `real_publish` L1239-L1246: same check. Same probe style.
  - Discovered (tenth caller): `~/.config/zshyzsh/starship/install.sh` L295-L301, `--publish` with `--share --share-token`: rc only, URL printed from its own `publish_url`. Probe: extract the `python3 … publish.py` command and run it with the stand-in under `set -e` semantics.
- `ops/live/artifact-service-share-proof.py` -- pattern for an `ops/live` proof: stdlib, python3.14, evidence dir, checks list.
- `~/code/skillex/all-skills/artifact-service/SKILL.md` L64 -- story-row table; add a 2.4 row.

## Tasks & Acceptance

**Execution:**
- `~/code/skillex/all-skills/artifacts/scripts/bus.py` -- `pending_commands` rows add `spooled_at` (from the entry) and `age_seconds` (int, ≥0, null when `spooled_at` is missing); update the `--pending` help/docstring line.
- `~/code/skillex/all-skills/artifacts/scripts/receipt_fixture.py` -- new, stdlib. `install(home, state)` / CLI `receipt_fixture.py install HOME --state published|duplicate|pending|rejected|failed` writes `HOME/.agents/skills/artifacts/scripts/publish.py`. That stand-in puts the real scripts dir on `sys.path`, refuses (exit 2) without `ARTIFACTS_VIA_SERVICE=1`, patches `bus.submit_command` to return the service-shaped reply for the terminal states (spooling nothing) or patches `bus.bus_urls` to an unreachable URL for `pending`, then runs `publish.main()`. It also writes a `receipt-state` marker. The reply builder moves here from the test module if needed.
- `~/code/skillex/all-skills/artifacts/scripts/test_receipt_fixture.py` -- each state through the stand-in as a subprocess: exit code, last line URL (none on rejected/failed), receipt `state`/`ok`/`command_id`, no `event` key, the pending spool entry under the scratch HOME, and the refusal without the flag; plus the `--pending` age test (or put that one in `test_bus.py`).
- `~/code/skillex/all-skills/artifacts/SKILL.md` -- "Scripting against publish.py" contract: last stdout line is the URL; `ok` true for published/duplicate/pending; exit 1 only for rejected/failed or a local error; never require `state == "published"`; test a caller with `receipt_fixture.py`.
- `ops/live/artifact-caller-compat.py` -- harness: the ten probes × {published, duplicate, pending, rejected}. Each row reads `ok` when the caller reports the URL and success for the first three and takes its failure path on rejected. The harness writes `ops/live/evidence/artifact-service-2-4/compat.json` + `compat.md` (the proof table) and exits 1 on any non-ok row. `--live` runs `atlas.py hubs --publish`, the factory-forge publish block on a past run's showcase, and `waybill publish` of the last traffic waybill against the live service with the real HOME and `ARTIFACTS_VIA_SERVICE=1`, records each receipt (state, command_id, URL, anonymous GET status) to `live.json`, and finishes with `bus.py --pending`.
- Caller repos -- for any probe that fails, fix the parse in the owning repo (accept `duplicate`/`pending`, read the last-line URL), then commit and push there. If none fails, the table records "no change".
- `~/code/skillex/all-skills/artifact-service/SKILL.md` -- 2.4 row. Commit skillex `all-skills`, push, bump the gitlink in `~/code/skillex`, push.

**Acceptance Criteria:**
- Given `ARTIFACTS_VIA_SERVICE=1` and the stand-in, when `ops/live/artifact-caller-compat.py` runs, then every caller row (atlas.py, atlas-drift.sh, factory-forge.sh, waybill, asks.py, holocene reviews.ts, tolt build.mjs, GIB match_live/match_two_device, GIB android_novice, starship install.sh) is `ok` for published, duplicate, pending and rejected, the harness exits 0, and `compat.md` holds the per-caller proof table (copied into this spec).
- Given the live service, when the harness runs with `--live`, then atlas hubs, factory-forge and waybill each print an https URL and exit 0 with receipt `state` `published` or `duplicate`, and an anonymous GET of each URL returns 200.
- Given the pending probe, then `bus.py --pending` (scratch HOME) lists the command with its URL and `age_seconds`.
- Given every repo this story touched, when `git unpushed` runs, then none of this story's paths shows as uncommitted, and none of those repos is ahead of its upstream. Other agents' pre-existing dirty files in shared repos are out of scope and stay untouched.

## Spec Change Log

## Review Triage Log

### 2026-12-04 — Review pass
- verdicts: 45 findings — high 0, medium 3, low 24, false 18, maybe-false 0
- findings:
  - `[low]` `[patch]` (blind) compat.md "change" column was the hardcoded literal `no change` — column dropped from the generated table; the outcome lives in this spec.
  - `[medium]` `[patch]` (blind) No negative control: nothing shows the verdict logic can go red — grouped with the verification-gap row below; `test_artifact_caller_compat.py` now pins `verdict()` over every state x {got_url, failed} and drives `matrix()` with stub probes (succeeds-on-failure-state FAIL, empty pending spool FAIL, stray spool FAIL, Ctx error cell); deleting `if spool != want` fails 2 tests, an always-pass failure branch fails 7.
  - `[low]` `[patch]` (blind) The matrix omitted `failed` and `superseded`, both in the scripting contract — `STATES` now has all six (failed is a failure state like rejected, superseded a success state; both expect 0 spool entries); 10 x 6 all ok.
  - `[false]` `[reject]` (blind) A pending URL is accepted as success (asks.py stores it in the ledger) — that is the specified contract: epic AC4 and matrix row "Pending" require every caller to get the URL and exit 0; the URL resolves once the spooled command is answered.
  - `[low]` `[reject]` (blind) The sweep's completeness is unguarded and the caller list can rot — a caller-discovery guard is new surface; the sweep (rg of `~/code`, `~/.config`, `~/.local/bin`, `~/.agents`, `~/docker` for `artifacts/scripts/publish.py`) found the nine plus starship and is recorded in the Auto Run Result.
  - `[low]` `[patch]` (blind) `--live` recorded a synthesized factory-forge exit code (`0 if url else 1`) — now records `proc.returncode` and still requires the URL.
  - `[false]` `[reject]` (blind) `--live` takes waybill's first stdout line, and `entry_url` defaults vacuously — `waybill publish` (cli.py `cmd_publish`) prints `json_url` first, then `factory_url`, so the first line is its URL; an empty spy receipt has no `state`, so the `state in (published, duplicate)` term fails before the default could pass.
  - `[false]` `[reject]` (blind) `--live` publishes real data publicly without consent — `waybill publish` applies the public profile (scrub/aliasing) as on every normal run, the atlas and showcase pages are their normal public content, and the live run is the story's Definition of Done.
  - `[low]` `[patch]` (blind) The real-spool guard snapshots all of `~/.local/state/artifacts`, so another agent's legacy event spool write could false-fail it — now snapshots only `command-spool`, where a stand-in leak would land.
  - `[low]` `[reject]` (blind) Hardcoded paths and two possibly divergent publish.py copies — absolute machine paths are the ops/live convention (same rejection in 2.3); `~/.agents/skills/artifacts` is a symlink to the same skillex checkout, so matrix and `--live` run one client.
  - `[low]` `[reject]` (blind) Substring anchors could match the wrong line — today every anchor hits the intended line; making them regex/line-anchored adds machinery for an edit that has not happened, and a shortened block would still fail its rows unless it kept the same publish/parse lines.
  - `[false]` `[reject]` (blind) The fixture's `submit` stub mirrors `bus.submit_command`'s signature and can drift — a new required argument raises TypeError, which the harness turns into an error cell (loud failure); the staging-pending `staged` key is an extra key that callers ignore, as the extra `state`/`command_id` keys already proved.
  - `[low]` `[reject]` (blind) Evidence is noisy (scratch paths, timings), `pending-ages.txt` is a capture, no mise task, the test was untracked — evidence files are rewritten on every proof run by design, as in 2.1-2.3; the capture is backed by `test_receipt_fixture.py` assertions; the test file is committed with this result; the mise wiring is deferred (see frontmatter).
  - `[low]` `[patch]` (edge) `--only` naming no caller (or an empty item) gave zero rows and exit 0 — empty items dropped, no match exits 1 with a message.
  - `[low]` `[patch]` (edge) A partial `--only` run overwrote the committed full evidence — `--only` now prints the summary and writes no evidence; tested.
  - `[low]` `[patch]` (edge) `Ctx(...)` sat outside the try, so an install error aborted the run — built inside the try; an error cell, tested.
  - `[false]` `[reject]` (edge) A rejected cell passes vacuously when a probe crashes for an unrelated reason — a row is ok only when all states are ok, and the same probe code runs for every state, so an environmental crash fails the success cells and the row.
  - `[false]` `[reject]` (edge) A caller that bypasses HOME/its override would run the real client and still read ok — its pending cell would find 0 commands in the scratch spool (wanted 1) and its rejected/failed cells would succeed, so the row fails.
  - `[false]` `[reject]` (edge) A set `ARTIFACTS_PUBLIC_BASE` breaks every row — that failure is loud (URL prefix checks fail), not a false pass, and nothing on this host sets it.
  - `[low]` `[patch]` (edge) Concurrent real publishes false-fail the real-spool comparison — same root cause and fix as the blind real-spool row.
  - `[low]` `[reject]` (edge) `--live` does not fail on leftover pending/rejected entries in `bus.py --pending` — the spec asks to record it (recorded: 0/0); gating would false-fail on another producer's spooled command.
  - `[low]` `[reject]` (edge) A live step exception leaves no live.json — a one-off operator proof that fails loudly with a traceback; per-step try/except adds branches for a rare case.
  - `[false]` `[reject]` (edge) A single anonymous GET can race the publish — the service replies `published` only after its own anonymous https verify (pipeline order), so the object is already served.
  - `[false]` `[reject]` (edge) Waybill live URL read from the first line — same refutation as the blind waybill row: the waybill CLI prints `json_url` first.
  - `[low]` `[reject]` (edge) Starship extraction could break if the anchors share a line or the interpreter token changes — either change raises AnchorError or still runs the stand-in through HOME; loud, not a false pass.
  - `[false]` `[reject]` (edge) The starship row never checks a URL — install.sh reads no URL from publish.py (it prints its own `publish_url`); its parse path is the exit code under `set -e`, which the row checks.
  - `[low]` `[patch]` (edge) Unquoted interpolated paths in the bash blocks — `shlex.quote` on `PY`, `FORGE`, `RUN`, `ID`, `PUBLISH`, `d`, `OUT`, `SHARE_TOKEN`, `PUBLISH_NAME`.
  - `[low]` `[reject]` (edge) compat.json churns on every run — same as the blind evidence row.
  - `[low]` `[reject]` (edge) "Never publishes to real storage" is detection, not prevention, for whole-entry callers — prevention needs network isolation of the probe; a bypass is caught by the pending/rejected cells, and every current caller's pending cell proves it honored the scratch HOME.
  - `[low]` `[patch]` (edge) `--only` claim, exit 0 on no match — same root cause and fix as the edge `--only` row.
  - `[low]` `[reject]` (edge) The "0 pending after live" claim is not enforced — same as the edge `bus.py --pending` gate row.
  - `[low]` `[reject]` (edge) `pending-ages.txt` is a capture the harness does not regenerate — the age fields are asserted by `test_receipt_fixture.py` (ran green); the file is evidence of one run.
  - `[low]` `[patch]` (edge) SKILL.md says the last stdout line is the URL, but `--dry-run` prints only the plan JSON — the exception is now stated (skillex `973560a`, gitlink `ebb4289`).
  - `[medium]` `[patch]` (verification-gap) `verdict()` and the spool check were untested; only the AnchorError path ran — same entry as the blind negative-control row; fixed there.
  - `[medium]` `[defer]` (verification-gap) The compat unit test runs in no mise task or CI step — an ops/live-wide convention gap (the parity and bb41 tests are equally unwired); deferred in frontmatter.
  - `[low]` `[patch]` (verification-gap) `write_table` overwrites the full evidence on `--only` — same as the edge partial-run row.
  - `[low]` `[patch]` (verification-gap) `--only` with no match exits 0 — same as the edge `--only` row.
  - `[false]` `[reject]` (verification-gap) The starship row checks no URL — same refutation as the edge starship-URL row.
  - `[false]` `[reject]` (intent) Matrix receipts are synthesized, not real service replies — epic AC1 accepts "a dry or real run"; the stand-in runs the real publish.py and the reply builder the client suite has used since 1.6; the DoD live leg (atlas, factory) ran against the real service.
  - `[false]` `[reject]` (intent) Shell callers run extracted blocks, not whole scripts — the blocks are the callers' current code, read at run time (a dry run of their parse path, as AC1 allows); whole runs would ticket in Plane, push commits or run an agent.
  - `[false]` `[reject]` (intent) AC names match_live.py but the probe targets match_two_device — match_live.py only defines `PUBLISH`/`PUBLISH_URL`; the parse that uses them is `match_two_device.default_publish`.
  - `[false]` `[reject]` (intent) `rejected` is outside the epic ACs — extra coverage of the failure path; it removes nothing the ACs ask for.
  - `[false]` `[reject]` (intent) Mac parsing is not exercised — the Macs' skillex copy and publish are story 2.5 AC3.
  - `[false]` `[reject]` (intent) Landing state: files uncommitted, gitlink bump outside the diff — this finalize commits the bloodbank files; skillex `dd5dd95`/`973560a` and gitlinks `75358ea`/`ebb4289` are pushed (`main...origin/main` in both).
  - `[false]` `[reject]` (intent) Removal of the loop-clone drop-in is not shown — verified: `~/.config/systemd/user/bloodbank-artifact-service.service.d` does not exist.

## Design Notes

The stand-in runs real `publish.py` and fakes only the bus round trip, so the receipt shape can never drift from what callers will really get. A hand-typed receipt would drift. `pending` goes further and is real end to end: real spool, real unreachable connect. The callers run their own code and not a copy of it. Where the parse is a few shell lines inside a long pipeline (atlas-drift, factory-forge, install.sh), the harness extracts the block between anchors from the current file, so an edit to a caller re-tests the edited lines. A removed anchor fails, never passes.

## Verification

**Commands:**
- `cd ~/code/skillex/all-skills/artifacts/scripts && python3 -m pytest -q -p no:cacheprovider .` -- expected: all pass
- `~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-caller-compat.py` -- expected: every row ok, exit 0
- `~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-caller-compat.py --live` -- expected: three live publishes ok, exit 0
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass (unchanged service)
- `~/.local/share/mise/installs/python/3.14.4/bin/python3.14 -m unittest discover -s ops/live -p 'test_artifact_caller_compat.py'` -- expected: all pass (the harness's own judgement)
- `git unpushed` -- expected: none of the touched repos listed

## Implementation Record

Evidence: `ops/live/evidence/artifact-service-2-4/` (`compat.json`, `compat.md`, `live.json`, `pending-ages.txt`).
Client work (skillex `all-skills` dd5dd95, gitlink 75358ea): `artifacts/scripts/receipt_fixture.py` (the stand-in; `make_reply`
moved there from `test_publish_service.py`), `test_receipt_fixture.py`, `bus.py --pending` `spooled_at`/`age_seconds`,
"Scripting against publish.py" in the artifacts `SKILL.md`, 2.4 row in the `artifact-service` skill. No caller needed a change (the table's old `change` column was dropped: the harness never computed it).

### Per-caller proof table (`ops/live/artifact-caller-compat.py`, exit 0; six states)
Each caller runs its real parse path (whole entry point, or the block extracted from the current file) with HOME=<scratch> and the `receipt_fixture.py` stand-in. `ok` = URL reported and success for published/duplicate/superseded/pending; failure path taken, no URL accepted, for failed/rejected. Every row also holds the scratch spool at 1 command for pending and 0 for the rest.

| caller | file | parse path | published | duplicate | superseded | pending | failed | rejected |
|---|---|---|---|---|---|---|---|---|
| atlas.py | `33god-platform/scripts/atlas.py cmd_hubs` | last stdout line startswith https:// + exit code | ok | ok | ok | ok | ok | ok |
| atlas-drift.sh | `33god-platform/scripts/atlas-drift.sh` | tail -1 + case https://* | ok | ok | ok | ok | ok | ok |
| factory-forge.sh | `33god-platform/scripts/factory-forge.sh` | tail -1 + case https://* | ok | ok | ok | ok | ok | ok |
| waybill | `33god-platform/waybill/waybill/publish.py publish()` | JSON receipt ok is True + entry_url | ok | ok | ok | ok | ok | ok |
| asks.py | `skillex/all-skills/asks-ledger/scripts/asks.py cmd_publish` | exit code + last stdout line | ok | ok | ok | ok | ok | ok |
| holocene reviews.ts | `holocene/apps/api/src/reviews.ts defaultPublisher` | JSON.parse(lines before last), ok, entry_url === last line | ok | ok | ok | ok | ok | ok |
| tolt build.mjs | `tolt/tools/owner-desk/build.mjs` | execFileSync exit code only | ok | ok | ok | ok | ok | ok |
| GIB match_two_device | `green-in-between/native/tools/qa/match_two_device.py default_publish` | last line startswith PUBLISH_URL + exit code | ok | ok | ok | ok | ok | ok |
| GIB android_novice | `green-in-between/native/tools/qa/android_novice.py real_publish` | last line startswith URL + exit code | ok | ok | ok | ok | ok | ok |
| starship install.sh | `~/.config/zshyzsh/starship/install.sh --publish` | set -e exit code only (share) | ok | ok | ok | ok | ok | ok |

Result: all rows ok

### Live (`--live`, loop-clone drop-in, removed afterwards)

| caller | state | command_id | anonymous GET |
|---|---|---|---|
| atlas hubs (`https://s3.delo.sh/projects/33god/2026-12-04/atlas-hubs/index.html`) | published | 93eaab16-ee8c-4e08-b30b-1d53739c85bf | 200 |
| factory-forge (`https://s3.delo.sh/projects/33god/2026-12-04/factory-forge-inbox-watcher/index.html`) | published | 935252b5-e92b-4fe2-87c4-5af77d51d6fe | 200 |
| waybill publish (`https://s3.delo.sh/projects/33god/2026-12-04/waybill-wb-01m8fkx0j0n9qh5rmenjk0fh76/wb_01M8FKX0J0N9QH5RMENJK0FH76.waybill.json.gz`) | published | c4e6963a-6580-4451-b73c-e8ad47f236c9 | 200 |

`bus.py --pending` after the live run: 0 pending, 0 rejected.

## Auto Run Result

- status: done
- summary: Every `publish.py` caller now has a recorded verdict for each via-service receipt state. The sweep covered `~/code`, `~/.config`, `~/.local/bin`, `~/.agents` and `~/docker`, and found the nine callers named in the epic plus `starship/install.sh --publish`. `ops/live/artifact-caller-compat.py` runs each caller's current parse path against the real `publish.py`, with only the bus round trip faked, using skillex `receipt_fixture.py`. It covers six states (published, duplicate, superseded, pending, failed, rejected), and the result is 10 callers x 6 states, all ok. No caller needed a change. Live leg: atlas hubs, factory-forge and waybill publish were each published through the real service and returned an anonymous GET 200. `bus.py --pending` reported 0 pending and 0 rejected afterwards.
- operator_actions: none (no acceptance criterion needs a human)
- files changed:
  - bloodbank-loop: `ops/live/artifact-caller-compat.py`, `ops/live/test_artifact_caller_compat.py` (new), `ops/live/evidence/artifact-service-2-4/{compat.json,compat.md,live.json,pending-ages.txt}`, this spec.
  - skillex all-skills (pushed `dd5dd95` and `973560a`; gitlinks `75358ea` and `ebb4289` pushed):
    - `artifacts/scripts/receipt_fixture.py` (new) and `test_receipt_fixture.py` (new).
    - `bus.py`: `pending_commands` now returns `spooled_at` and `age_seconds`.
    - `test_publish_service.py` now imports `make_reply` from the fixture.
    - `artifacts/SKILL.md`: new "Scripting against publish.py" section, including the `--dry-run` exception.
    - `artifact-service/SKILL.md`: new 2.4 row.
- review: one pass with 45 findings (high 0, medium 3, low 24, false 18).
  - 16 patched: negative-control and verdict tests, all six states, real factory-forge rc, a spool snapshot limited to `command-spool`, `--only` no-match exits 1, no evidence written on partial runs, Ctx errors become cells, shell quoting, the `change` column dropped, the SKILL.md `--dry-run` note.
  - 1 deferred: ops/live tests are not wired into mise or CI.
  - The rest rejected with reasons in the triage log.
- followup_review_recommended: false. The only medium code findings were patched and pinned by tests, there were no high findings, and the deferral is a pre-existing convention gap across the whole directory.
- verification:
  - `python3 ops/live/artifact-caller-compat.py`: 10 callers x 6 states all ok, exit 0.
  - `test_artifact_caller_compat.py`: 10 OK.
  - skillex artifacts pytest: 137 passed, 1 skipped. The skip is the bloodbank validator test, skipped while the shared checkout's `validate.py` was mid-edit.
  - `services/artifact-service` pytest: 363 passed.
- residual risks:
  - `--live` was not re-run after the review patches. Its only change was recording the real factory-forge exit code.
  - `bloodbank-artifact-service` was down for about 12 minutes. Removing the drop-in restarted it while another agent's uncommitted `validate.py` in `~/code/33GOD/bloodbank` failed to parse. It was restarted once that file parsed again, and is active.
  - Mac clients and turning `ARTIFACTS_VIA_SERVICE` on by default belong to story 2.5.

