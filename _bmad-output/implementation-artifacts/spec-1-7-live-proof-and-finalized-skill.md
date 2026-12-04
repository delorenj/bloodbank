---
title: 'Story 1.7: Live proof and finalized skill'
type: 'feature'
created: '2026-12-04'
baseline_revision: '39c9a4f38c0a0b74f9894ea15c6c20fe45b8ff22'
status: 'done'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-1-context.md'
  - '{project-root}/_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md'
warnings: ['oversized']
deferred:
  - summary: >-
      The installed unit's canonical WorkingDirectory/ExecStart (shared checkout) has never run; the live proof ran through the temporary loop-clone drop-in.
    evidence: |-
      Unverified. The canonical unit differs from the proved one only in the two paths the drop-in overrode, and today it is a clean ConditionPathExists skip because epic 1 is not yet in ~/code/33GOD/bloodbank. Settle it after the orchestrator lands epic 1: pull the shared checkout, run `systemctl --user start bloodbank-artifact-service`, confirm `is-active`, and rerun `ops/live/artifact-service-e2e-proof.py` (that start also begins the owner's 1.7 soak gate).
    location: >-
      ops/systemd/artifact-service/bloodbank-artifact-service.service
    severity: medium (unverified)
  - summary: >-
      The artifact-service skill says "Candybar runs it hourly" for artifact-parity.py, but the Candybar manifest is `enabled = false` and runs the 33GOD bloodbank submodule, whose ALL_LEGS has no `command` leg yet.
    evidence: |-
      `~/code/33GOD/.candybars/artifact-parity.candybar.toml:24` reads `enabled = false`. The sentence was already in SKILL.md before story 1.7 (the 1.7 diff only appended the command-leg sentence after it), so the stale claim is pre-existing. Settle it when the parity Candybar is enabled after epic 1 lands in the shared checkout, or reword the sentence to "runs hourly once its Candybar is enabled".
    location: >-
      ~/code/skillex/all-skills/artifact-service/SKILL.md:129
    severity: low
---

<intent-contract>

## Intent

**Problem:** Stories 1.1-1.6 each proved one slice by hand with a runtime started in a shell. Nobody has run the whole chain as a systemd unit, proved crash/restart with the client spool, or made the command path visible to the hourly parity reconciler; the skill and the Atlas record still describe a service that "does not run yet".

**Approach:** Add a `command` leg to `ops/live/artifact-parity.py` (ledger rows terminal, published rows' facts in Candystore, outbox drained, client `.rejected/` and stale pending spool entries counted), add a repeatable end-to-end proof script that drives `publish.py`, `bus.py --replay` and `systemctl --user stop/start` and observes replies and facts on the bus, run it against the installed unit, then update the `artifact-service` skill, README, unit header and the Atlas record (`partial`) to what was built. One level up (`belsky-doctrine`): the leg reconciles every producer's commands (not just publish.py's), and the proof script is the reusable live gate for every later I-16 story (2.5 default-on, 3.x video) that changes the command path.

## Boundaries & Constraints

**Always:**
- Command leg is READ-ONLY like the other legs: service sqlite opened `mode=ro` (`--service-db`, default `~/.local/state/artifact-service/state.sqlite3`), Candystore SELECT only, client spool read only (`--command-spool`, default `${ARTIFACTS_COMMAND_SPOOL:-${XDG_STATE_HOME:-~/.local/state}/artifacts/command-spool}`). Every read goes through `Sources` so tests swap it.
- Misses (older than `--grace-minutes`, else `pending_in_grace`): `command-ledger:<command_id>` for a row with `final = 0` (a `failed` row; detail counts dead letters); `command-fact:<command_id>` for a `published` row (updated within `--window-days`) whose fact id (its outbox `event_id`, else its `idempotency_key`, since the outbox is `INSERT OR IGNORE` on the fact id) is not a `bloodbank.project.artifact.published` event in Candystore; `command-outbox:<event_id>` for an outbox row with `published_at` null; `command-rejected:<command_id>` per `.rejected/*.json` record (age from `rejected_at`); `command-pending:<command_id>` per spool `*.json` entry (age from `spooled_at`). Corrupt spool files are counted in `detail.unreadable_spool_files`, never a crash.
- Ids passed into SQL are checked against a uuid regex first; misses carry ids, states, ages and error codes only (no entry URL bodies, no share token, no inline bytes).
- `command` joins `ALL_LEGS` (the Candybar default run includes it); a missing service db or unreadable Candystore makes the leg `error` (exit 2) like every other leg; metrics need no new code (`artifact_parity_*{leg="command"}`).
- Proof script `ops/live/artifact-service-e2e-proof.py` prints ids, states, sha256 digests and counts only; hub-token index URLs are masked `index-<hub-token>.html`. It subscribes (core NATS) to `bloodbank.rpy.project.artifact.create` and `bloodbank.evt.project.artifact.published` before each step and counts messages whose `causationid` equals the step's command_id.
- Live runs use the unit `bloodbank-artifact-service` installed from `ops/systemd/artifact-service/` into `~/.config/systemd/user/`; while epic 1 is only in the loop clone, a drop-in `loop-clone.conf` points `WorkingDirectory`/`ExecStart` at `~/code/bloodbank-loop` and is removed after the proof. The unit gets `ConditionPathExists=` on the shared checkout's `services/artifact-service/artifact_service/__main__.py` so an enabled unit is a clean skip (not a restart loop) until epic 1 lands there.
- Flag stays opt-in: no change to `publish.py`/`bus.py` behavior, `ARTIFACTS_VIA_SERVICE` default unchanged.
- Commit bloodbank locally (the orchestrator lands main at epic end); commit and push skillex (`all-skills` then the `skillex` gitlink) and 33GOD (only this story's files).

**Never:**
- Write `sprint-status.yaml`, call `/usr/bin/op`, print or commit a secret, or commit runtime logs.
- Change service code, schemas, `core/validate.py`, or client code (a defect found live is fixed in the owning module with a test, recorded in the Spec Change Log).
- Raise `BLOODBANK_COMMANDS.max_age`, touch other durables, or delete MinIO objects outside the proof's own names.
- Leave the loop-clone drop-in installed after the proof.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Clean | final rows only, every published fact in Candystore, outbox drained, empty spool | `missing 0`, `expected` = ledger rows in scope, exit 0 | none |
| Failed row | `failed`, final 0, 20 min old | miss `command-ledger:<id>`, detail `non_final: 1` | none |
| Young failed | same, 5 min old | `pending_in_grace 1`, no miss | none |
| Fact missing | published row, no Candystore event for its fact id | miss `command-fact:<id>` | none |
| Fact via key | published row with no outbox row (OR IGNORE), event id = idempotency_key | no miss | none |
| Outbox stuck | outbox `published_at` null, 30 min | miss `command-outbox:<event_id>` | none |
| Rejected record | `.rejected/<id>.json` | miss `command-rejected:<id>` with error code | none |
| Stale pending | spool entry `spooled_at` 1 h ago | miss `command-pending:<id>` with `sends` | none |
| Corrupt spool file | `x.json` not JSON | `detail.unreadable_spool_files: 1`, no crash | none |
| No service db | path missing | leg `status: error`, exit 2 | leg error, other legs still run |

</intent-contract>

## Code Map

- `ops/live/artifact-parity.py` -- `Sources` (132: `sqlite_ro` 195, `psql_rows` 174; add `command_spool(path)` returning `{"pending": [...], "rejected": [...], "unreadable": n}`), `new_leg`/`finish_leg`/`errored` (205-225), `sql_str` (228), leg pattern `leg_sidecar` (382-439), `LEG_FUNCS` (520), `ALL_LEGS` (74), `parse_args` (690: add `--service-db`, `--command-spool`), docstring legs list (9-26). Grace/age helpers `parse_ts`, `age_s`.
- `ops/live/test_artifact_parity.py` -- `FakeSources` (29: `psql_rows` routes by SQL text; add a branch for the fact-id query), `args()` (63). Run: `python3 -m unittest discover -s ops/live -p 'test_artifact_parity.py'`.
- `services/artifact-service/artifact_service/ledger.py:18-52` -- tables: `ledger(command_id, idempotency_key, artifact_id, state, final, reply_json, updated_at 'YYYY-MM-DDTHH:MM:SSZ')`, `outbox(event_id, command_id, envelope_json, created_at, published_at)`, `dead_letter`; `INSERT OR IGNORE INTO outbox` (273). Final = published|duplicate|superseded|rejected; `failed` is final 0 (183).
- `~/code/skillex/all-skills/artifacts/scripts/bus.py` -- spool layout: `command_spool_dir` (752), entry `{version, command{id,...}, entry_url, spooled_at, sends, last_sent_at, last_state, last_error}` (894-960), `.rejected/` slim record `{command_id, idempotency_key, entry_url, state, rejected_at, error{code,message,retryable}}` (978), `--pending`/`--replay` CLI.
- `ops/live/artifact-service-store-proof.py` -- reuse patterns: `anonymous_get` (132), `candystore_row` (142, docker exec psql), nats-py subscribe; `ops/live/artifact-service-policy-hubs-proof.py` header for the run/print conventions.
- `ops/systemd/artifact-service/bloodbank-artifact-service.service` -- template (header says never installed/enabled; WorkingDirectory/ExecStart on `%h/code/33GOD/bloodbank`); `artifact-service.env.op` (op:// refs). Shared checkout `~/code/33GOD/bloodbank` has no `services/artifact-service` yet (epic 1 lives only in this clone until the orchestrator lands it).
- `services/artifact-service/README.md` -- Status/Run/unit paragraphs to update.
- `~/code/skillex/all-skills/artifact-service/SKILL.md` -- status table rows 1.1-1.6, "Which path", "Verify parity"; `references/contract.md` holds failure modes in depth (link, don't duplicate).
- `~/code/33GOD/33god-platform/components/artifact-service.yaml` -- `status: planned`, header comment, `runtime`, relations cite initiatives lines; `scripts/atlas.py` (`render`, `check`, `anchor_for` 666; evidence paths resolve from `~/code/33GOD`, the `bloodbank/` prefix is the shared checkout); gates `python3 33god-platform/scripts/atlas.py check` and `python3 -m pytest -q 33god-platform/tests/test_atlas_factory.py tests/test_factory_forge.py tests/test_atlas_audit.py` (79 green at baseline).
- `~/code/33GOD/.candybars/artifact-parity.candybar.toml` -- comment lists the legs (runs default legs with `/usr/bin/python3` 3.13, `enabled = false`).
- Live facts: ledger at baseline has 16 rows (published 8, duplicate 2, rejected 3, superseded 3), outbox 8 published, no dead letters; spool empty; `BLOODBANK_COMMANDS` duplicate window 120 s, max_age 1d; mise python 3.14.4 has nats-py/boto3/jsonschema.

## Tasks & Acceptance

**Execution:**
- `ops/live/artifact-parity.py` -- add the `command` leg per Boundaries (+ `Sources.command_spool`, args, docstring, `ALL_LEGS`) -- the parity signal for the command door.
- `ops/live/test_artifact_parity.py` -- `CommandLeg` tests with a fixture ledger sqlite, a fact-id list and a tmp spool, one per I/O matrix row, plus metrics rendering `leg="command"`.
- `ops/live/artifact-service-e2e-proof.py` -- steps A (page published: 1 reply, 1 fact, Candystore row with producer `artifact-service`/basis `artifact_service`/causationid = command_id, anonymous sha256 equal), F (multi-file folder incl. a binary: same, every file's sha256), D (rerun A and F: `duplicate`, no fact for the new command_ids, Candystore fact count per key still 1), K (`systemctl --user stop` -> publish -> `pending` exit 0 with a spool entry; `start` -> reply + fact for that command_id; wait past the 120 s dedupe window; `bus.py --replay` -> entry resolved, ledger 1 row, 1 fact, sha256 equal), P (parity `--legs command` reads 0). `--unit`, `--tag`, `--skip-crash`; exit 1 on any failed check.
- `ops/systemd/artifact-service/bloodbank-artifact-service.service` -- header: installed + enabled as of 1.7, the `loop-clone.conf` proof drop-in recipe, rollback; add `ConditionPathExists=`.
- `services/artifact-service/README.md` -- status 1.7, unit section, e2e proof + parity leg commands.
- `ops/live/evidence/artifact-service-1-7/` -- `proof-transcript.txt` (unit start, command ids, replies, fact ids, sha256, stop/pending/start/replay sequence, parity output) and `leak-check.txt` (journald + client output greps, counts only).
- `~/code/skillex/all-skills/artifact-service/SKILL.md` -- 1.7 row; an "Operating the service" section: check a command (`bb emit --check`, `python3 -m artifact_service --status/--dead-letters`, `bus.py --pending`, the reply), failure modes table (pending, rejected, failed retryable, dead letter, service down), resend backoff `min(600*2^sends, 86400)` s + `--replay`, rollback (unset flag, `systemctl --user disable --now bloodbank-artifact-service`, `max_age` untouched); parity line names the `command` leg.
- `~/code/33GOD/33god-platform/components/artifact-service.yaml` -- `status: partial`, header/runtime/notes/confidence updated, built relations re-cited to `bloodbank/services/artifact-service/...:<line>` with anchors (R2 relation stays planned); `atlas.py render`; `.candybars/artifact-parity.candybar.toml` comment lists the `command` leg.
- Install the unit (`~/.config/systemd/user/`), `daemon-reload`, `enable`; run the proof with the drop-in; remove the drop-in, `daemon-reload`, stop the loop-clone runtime; record `is-enabled`/`is-active` in the transcript.

**Acceptance Criteria:**
- Given `python3 -m unittest discover -s ops/live -p 'test_artifact_parity.py'`, then all tests pass including the new command-leg tests.
- Given the unit running against real MinIO and NATS, when the proof runs steps A, F, D, then each publish shows exactly one reply and one fact for its command_id, anonymous GET bytes match local sha256 for every file, and each rerun answers `duplicate` with no new fact.
- Given the unit stopped, when `publish.py` runs, then the receipt is `pending` (exit 0) and the spool holds the entry; when the unit starts, then the reply and fact for that command_id appear, and after `bus.py --replay` the spool is empty while the ledger and Candystore still hold one row/fact for it.
- Given `python3 ops/live/artifact-parity.py --legs command --json --no-metrics --no-state` after the proof, then the command leg reports `missing: 0`.
- Given the skill and README, then they describe the built behavior (check a command, failure modes, backoff, rollback) and the 1.7 row; given `atlas.py check` and the three atlas/factory test files, then both pass with `artifact-service` at `partial`.
- Given the proof is finished, then the drop-in is gone, the unit is installed and enabled (condition-guarded), no loop-clone runtime is running, and `git unpushed` shows nothing for skillex/33GOD commits of this story.

## Spec Change Log

## Review Triage Log

### 2026-12-04 — Review pass
- verdicts: 47 findings — high 0, medium 8, low 30, false 8, maybe-false 1
- findings:
  - `[medium]` `[patch]` Blind: final row with unparseable `updated_at` silently drops out of scope — `leg_command` now keeps rows whose `parse_ts` is None in scope; test added.
  - `[low]` `[reject]` Blind: `id::text in (...)` cast may defeat a Postgres index — the existing published/hook legs use the same cast, and the hourly lookup covers a few hundred ids; unlikely to matter and the fix changes SQL shape across legs.
  - `[low]` `[patch]` Blind: `sqlite_ro` connection not closed if an execute raises — reads wrapped in `contextlib.closing`.
  - `[medium]` `[patch]` Blind: untested chunking, type filter, default spool resolution (plus non-dict error, outbox age) — tests added for >1 FACT_CHUNK (450 rows), the type literal in the SQL, and `default_command_spool()` in all three env cases; the non-dict `error` is already handled by the `isinstance` guard, and an unpublished outbox row is a defect at any age by design.
  - `[low]` `[reject]` Blind: `command-rejected`/`command-pending` never clear by themselves — a rejected record needs an operator to read it (documented in the skill's failure-mode table), and a pending entry older than the grace window means no terminal reply ever arrived; adding TTL/dismiss machinery is not worth it.
  - `[low]` `[patch]` Blind: default spool resolved from runner env; proof step P silently reads the proof's own spool — P now passes `--command-spool` explicitly.
  - `[low]` `[reject]` Blind: step P depends on global ledger/spool state — AC3 asks for the whole command leg at 0, so the whole-leg gate is intended; scoping it would weaken the check.
  - `[low]` `[reject]` Blind: the proof leaves its artifacts in `projects/bloodbank` and the hubs — operator-run gate, tag-prefixed unique names; the spec forbids deleting MinIO objects outside the proof's names and a cleanup path adds complexity.
  - `[low]` `[patch]` Blind: hardcoded env, `assert`-based uuid check, KeyError/callback fragility in the proof — `uuid_arg` raises `ValueError`; the rest is accepted for an operator script.
  - `[low]` `[patch]` Blind: sleep-based timing; dedupe wait measured from before the publish — `started_at` is now taken after the stopped-service publish returns.
  - `[low]` `[reject]` Blind: evidence not tied to a commit, leak-check sources uncommitted — the run tree is what 8c074d7 committed; raw journals are runtime logs the spec forbids committing.
  - `[low]` `[reject]` Blind: skill "Which path" reads as contradictory and cites shared-checkout paths that do not exist yet — the sentence is conditional and stays true until the orchestrator marks epic 1 done; the skill already says how to detect a missing service dir.
  - `[false]` `[reject]` Blind: `bb emit --check --kind command` is not a valid flag — `bb emit --help` lists `--kind {event,command,reply}`.
  - `[false]` `[reject]` Blind: the 24h soak has no owner — epic 1 context says soak gates are checked by the owner or Candybar, not by stories; the unit header documents that the first start after landing begins it.
  - `[low]` `[reject]` Blind: a never-started service makes the hourly parity run exit 2 — the Candybar is `enabled = false`, and a missing source as `error` is the spec's uniform leg contract.
  - `[low]` `[reject]` Blind: Atlas line anchors will rot — `atlas.py audit` already reports evidence-gone/moved anchors; re-anchoring is the routine gate.
  - `[low]` `[patch]` Blind: README "Earlier proofs" line dangles — joined into one sentence.
  - `[medium]` `[patch]` Edge: PermissionError on a spool file silently ignored — `load()` returns None only on FileNotFoundError, other OSError counts unreadable; test added.
  - `[medium]` `[patch]` Edge: OSError listing the spool dir escapes and errors the whole leg — listings go through an `iterdir()` helper that counts one unreadable; test added.
  - `[medium]` `[patch]` Edge: unparseable `updated_at` drops a row from scope — same fix as the Blind row.
  - `[false]` `[reject]` Edge: several outbox rows per command_id pick an arbitrary event_id — the pipeline writes one outbox row per command in the final transaction (`ledger.py:273`); `failed` writes none.
  - `[low]` `[reject]` Edge: one stuck fact reports both `command-fact` and `command-outbox` — each miss accurately names its own source; the extra count is harmless.
  - `[low]` `[patch]` Edge: spool-derived `command_id`, `last_state`, `error.code` uncapped — coerced to str and capped (64/60/60); test added.
  - `[false]` `[reject]` Edge: pending entry in resend backoff is a false alert — an entry still pending after the grace window has no terminal reply, which is the stuck condition the leg reports.
  - `[low]` `[patch]` Edge: `anonymous_get` network errors abort the proof — returns `(0, b"")` on URLError/OSError.
  - `[low]` `[patch]` Edge: unguarded `json.loads` of `bus.py --pending` — falls back to `{}`.
  - `[low]` `[reject]` Edge: `systemctl start` rc 0 with an inactive unit passes "unit started" — the next checks (reply and fact after start) fail with a clear message and the proof exits 1.
  - `[low]` `[patch]` Edge: P inherits the isolated spool via env — explicit `--command-spool` (same fix as Blind).
  - `[low]` `[reject]` Edge: a reused `--tag` breaks A and K — the default tag is a per-second timestamp; reuse is an explicit operator choice.
  - `[low]` `[patch]` Edge: dedupe window measured from before the HPUB — same fix as Blind timing row.
  - `[low]` `[patch]` Edge: `assert` stripped under `-O` — `uuid_arg` raises.
  - `[low]` `[reject]` Edge: transient psql error crashes the proof — operator rerun is the recovery; guarding every psql call adds branches for a rare case.
  - `[low]` `[reject]` Edge: duplicate step's no-fact check uses a fixed 5 s sleep — the Candystore per-key count check (still 1) backs the negative independently of timing.
  - `[false]` `[reject]` Edge: Candystore ingest lag yields false `command-fact` misses — misses are only raised past the 15 min grace, far beyond ingest lag.
  - `[low]` `[patch]` Edge (claim): "ids only" not true for spool-derived text — same capping fix.
  - `[medium]` `[patch]` Edge (claim): EACCES not counted as unreadable — same OSError fix.
  - `[medium]` `[patch]` VG: no test past one FACT_CHUNK — 450-row test asserting missing 0 and ≥3 queries of ≤200 ids.
  - `[low]` `[patch]` VG: `type = PUBLISHED_TYPE` filter unobserved — assertion on the recorded SQL added.
  - `[medium]` `[patch]` VG: `default_command_spool()` untested — env/XDG/home cases tested.
  - `[low]` `[reject]` VG other: double report fact+outbox — same as Edge row.
  - `[low]` `[patch]` VG other: P reads the isolated spool — explicit `--command-spool`.
  - `[low]` `[reject]` VG other: transcript not tied to a commit — same as Blind evidence row.
  - `[false]` `[reject]` Intent: an operator residue should make the story awaiting-operator — no AC needs a human outside the repo; the one-day soak is an epic exit gate owned by the owner/Candybar, and landing epic 1 is the orchestrator's.
  - `[maybe-false]` `[defer]` Intent: the installed unit's real ExecStart/WorkingDirectory never ran — settle by starting the unit from the shared checkout after epic 1 lands and rerunning the proof.
  - `[false]` `[reject]` Intent: same-command replay shows stored `published`, not `duplicate` — D proves a content replay answers `duplicate` with no new fact; a same-command_id resend returns the stored reply by AD-11 (step K), still one fact.
  - `[low]` `[reject]` Intent: Candystore fake is a substring match, the proof has no automated test, unconsumed stream commands are not observed — the client spool is the delivery guarantee (epic decision), so pending spool entries cover an unconsumed command; the live run is the proof's test.
  - `[false]` `[reject]` Intent: gates and pushes not visible in the diff — `atlas.py check` OK (102), 79 factory/atlas tests passed, skillex and 33GOD commits pushed; bloodbank is landed by the orchestrator per Boundaries.

### 2026-12-04 — Review pass
- verdicts: 43 findings — high 0, medium 0, low 34, false 9, maybe-false 0
- findings:
  - `[low]` `[reject]` Blind: `id::text in (...)` defeats the Candystore index — carried: same cast as the published/hook legs; a few hundred ids per hourly run.
  - `[low]` `[reject]` Blind: unreadable spool files and dead letters live only in `detail`, never a miss — the intent's I/O matrix pins corrupt spool files to `detail.unreadable_spool_files` with no miss, and a dead letter always comes with a `failed` ledger row (`pipeline.py:628`, `final=False`), which is already a `command-ledger` miss.
  - `[false]` `[reject]` Blind: docs say `failed` rows but code flags every non-final row (in-flight states) — the service writes `final=False` only for `failed` (`pipeline.py:306`, `:628`); no received/processing state is ever persisted, so the two are the same set.
  - `[low]` `[reject]` Blind: ledger and outbox read in full every run — a local sqlite of tens of rows; pushing the window into SQL changes query shape for no everyday effect.
  - `[low]` `[reject]` Blind: missing service db makes the hourly run exit 2 — carried: the Candybar is `enabled = false`; a missing source as `error` is the uniform leg contract.
  - `[false]` `[reject]` Blind: the soak gate never starts and "landed" rests on the drop-in run — carried: the soak is owner/Candybar-gated per epic 1 context; the canonical-unit run is already the open `deferred` item, not deferred again.
  - `[false]` `[reject]` Blind: proof uses `~/code/skillex/all-skills/artifacts/scripts`, not the installed skill — `readlink -f ~/.agents/skills/artifacts` is `/home/delorenj/code/skillex/all-skills/artifacts`; they are the same files.
  - `[low]` `[reject]` Blind: K prints but never asserts the 2 replies after replay — not an AC (AC asks for 1 ledger row/1 fact, both checked); adding an assertion that cannot be run live now (unit condition unmet) would put an unproved check into the gate.
  - `[low]` `[reject]` Blind: P is weak (could pass if the leg scoped rows out) — carried: whole-leg gate is intended; leg scoping is covered by unit tests and A/F/D/K check facts independently.
  - `[low]` `[reject]` Blind: `r["data"]["state"]` and unguarded callback `json.loads` in the proof — carried: accepted for an operator script.
  - `[low]` `[reject]` Blind: evidence hand-written, not tied to a revision — carried: raw journals are runtime logs the spec forbids committing.
  - `[low]` `[patch]` Blind: weak docs/tests (chunk assertion, `expected` meaning, uppercase uuid, per-agent spool) — the uppercase-uuid claim is real (contract `_UUID_RE` accepts A-F, Candystore `id::text` is lowercase): fact ids are now lowercased before lookup, test added. The chunk assertion does fail at 201 ids (false), `expected` = rows in scope is the spec's definition, and the per-agent spool is an explicit `--command-spool`.
  - `[low]` `[reject]` Edge: unreadable/malformed spool records only counted — same as the Blind detail-only row: the intent's matrix specifies it.
  - `[low]` `[patch]` Edge: spool `sends` copied through unchecked — `sends` is now kept only when it is an int (not bool), else None; test added.
  - `[low]` `[patch]` Edge: deeply nested spool JSON raises an uncaught RecursionError — `load()` now catches RecursionError and counts the file unreadable; test added.
  - `[false]` `[reject]` Edge: NULL idempotency_key/event_id crashes `UUID_RE.match` — `ledger.idempotency_key` is `NOT NULL` (`ledger.py:21`) and a NULL `event_id` already falls back through `or` to the key.
  - `[low]` `[patch]` Edge: `$` accepts a trailing newline; uppercase uuid never queried — `UUID_RE.fullmatch` in both places plus the lowercase fix above.
  - `[false]` `[reject]` Edge: several outbox rows per command — carried: one outbox row per command in the final transaction (`ledger.py:273`).
  - `[false]` `[reject]` Edge: late-drained outbox gives false `command-fact` misses / double count — carried: misses only past the 15 min grace, far beyond ingest lag; the double report was rejected as harmless.
  - `[low]` `[reject]` Edge: P fails on unrelated older failures — carried: whole-leg gate is intended.
  - `[low]` `[reject]` Edge: transient psql error aborts the proof — carried: operator rerun is the recovery.
  - `[low]` `[reject]` Edge: temp dirs leak in /tmp on early exit — empty dirs in /tmp on an operator abort; a try/finally restructure of main is not worth it.
  - `[low]` `[reject]` Edge: `systemctl start` rc 0 with inactive unit passes — carried: later checks fail clearly and exit 1.
  - `[low]` `[reject]` Edge: receipt/psql row KeyError/IndexError aborts — carried: accepted for an operator script.
  - `[low]` `[reject]` Edge: reused `--tag` fails A and K — carried: default tag is per-second; reuse is an explicit operator choice.
  - `[false]` `[reject]` Edge (claim): non-final vs `failed` — same refutation as the Blind row (`pipeline.py:306`, `:628`).
  - `[low]` `[patch]` Edge (claim): RecursionError breaks "never a crash" — same fix as the RecursionError row.
  - `[low]` `[patch]` Edge (claim): `sends` breaks "ids, states, ages, codes only" — same fix as the `sends` row.
  - `[low]` `[patch]` VG gap: spool and ledger fixtures are hand-written, never tied to bus.py or the service schema — the fixture db is now built from `artifact_service/ledger.py`'s `_SCHEMA`, and a new test writes a pending and a rejected entry with bus.py's own `command_spool_put`/`_reject_entry` (skipped when the skillex checkout is absent) and reads them back; the unreadable-as-miss half is rejected per the matrix.
  - `[low]` `[reject]` VG other: unit, proof, Candybar and Atlas text have no automated test — live-only by design; `atlas.py check` is their gate.
  - `[low]` `[patch]` VG other: ALL_LEGS test does not parse default args — asserts `"command" in ap.parse_args([]).legs`.
  - `[low]` `[reject]` Intent: nine matrix rows proved only against fixtures — carried: the live run is the proof's test; fixtures are now tied to the real schema and writer (VG patch).
  - `[low]` `[reject]` Intent: stuck-outbox double-miss untested — carried: double report rejected as harmless.
  - `[low]` `[defer]` Intent: skill says "Candybar runs it hourly" while the manifest is `enabled = false` on an older submodule — the sentence predates 1.7 (diff only appended after it); added to `deferred`.
  - `[low]` `[reject]` Intent: Atlas relations are `evidence-gone` today — carried: `atlas.py audit` reports it; resolves when epic 1 lands.
  - `[low]` `[patch]` Intent: "starts once epic 1 lands" is inaccurate for a `ConditionPathExists` unit — Atlas `runtime:` and SKILL.md line 74 now say it skips until epic 1 is there, then starts at next login or `systemctl --user start`; atlas re-rendered (33GOD 5e090ed, skillex all-skills 21d721a, gitlink 0caec94, pushed).
  - `[low]` `[reject]` Intent: skill cites shared-checkout paths that do not exist yet — carried ("Which path" row).
  - `[false]` `[reject]` Intent: K is a clean stop, not a crash — the intent's Approach names `systemctl --user stop/start` as the crash/restart proof, which K runs.
  - `[low]` `[reject]` Intent: P runs at 15 min grace so own commands are in grace — carried: whole-leg gate; own commands are checked by A/F/D/K.
  - `[low]` `[reject]` Intent: proof hard-codes the flag and publish.py, so it is not yet a 2.5/3.x gate — extending it belongs to those stories; the command path it gates is the same.
  - `[low]` `[reject]` Intent: proof prints entry URLs and parity detail — the intent's own masking clause expects URLs; entry URLs are public and carry no token.
  - `[low]` `[reject]` Intent: transcript holds ~17 journald lines — curated, leak-checked excerpts in evidence, not a committed log file; same convention as 1.5/1.6 evidence.
  - `[false]` `[reject]` Intent: uncommitted `sprint-status.yaml` change — orchestrator bookkeeping outside this change; never written or reverted here.

## Design Notes

- **Why the unit is condition-guarded, not running from the loop clone.** The loop clone is rewritten by later stories' dev sessions; a long-lived service with `Restart=on-failure` there would reload half-edited code. The canonical unit runs from the shared checkout; `ConditionPathExists` makes `enable` safe before epic 1 lands there (clean skip at login), and the first `systemctl --user start` after the pull begins the 1.7 soak gate.
- **Fact id fallback.** `INSERT OR IGNORE` on the outbox means a republish of an earlier head (A, B, A) can leave a published row with no outbox row of its own; for page/file/folder the fact id equals `idempotency_key` (AD-5), so the leg checks that id.
- **Stored-reply resend.** In step K the replay resends the same command_id; the service answers from the final ledger row, so the reply subject sees two replies for that id (original + stored) but the ledger, outbox and Candystore each hold one. The transcript states this explicitly.

## Verification

**Commands:**
- `python3 -m unittest discover -s ops/live -p 'test_artifact_parity.py'` -- expected: OK.
- `/usr/bin/python3 -I ops/live/artifact-parity.py --legs command --json --no-metrics --no-state` -- expected: command leg `missing: 0`, exit 0.
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass (unchanged).
- `mise run smoketest:schemas` -- expected: exit 0.
- `cd ~/code/33GOD && python3 33god-platform/scripts/atlas.py check` -- expected: `atlas OK`.
- `cd ~/code/33GOD/33god-platform && python3 -m pytest -q -p no:cacheprovider tests/test_atlas_factory.py tests/test_factory_forge.py tests/test_atlas_audit.py` -- expected: all pass.
- Live: `~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-e2e-proof.py` -- expected: every check ok, exit 0.


## Auto Run Result

Status: done

**Summary.** This was a follow-up review of story 1.7, which had already been implemented and reviewed. Story 1.7 gives the command door a `command` leg in `ops/live/artifact-parity.py`. It also adds a reusable end-to-end proof, `ops/live/artifact-service-e2e-proof.py`, which passed 70/70 against the installed unit. Finally, it installs and enables the unit (guarded by `ConditionPathExists`), and updates the skill, README, Atlas record (`partial`) and Candybar comment. This pass ran the four review layers again over the whole story diff (bloodbank since `39c9a4f`, plus skillex 8941e0e and 33GOD 64b1b73). It hardened the spool and fact-id parsing and tied the test fixtures to the real producers.

**Files changed in this pass**
- `ops/live/artifact-parity.py`:
  - spool `sends` is kept only when it is an int
  - `RecursionError` counts a file as unreadable
  - `UUID_RE.fullmatch`
  - fact ids are lowercased before the Candystore lookup
- `ops/live/test_artifact_parity.py`:
  - the fixture db is built from the service's `ledger._SCHEMA`
  - new test: an uppercase fact id
  - new test: odd `sends` and deep JSON
  - new test: a pending and a rejected entry written by bus.py, read back (skipped when skillex is absent)
  - the default `--legs` assertion
  - 39 tests in total
- skillex `all-skills/artifact-service/SKILL.md` (21d721a, gitlink 0caec94, pushed): how the condition-guarded unit starts.
- 33GOD `33god-platform/components/artifact-service.yaml` plus the atlas renders (5e090ed, pushed): the same correction to the `runtime:` wording.

**Review findings.** 43 findings: 0 high, 0 medium, 34 low, 9 false.
- **Patched.** 6 low entries:
  - `sends` passthrough
  - `RecursionError`
  - uuid case and trailing newline
  - fixtures tied to the real schema and writer
  - the default-legs test
  - the unit-start wording
- **Deferred.** 1 low item: the skill still says "Candybar runs it hourly" while the manifest is disabled. The sentence predates this story.
- **Rejected.** Every rejected finding and its reason is in the Review Triage Log. In short:
  - The detail-only unreadable spool count was rejected because the matrix specifies it. Dead letters already show up as a `failed` ledger miss.
  - Unbounded ledger reads, the unasserted replay reply count, temp-dir leaks, proof reusability for 2.5/3.x, printed entry URLs and journald excerpts in the evidence were rejected as low.
  - These were rejected as false:
    - non-final vs `failed`
    - the soak owner
    - the installed-skill path (a symlink to the same files)
    - NULL ids (`NOT NULL`)
    - multiple outbox rows
    - Candystore lag
    - clean stop vs crash (the Approach names stop/start)
    - the `sprint-status.yaml` change, which is the orchestrator's
  - Carried rows keep their earlier verdicts.

**Follow-up review: not recommended (false).** This was a follow-up pass and patched no high entry. The work has converged. Patched counts by verdict: high 0, medium 0, low 6.

**Verification**
- `python3 -m unittest discover -s ops/live -p 'test_artifact_parity.py'`: OK, 39 tests. The same result under `/usr/bin/python3`.
- `/usr/bin/python3 -I ops/live/artifact-parity.py --legs command --json --no-metrics --no-state`: exit 0, status ok, missing 0, expected 21, `non_uuid_fact_ids` 0.
- artifact-service pytest: 311 passed.
- `mise run smoketest:schemas`: exit 0.
- `atlas.py check`: `atlas OK: 102 components`.
- Atlas/factory tests: 79 passed.
- `py_compile` passes for the parity and proof scripts.
- The unit is `enabled` and `inactive` (condition unmet), and no drop-in directory remains.
- The live e2e proof was not rerun in this pass: the unit cannot start until epic 1 is in the shared checkout.

**Residual risks**
- The canonical unit path has never run (the open medium deferral). The first `systemctl --user start` after epic 1 lands should be followed by a rerun of the e2e proof. That rerun also covers the earlier pass's proof patches, which have only been syntax-checked.
- `atlas.py audit` reports evidence-gone for the three `bloodbank/services/artifact-service/...` relations until epic 1 lands.
- The parity Candybar is disabled, so no hourly run checks the `command` leg yet.
