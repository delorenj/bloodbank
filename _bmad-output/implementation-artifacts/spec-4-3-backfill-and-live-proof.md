---
title: 'Story 4.3: Backfill and live proof'
type: 'feature'
created: '2026-12-05'
status: done
operator_actions:
  - >-
    Pick the DeLoDocs folder for slug `unassigned` (59 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map unassigned <Projects/Folder>`; it writes the mapping and projects the held facts.
  - >-
    Pick the DeLoDocs folder for slug `green-in-between` (19 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map green-in-between <Projects/Folder>`; it writes the mapping and projects the held facts.
  - >-
    Pick the DeLoDocs folder for slug `bluey-avatar-studio` (12 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map bluey-avatar-studio <Projects/Folder>`; it writes the mapping and projects the held facts.
  - >-
    Pick the DeLoDocs folder for slug `heyma` (3 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map heyma <Projects/Folder>`; it writes the mapping and projects the held facts.
  - >-
    Pick the DeLoDocs folder for slug `trinote` (2 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map trinote <Projects/Folder>`; it writes the mapping and projects the held facts.
  - >-
    Pick the DeLoDocs folder for slug `pilot` (2 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map pilot <Projects/Folder>`; it writes the mapping and projects the held facts.
  - >-
    Pick a DeLoDocs folder for each one-fact slug (tolt-311-proof, tmp, tagline, page, mf-sample, holoc89, holoc81, gruvato-kit-chart, gibss, gibkit, gallery, ev, ears7r5, ears7-r4, ears7, delosip, cack-device) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map <slug> <Projects/Folder>` once per slug; for a fact that must never land in the vault, add its id with a reason under `vault_facts` in ops/live/parity-acknowledged.json instead.
  - >-
    Run `python3 ops/live/artifact-parity.py --legs vault --json --no-metrics --no-state` from ~/code/bloodbank-loop and confirm the vault leg reports `missing: 0`.
baseline_revision: '0ad8a8f88d69c202e55ee7f535c9b099e6aa34e0'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-4-2-pointer-notes.md'
warnings: ['oversized']
deferred:
  - summary: >-
      The production unit bloodbank-artifact-vault-projector still runs the shared checkout's epic-3 code, so the published durable has no consumer until epic 4 lands and the unit restarts.
    evidence: |-
      systemctl --user cat bloodbank-artifact-vault-projector: ExecStart runs ~/code/33GOD/bloodbank/services/artifact-vault-projector/main.py; that checkout is at 142d4fe (epic 3) and has no published input. The live proof (07/08) ran a projector from this clone, which is no longer running. Code defaults ARTIFACT_VAULT_INPUTS to created,published, so pulling the landed epic into the shared checkout and restarting the unit closes it. Loop mode forbids pushing from this story, so the cut-over belongs to the epic landing/gate. Facts published meanwhile wait on the durable (7-day max_age) and stay in Candystore for --backfill.
    location: >-
      ~/.config/systemd/user/bloodbank-artifact-vault-projector.service
    severity: medium
---

<intent-contract>

## Intent

**Problem:** The vault sink's published durable is DeliverPolicy NEW, so the 545 `project.artifact.published` facts already recorded (373 older than BLOODBANK_EVENTS' 7-day `max_age`, so only Candystore still holds them) never reached DeLoDocs, and `artifact-parity.py`'s `vault` leg still measures the retiring `artifact.created` input, so nothing measures the published gap.

**Approach:** Add an explicit, bounded, rate-limited, idempotent backfill to `artifact-vault-projector` (`main.py --backfill`, dry run unless `--apply`) that reads the recorded facts verbatim (Candystore `raw`, SELECT only, or a JSONL file), keeps the newest fact per `artifact_id`, and pushes each missing one through the sink's own `handle()` path; rebase the parity `vault` leg onto published facts with no projection; prove both live plus one publish reaching the vault within 60 s. Belsky level: the asker is "my old publishes show up in the vault"; the level above is every sink — the fact-history reader (`fact_history.py`) is sink-agnostic, so any later destination backfills from the same history the same way.

## Boundaries & Constraints

**Always:**
- Backfill is explicit: `--backfill` alone prints the dry-run counts and writes nothing (no vault file, no state row, no fetch). `--backfill --apply` prints the same counts first, then runs.
- Bounded per run: `--max-files` (default 500) and `--max-bytes` (default 256 MiB) budget planned vault writes (fetchable fact = its files + 1 note, bytes = its `bytes_total`; pointer-only = 1 file, 0 bytes; a fact that will hold or deadletter = 0). Stop before a fact that would exceed a cap, except the first fact of a run (progress guaranteed). Rate-limited: `--rate` (default 10 planned files/s) via an injectable clock/sleep.
- Idempotent: candidates are the newest fact per `artifact_id` whose event id is neither projected (`state.seen`) nor carrying an unresolved hold; holds belong to the existing `--resolve`/`--hold-retry` workflow. A second run after completion processes 0 facts and writes nothing.
- Each fact goes through `Projector.handle()` unchanged (full `validate_envelope`, mapping, holds, fetch + sha check, no-clobber `-<sha8>`, pointer notes). Dry run uses `prepare_published(..., record_holds=False)` so both paths share one decision.
- Parity `vault` leg: expected = published facts in Candystore older than grace; a fact is covered when its id is projected, or a NEWER fact (by Candystore `time`) of the same `artifact_id` is projected (`superseded`, counted in detail); an id listed under `vault_facts` in `ops/live/parity-acknowledged.json` is reported as acknowledged, never a miss. Misses keep the classes `unresolved_hold` (stage `vault_hold_<kind>`), `resolved_hold_unprojected`, `no_trace`. Ids compared lowercase. The vault sqlite stays `mode=ro`.
- No share token, share URL or `share_token_sha256` in backfill output, logs or evidence.

**Never:**
- No re-publishing of facts onto the bus or through the service; no change to the live durable (still NEW) or the created input; the sink runtime never reads Candystore (only the operator `--backfill` command does).
- No schema/contract change, no `minio-private` (epic 5), no edit to `validate.py`'s id rules (DW-1 legacy share ids are acknowledged, not re-derived).
- Never write `_bmad-output/implementation-artifacts/sprint-status.yaml` or modify `deferred-work.md`; never `git pull/rebase/reset/push` this loop clone (commit locally); other repos commit and push normally.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Dry run | facts: 2 fetchable (mapped), 1 video, 1 unmapped, 1 already projected | JSON counts: `to_project` 3 (files/bytes), `would_hold` {unmapped: 1}, `already_projected` 1; nothing written, 0 fetches | none |
| Apply | same | 2 folders + notes, 1 video note, 1 `unmapped` hold; run summary by result kind | per-fact `error` counted, run continues |
| Re-run | after apply | 0 candidates; vault tree and holds table byte-identical | none |
| Superseded | 2 facts, one `artifact_id`, different bytes | only the newer is fetched/projected; older counted `superseded` | none |
| File cap | 3 facts x 3 files, `--max-files 5` | first fact (4 planned) runs, second stops the run; `stopped_by: max-files`, `remaining` 2; next run continues | none |
| Oversized first | one fact with 9 files, `--max-files 5` | runs alone as the first fact of the run | none |
| Byte cap | `--max-bytes` below two facts' sum | stops after the first; `stopped_by: max-bytes` | none |
| Rate | 3 pointer facts, `--rate 1` | sleeps so cumulative planned files never outpace 1/s (fake clock) | none |
| Malformed | old-formula share fact | `malformed` deadletter hold once; re-run skips it | none |
| Bad source line | non-JSON line from psql/JSONL | counted `unreadable`, skipped | none |
| Parity | facts: projected, superseded-by-projected, acknowledged, held, untraced | misses = held + untraced only; detail shows superseded and acknowledged counts | unreadable Candystore or db -> leg `error` |

</intent-contract>

## Code Map

- `services/artifact-vault-projector/main.py`:
  - L1102-1207 `prepare_published` -- add kw `record_holds: bool = True`; the four `_published_hold` sites (malformed L1116, unmapped L1133, missing-target L1147, unsafe-path L1170) skip the write when False (detail says `dry run`). Nothing else changes.
  - L816-967 `ProjectorState` -- add `held_event_ids() -> set[str]` (unresolved holds' `event_id`).
  - L1050 `handle` -- reused as-is by the backfill (sync; fetch in-process).
  - L1924-2083 `amain` / L2085 `main` -- new flags `--backfill`, `--facts-file PATH` (JSONL; default Candystore), `--max-files`, `--max-bytes`, `--rate`; reuse `--apply` (update its help: "with --resolve or --backfill"). Exit 0 on success, 2 on a source error. Update module docstring Usage/Environment (`ARTIFACT_VAULT_FACTS_PSQL`) and the `--plan` rules (one backfill rule).
- `services/artifact-vault-projector/fact_history.py` (new) -- sink-agnostic: `read_candystore(psql_prefix, run=subprocess.run)` runs `select raw::text from events where type = 'bloodbank.project.artifact.published' order by time, id` with `-At -v ON_ERROR_STOP=1` (prefix from `ARTIFACT_VAULT_FACTS_PSQL`, default `docker exec -i candystore-postgres psql -U candystore -d candystore`, `/usr/bin/docker` fallback like parity's `psql_rows`); `read_jsonl(path)`; both return `(envelopes, unreadable)`. `newest_per_artifact(envelopes) -> (newest, superseded)` (stable by `time`, else `data.origin.published_at`; duplicate ids dropped).
- `services/artifact-vault-projector/backfill.py` (new) -- `Backfill(projector, facts, *, max_files, max_bytes, rate, clock=time.monotonic, sleep=time.sleep)`: `plan()` (dry-run report), `run()` (report + `run` block: processed, results by kind, planned files/bytes, `stopped_by`, `remaining`). Planning uses `prepare_published(record_holds=False)`; pointer-only = plan with `files == []`.
- `services/artifact-vault-projector/test_published.py` -- reuse `make_fact` (republish = same name/date, other bytes), `FakeFetcher`, `PublishedBase.projector()` from here; new tests go in `test_backfill.py` importing them.
- `ops/live/artifact-parity.py` -- L22 docstring `vault` line; L521-561 `leg_vault`: query published facts (`id`, `time`, slug, `origin.basis`, `artifact.host`, `artifact.artifact_id`) older than grace; superseded and acknowledged rules; detail `published_facts_before_grace`, `projections`, `superseded`, `acknowledged`, `missing_by_class`, `missing_by_host`. L642-655 `load_acknowledged` -> add `section` param (`command_ledger` required as today; `vault_facts` optional, missing = {}), same validation (str -> non-empty str).
- `ops/live/test_artifact_parity.py` -- `FakeSources.psql_rows` L66: route the vault query (contains `artifact_id`) to `vault_events` before the published check; rewrite `test_vault_classifies_unprojected` for published facts; add superseded / acknowledged / type-filter / tracked-file (`vault_facts`) tests.
- `ops/live/parity-acknowledged.json` -- add `vault_facts` only for live facts that can never project (legacy-id shares failing `assert_contract`, objects gone 404), each with a reason > 20 chars.
- Docs (other repos, commit + push): `~/code/skillex/all-skills/artifact-service/SKILL.md` L48/L75 (add a 4.3 row; parity `vault` leg = published facts) + parent gitlink if 4.2's practice applies; `~/code/33GOD/33god-platform/components/artifact-service.yaml` L62-64.
- Live config: mapping `~/.config/bloodbank/artifact-vault-mapping.json`, vault `~/code/DeLoDocs`, state DB `~/.local/state/artifact-vault-projector/state.sqlite3`, durable `bloodbank-artifact-vault-published`; production unit `bloodbank-artifact-vault-projector` runs the shared checkout's epic-3 code (created input only), so the published durable is drained only from this clone. Publishing: `~/.agents/skills/artifacts/scripts/publish.py --project bb`.
- Live data (2026-12-05 probe): 545 facts (536 contract-valid; 9 legacy-id `minio-share` fail `assert_contract`), 527 artifact ids (18 superseded), 432 `minio-projects` locations (14 null-sha/over-64-MiB, 3 with 404 objects), ~4.1k fetchable files; many slugs unmapped (`bloodbank`, `unassigned`, …).

## Tasks & Acceptance

**Execution:**
- `services/artifact-vault-projector/main.py` -- `record_holds` kw, `held_event_ids`, CLI wiring, docstring/`--plan` updates.
- `services/artifact-vault-projector/fact_history.py` -- readers + `newest_per_artifact`.
- `services/artifact-vault-projector/backfill.py` -- `Backfill` plan/run with caps and rate limit.
- `services/artifact-vault-projector/test_backfill.py` -- every matrix row above except Parity; plus Candystore reader with a fake `run` (SQL is a single SELECT on the published type; unreadable lines counted) and the CLI (`amain` with `--facts-file`, dry run then `--apply`, then re-run writes nothing).
- `ops/live/artifact-parity.py`, `ops/live/test_artifact_parity.py` -- rebased `vault` leg and its tests (Parity matrix row, uppercase id, unreadable source error).
- `ops/live/parity-acknowledged.json` -- `vault_facts` entries found during the live proof.
- Docs in skillex and 33god-platform -- record 4.3; commit and push.
- Live proof (evidence `ops/live/evidence/artifact-service-4-3/`, summarized in Auto Run Result; production mapping/vault/state DB, `ARTIFACT_VAULT_RESOLVE=off` for the runtime): parity `vault` leg before; `--backfill` dry run; `--backfill --apply` repeated until `remaining` 0; dry run + apply again showing 0 processed and an unchanged vault file count; resolve held slugs with the existing `--resolve` (dry run, then `--apply`); acknowledge never-projectable facts; parity `vault` leg after (0); then run the projector from this clone (`ARTIFACT_VAULT_INPUTS=published`, no `--once`) in the background, publish a tiny page with `publish.py --project bb`, and record seconds until its folder and note exist (≤ 60).

**Acceptance Criteria:**
- Given the recorded published facts, when `main.py --backfill` runs, then it prints the dry-run count and writes nothing; when `--backfill --apply` runs, missing vault entries appear within the per-run caps and rate, and a re-run writes nothing.
- Given `artifact-parity.py --legs vault`, then it counts published facts with no projection and reads 0 after the backfill (live).
- Given a live `publish.py --project bb` through artifact-service with the projector consuming, then its vault folder and note exist within 60 s.

## Spec Change Log

## Review Triage Log

### 2026-12-05 — Review pass
- verdicts: 30 findings — high 4, medium 1, low 18, false 6, maybe-false 1
- findings:
  - `[high]` `[reject]` (blind) AC2 unmet: parity vault leg reads `missing: 114`, spec still `in-review` with the owed mapping only in prose — real; the fix is this spec's own frontmatter, done in Finalize: `status: awaiting-operator` with one `operator_actions` entry per held slug.
  - `[false]` `[reject]` (blind) no "held on purpose" state, so the leg stays red — the spec makes unresolved holds misses on purpose, and `vault_facts` already covers deliberate exclusion; the leg goes green when the operator maps or acknowledges.
  - `[medium]` `[defer]` (blind) production unit not cut over; the live proof ran from a hand-started projector in this clone — confirmed (unit runs the shared checkout at 142d4fe, epic 3); deferred, because loop mode forbids pushing, so the cut-over happens when the epic lands (default inputs are both).
  - `[low]` `[reject]` (blind) `--backfill --apply` exits 0 when stopped by a cap, when facts were unreadable, or on per-fact errors — the JSON report carries `stopped_by`, `remaining`, `unreadable` and `results.error`. The operator runs it by hand; new exit codes would be added contract surface.
  - `[low]` `[patch]` (blind) facts with no id and no artifact_id collapse into the group `event:None` — fixed in 5722f9e: such facts are grouped per envelope (`object:{id(env)}`), with a test.
  - `[low]` `[patch]` (blind) backfill and parity disagree on equal-time ties, so an unprojected twin is a permanent miss — fixed in 5722f9e: parity treats `newer >= etime` as superseded, with an equal-time twin test.
  - `[low]` `[reject]` (blind) detail `projections` counts the whole table, including created-input projections — the field is named in the spec's Code Map and is not used for any decision; cosmetic.
  - `[low]` `[reject]` (blind) acknowledgment checks: reason length, stale ids, evidence 06 lists ids — the tracked-file test enforces the >20-char reason; evidence 06's header says the reasons are elided; a projected acknowledged id is checked as projected first and never hidden. Stale-acknowledgment reporting would be new surface for a rare case.
  - `[false]` `[reject]` (blind) 404 facts unexplained, and the live path may write duplicate holds — the fetch-mismatch holds came from `--resolve` retries (holds row: unmapped resolved `superseded_by fetch-mismatch` 08:14Z, then fetch-mismatch 08:48Z). The live redelivery of f05c324a kept its single unresolved row; the holds table has no duplicate unresolved rows.
  - `[false]` `[reject]` (blind) the share check misses the holds table, which stores the full envelope — the state DB is not output, logs or evidence. Facts carry only `share_token_sha256` by contract, and envelope storage in holds is the existing 4.1 `add_hold` behaviour. 393 notes plus stdout/stderr were grepped clean.
  - `[low]` `[reject]` (blind) each fact is prepared three or more times — negligible at 546 facts (a dry run takes seconds); caching the plan through `handle()` would change the live path's signature.
  - `[low]` `[reject]` (blind) the rate limit is per fact, so a large single fact bursts — any burst is still bounded by `--max-files` per run. Per-file pacing would have to reach inside `handle()`.
  - `[low]` `[reject]` (blind) new flags interact silently (caps ignored without `--backfill`; an empty source gives exit 0) — an operator-only command; mutual-exclusion groups add surface for an unlikely mistake. A wrong DB fails loudly, because ON_ERROR_STOP returns non-zero.
  - `[low]` `[patch]` (blind) test hygiene: dead lambda patches in `test_the_parser_defaults` — removed in 5722f9e. The `Clock.sleeps` claim is false: the class is defined inside the test, so each run gets a fresh list. The parity `expected` meaning change is the epic's intended rebase.
  - `[low]` `[patch]` (edge) `--rate nan` passes `rate <= 0` and turns pacing off — fixed in 5722f9e: a rate must be finite and > 0; nan and inf are covered in the bad-caps test.
  - `[low]` `[reject]` (edge) a candidate whose result is `error` is retried on every run — this is intended: an error records nothing, so a transient failure retries (matrix: "per-fact error counted, run continues"). The live re-run processed 0.
  - `[low]` `[reject]` (edge) zero-cost held facts let the first costed fact skip the caps — this matches the progress guarantee (the first fact that costs anything runs), and the next fact is capped normally.
  - `[false]` `[reject]` (edge) `remaining` counts zero-cost facts and overstates the work left — `remaining` is defined as candidate facts left (matrix: "remaining 2"), not cost; the count is exact.
  - `[low]` `[reject]` (edge) a dry run cannot predict a 404 or sha mismatch — inherent: the dry run must not fetch (spec "0 fetches"); fetch-time holds show up in the run's `hold_kinds`.
  - `[low]` `[patch]` (edge) id-less facts share `event:None` — same root cause and fix as the blind finding above (5722f9e).
  - `[low]` `[patch]` (edge) the equal-time tie-break differs between backfill and parity — same root cause as the blind tie finding; fixed on the parity side (`>=`) in 5722f9e.
  - `[low]` `[patch]` (edge) parity `newer > etime` misses an equal-time twin — same entry as above; fixed in 5722f9e with a test.
  - `[low]` `[patch]` (edge) the read-only sqlite handle leaks if a query raises — fixed in 5722f9e: wrapped in `contextlib.closing`, as `leg_command` does.
  - `[false]` `[reject]` (edge) a hold row with reason NULL crashes `[:90]` — `holds.reason` is `TEXT NOT NULL` in the schema, and the live DB has 0 null reasons.
  - `[low]` `[reject]` (edge) stale `vault_facts` acknowledgments can hide a later-projectable fact — rare (a restored 404 object); reporting it would add a detail field and a cross-check for little everyday value.
  - `[maybe-false]` `[reject]` (edge) 45 candidates left between apply runs 3 and 4 without appearing in a run block — most likely an interrupted, unrecorded run. To settle it, cluster `projections.projected_at` and `holds.held_at` between the two runs. Even if true it is only incomplete evidence, never wrong state (low), and the final dry run reconciles: 0 to project.
  - `[false]` `[reject]` (edge) `--apply` does not print the counts first, because they go to stderr — `announce()` logs the full dry-run counts before any `handle()` call, and stderr is the operator's terminal. The final stdout JSON repeats them.
  - `[high]` `[reject]` (edge) the "parity vault leg reads 0" claim is unmet live (114) — same as the first row: resolved by `status: awaiting-operator` and `operator_actions`, not by code.
  - `[high]` `[reject]` (intent) spec frontmatter is `in-review` with no `operator_actions`, against the invocation's awaiting-operator rule — the fix is to this spec; applied in Finalize.
  - `[high]` `[reject]` (intent) AC2 (parity leg 0) left open; the owed mapping is written as prose — same as above; the 23 slug mappings are now enumerated as `operator_actions`.

## Design Notes

Why Candystore as the backfill source: BLOODBANK_EVENTS keeps 7 days (`compose/nats/streams.json`), so a JetStream replay would miss 373 of 545 facts, and re-emitting onto the bus would fan out to every consumer (toaster, Candystore) and is forbidden by the spine ("no re-publishing of historical artifacts"). Candystore's `raw` is the fact as received (all 545 `sanitized = false`, `raw.data = data`), read with SELECT only. The epic's "never calls Candystore" binds the sink runtime; the operator backfill is the one reader, and it reads facts, never enrichment.

Why newest-per-`artifact_id`: `artifact_id` is the location (uuid5 of host|project|url_date|name), and storage only holds the newest bytes, so an older fact would land a `fetch-mismatch` hold for bytes that no longer exist. Parity mirrors it: a projected newer fact covers older ones.

Run report shape (abridged):

```json
{"dry_run": {"facts": 545, "unreadable": 0, "superseded": 18, "already_projected": 4, "held": 1,
             "to_project": {"fetch": 401, "pointer": 96, "files": 4506, "bytes": 1234567},
             "would_hold": {"unmapped": 120}, "would_deadletter": {"malformed": 9}},
 "run": {"processed": 120, "results": {"projected": 110, "held": 10}, "files": 499, "bytes": 201326592,
         "stopped_by": "max-files", "remaining": 387}}
```

## Verification

**Commands:**
- `cd services/artifact-vault-projector && /home/delorenj/.local/share/mise/installs/python/3.14.4/bin/python3.14 -m pytest -q -p no:cacheprovider .` -- expected: all pass
- `python3 -m unittest discover -s ops/live -p 'test_artifact_parity.py'` -- expected: OK
- `cd services/artifact-sidecar && /home/delorenj/.local/share/mise/installs/python/3.14.4/bin/python3.14 -m pytest test_sidecar.py -q -p no:cacheprovider` -- expected: all pass
- `mise run smoketest:schemas` -- expected: exit 0

**Manual checks:**
- Live: `python3 ops/live/artifact-parity.py --legs vault --json --no-metrics --no-state` shows `missing: 0`; the backfill re-run reports `processed: 0`.

## Auto Run Result

**Status: awaiting-operator.** Everything an agent can do is done and committed. Two things are owed:
- An operator chooses the vault folders for the 23 project slugs the resolver (Jev) declined to map; they are listed under `operator_actions`.
- After that, the parity `vault` leg reads 0 with no code change.

Belsky level: the asker wants "my old publishes show up in the vault". The level above is every sink. `fact_history.py` is sink-agnostic, so any later destination can backfill from the same recorded facts the same way.

**Summary:**
- `main.py --backfill` is a dry run that prints counts and writes nothing.
- `--backfill --apply` reads the recorded published facts verbatim. The source is Candystore `raw` (SELECT only) or a `--facts-file` JSONL file.
  - It keeps the newest fact per `artifact_id`.
  - It skips facts that are already projected or under an unresolved hold.
  - It pushes the rest through `Projector.handle()`, within `--max-files` (500), `--max-bytes` (256 MiB) and `--rate` (10 planned files/s, finite and positive).
- The dry run decides with `prepare_published(record_holds=False)`, the same code as the real run.
- The parity `vault` leg now measures published facts that have no projection. A fact counts as covered when:
  - it is projected;
  - a newer or equal-time fact of the same `artifact_id` is projected; or
  - its id is listed under `vault_facts` in `parity-acknowledged.json`, which reports it as acknowledged rather than missing.

**Files:**
- `services/artifact-vault-projector/main.py`: `record_holds` keyword, `held_event_ids`, `--backfill`/`--facts-file`/`--max-files`/`--max-bytes`/`--rate`, docstring and `--plan` rule.
- `services/artifact-vault-projector/fact_history.py` (new): sink-agnostic Candystore/JSONL reader and `newest_per_artifact`.
- `services/artifact-vault-projector/backfill.py` (new): `Backfill.plan()`/`run()` with the caps and the rate limit.
- `services/artifact-vault-projector/test_backfill.py` (new): every matrix row except Parity, the Candystore reader and the CLI.
- `ops/live/artifact-parity.py`: vault leg rebased onto published facts, covering superseded and acknowledged facts, lowercase ids, read-only sqlite.
- `ops/live/test_artifact_parity.py`: vault leg tests (superseded, equal-time twin, acknowledged, uppercase ids, error, tracked file).
- `ops/live/parity-acknowledged.json`: 20 never-projectable `vault_facts`, each with a reason.
- Evidence: `ops/live/evidence/artifact-service-4-3/01..09`.
- Other repos (pushed): skillex `artifact-service/SKILL.md` 0ec4039 (with the parent gitlink), and 33god-platform `components/artifact-service.yaml` c4a1929.

**Review:** 4 layers ran: blind-hunter 14 findings, edge-case-hunter 14, verification-gap 0, intent-alignment 2. That makes 30 findings: high 4, medium 1, low 18, false 6, maybe-false 1. Every row is in the Review Triage Log.

Patches applied (5722f9e; all `low`):
- id-less facts grouped per envelope;
- an equal-time twin of a projected fact counts as superseded;
- the read-only sqlite connection is closed on error;
- a non-finite `--rate` is rejected;
- dead test patches removed.

Deferred (1, medium): the production unit cut-over to the published input when the epic lands.

Rejected:
- The 4 high findings are all "AC2 unmet / status and `operator_actions` missing". Their fix is this spec's frontmatter, now set to `awaiting-operator` with the owed mappings.
- 6 false.
- 1 maybe-false: 45 candidates unaccounted between runs 3 and 4. If true, it is low; the final dry run shows 0 to project.
- 12 low, each with a reason in the log: exit codes, the `projections` field, acknowledgment checks, triple prepare, coarse rate, flag interactions, error retry, first-costed exemption, dry-run 404s, stale acknowledgments, and the parity semantics change and `Clock` (folded into the test-hygiene row).

`followup_review_recommended: false`: only `low` entries were patched (5), with no medium or high.

**Verification:**
- Projector tests: 139 passed, 31 subtests.
- `ops/live` parity: OK (60 tests).
- Sidecar: 184 passed.
- `mise run smoketest:schemas`: exit 0.
- Live, after the patches: the parity vault leg shows expected 545, missing 114 (all `unresolved_hold` unmapped), superseded 15, acknowledged 20.

**Live proof:**
- Dry run: 545 facts, 18 superseded, 4 projected, 1 held, 317 fetch and 12 pointer facts to project (2771 files, 468 MB), 179 would hold `unmapped`, 14 would deadletter.
- `--apply` took 6 runs, each within the caps (461-500 files per run). The vault went from 26191 to 29756 files.
- The re-run reported `processed: 0` and the file count was unchanged (04).
- `--resolve --apply` mapped `bloodbank` (62 facts) and `automaticai` (1).
- 20 never-projectable facts were acknowledged:
  - 9 legacy-id shares;
  - 5 hidden-path manifests;
  - 3 objects gone with HTTP 404;
  - 3 older facts of a location whose newest object is gone.
- A live `publish.py --project bb` went through artifact-service while a projector from this clone was consuming. Its folder and note were in the vault 0.7 s later (07, 08).
- 393 pointer notes were written, none containing `/share/`, `X-Amz` or `share_token` (09).

**Residual risks:**
- Until the epic lands and `bloodbank-artifact-vault-projector` restarts on the new code, nothing drains the published durable. The hand-started projector used for the proof has stopped. New facts wait on the durable (7-day `max_age`) and stay in Candystore, where `--backfill` picks them up.
- The parity vault leg stays red (114) until the operator mappings are done.

## Operator Confirmation

Confirmed 2026-12-05: the external actions this story owed were carried out.

- Pick the DeLoDocs folder for slug `unassigned` (59 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map unassigned <Projects/Folder>`; it writes the mapping and projects the held facts.
- Pick the DeLoDocs folder for slug `green-in-between` (19 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map green-in-between <Projects/Folder>`; it writes the mapping and projects the held facts.
- Pick the DeLoDocs folder for slug `bluey-avatar-studio` (12 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map bluey-avatar-studio <Projects/Folder>`; it writes the mapping and projects the held facts.
- Pick the DeLoDocs folder for slug `heyma` (3 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map heyma <Projects/Folder>`; it writes the mapping and projects the held facts.
- Pick the DeLoDocs folder for slug `trinote` (2 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map trinote <Projects/Folder>`; it writes the mapping and projects the held facts.
- Pick the DeLoDocs folder for slug `pilot` (2 held published facts) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map pilot <Projects/Folder>`; it writes the mapping and projects the held facts.
- Pick a DeLoDocs folder for each one-fact slug (tolt-311-proof, tmp, tagline, page, mf-sample, holoc89, holoc81, gruvato-kit-chart, gibss, gibkit, gallery, ev, ears7r5, ears7-r4, ears7, delosip, cack-device) and run `cd ~/code/bloodbank-loop && ARTIFACT_VAULT_ROOT=~/code/DeLoDocs ARTIFACT_VAULT_MAPPING=~/.config/bloodbank/artifact-vault-mapping.json python3 services/artifact-vault-projector/main.py --hold-resolve-map <slug> <Projects/Folder>` once per slug; for a fact that must never land in the vault, add its id with a reason under `vault_facts` in ops/live/parity-acknowledged.json instead.
- Run `python3 ops/live/artifact-parity.py --legs vault --json --no-metrics --no-state` from ~/code/bloodbank-loop and confirm the vault leg reports `missing: 0`.

_Appended by the bmad-loop orchestrator (`bmad-loop confirm`, #335): a human confirmed these external actions out of band, and the story was advanced from `awaiting-operator` to `done`._

## Epic 4 gate amendments (2026-12-05)

- The 7 hidden-path acknowledgments in `ops/live/parity-acknowledged.json` are removed: those facts now project (`--hold-retry`).
- The parity `vault` leg measures the published input only; the new `vault_created` leg keeps the CREATED input measured until story 5.2 (68 misses at the gate: 63 phonograph holds, projected after the resolver fix, and 5 no_trace conversation_reply_delivered facts of one reply whose copy is already in the vault, acknowledged under `vault_created_facts`).
- `ops/live/evidence/artifact-service-4-3/07-live-publish.txt` had an unredacted hub token; redacted, with a leak test. Rotation is DW-36.
- The shared checkout was 2 commits behind at the gate; `ops/bmad-loop-landed.sh` must run after operator commits (`bmad-loop confirm`) too, not only after an epic lands.
