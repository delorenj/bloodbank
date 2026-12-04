---
title: 'Story 1.3: artifact-service bus runtime and retention'
type: 'feature'
created: '2026-12-04'
status: 'done'
baseline_revision: '35cba25ce75d6968a6944e0dd3d01a3321334b1a'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md'
  - '{project-root}/_bmad-output/implementation-artifacts/epic-1-context.md'
warnings: ['oversized']
deferred:
  - 'Staleness guard (skip envelope time older than 24h) for bloodbank-hermes-gateway, -feedback and -interactive, so BLOODBANK_COMMANDS.max_age can rise to 7d (AD-9). Belongs to the hermes-gateway service.'
  - summary: >-
      BLOODBANK_COMMANDS holds 19 bloodbank.cmd.cron.candybar.invoke messages, the oldest about 18.6 h old, while the candybar-executor-invoke durable exists and its guard has a 2-minute BACKLOG_MAX_AGE.
    evidence: |-
      Seen in ops/live/evidence/artifact-service-1-3/stream-report-after.json (pre-existing, not caused by story 1.3).
      Either the consumer is stuck or its guard does not fire. Settle it by reading the
      candybar-executor-invoke consumer's num_pending, num_ack_pending, num_redelivered and
      last-delivered sequence in /jsz?consumers=1 and checking the candybar executor's logs.
    location: >-
      candybar executor (consumer candybar-executor-invoke on BLOODBANK_COMMANDS)
    severity: medium (unverified)
  - summary: >-
      BLOODBANK_COMMANDS holds 61 bloodbank.cmd.audio.task.start messages (oldest about 23 h) that no durable filters, and the AD-9 audit covers durables only, not orphan subjects.
    evidence: |-
      ops/live/evidence/artifact-service-1-3/stream-report-before.json and stream-report-after.json list the
      subject; none of the ten audited durables filters it (pilot-harvest-worker takes audio.harvest.start and
      audio.harvest.publish). Pre-existing, not caused by story 1.3. Harmless at max_age 1d; any future raise
      toward 7d, or a new durable with deliver_policy all bound to it, would replay a week of stale commands.
      Settle it by finding the producer of audio.task.start and deciding whether it needs a consumer.
    location: >-
      BLOODBANK_COMMANDS subject bloodbank.cmd.audio.task.start (producer unknown)
    severity: low
  - summary: >-
      .github/workflows/ci.yml does not run the services/artifact-service test suite; only the bmad-loop policy verify step does.
    evidence: |-
      Pre-existing CI scope (CI runs the attention tests only). The artifact-service suite is gated by
      .bmad-loop/policy.toml [verify] but a normal push to main never runs it.
    location: >-
      .github/workflows/ci.yml
    severity: low
---

<intent-contract>

## Intent

**Problem:** The 1.2 pipeline is proven only against fakes. Nothing consumes `bloodbank.cmd.project.artifact.create` from the live bus. No unit runs it, and no CLI shows its state. No one has decided whether `BLOODBANK_COMMANDS` can hold commands for 7 days (AD-9).

**Approach:** Wrap the pipeline in a NATS runtime. The runtime binds the durable `bloodbank-artifact-service`, checks for filter overlap against `/jsz` before it creates the durable, and runs fast and heavy lanes. Both lanes send `+WPI` progress acks. The runtime drains the outbox and exports a stream-bytes metric. Storage is an in-memory fake behind an explicit flag; real MinIO is story 1.4. Add a `--status`/`--dead-letters` CLI, a unit template under `op run`, a consumer audit, and stream measurements. One level up: the runtime and lanes serve every artifact kind, so epic 3's heavy lane plugs in unchanged. The overlap preflight protects every consumer on the stream. The command probe and stream report are reusable by the 1.4, 1.6 and 1.7 live proofs and by any `BLOODBANK_COMMANDS` owner.

## Boundaries & Constraints

**Always:**
- nats-py is imported only under `artifact_service/adapters/`. Every other module, and every test, runs with nats-py and boto3 absent.
- Durable config: `bloodbank-artifact-service`, filter `bloodbank.cmd.project.artifact.create` only, pull, explicit ack, `ack_wait` 120 s, `max_deliver` = `pipeline.MAX_DELIVER` (20), deliver policy `all` (a workqueue stream refuses `new`).
- Backoff is the pipeline's `nak(nak_delay(n))`.
- Before creating the durable, refuse to start if another durable on `BLOODBANK_COMMANDS` has a filter that overlaps ours, judged from `/jsz`.
- Lanes: fast (page/file/folder, concurrency 4) and heavy (video/gallery, concurrency 1). A queued delivery and a running delivery both get `+WPI` well within `ack_wait`.
- `drain_outbox()` runs at start and every 5 s.
- The textfile is written every 30 s, atomically, and its labels never carry ids.
- Fake storage needs an explicit flag (`--fake-storage` or `ARTIFACT_SERVICE_FAKE_STORAGE=1`) and defaults to its own sqlite (`fake-storage.sqlite3`), so the real ledger never holds a fake `published` row.
- Save the "before" stream state before any live change.

**Never:**
- Run against real storage (1.4).
- Implement policy, hubs, or the `commands_total`/`command_seconds` metrics (1.5).
- Change `pipeline.py` behaviour, `core/validate.py`, schemas or fixtures.
- Raise `max_age` unless every audited durable is safe or guarded.
- Edit another service to add a staleness guard (out of scope; recorded as deferred).
- Enable the unit (`systemctl enable`), or leave it running after the proof.
- Write `sprint-status.yaml`.
- Log a command body.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Live command | `bb-emit --kind command` artifact.create, unit running with fake storage | `published` reply on `bloodbank.rpy.project.artifact.create` (causationid = command_id); fact in `BLOODBANK_EVENTS` with id = event_ids[0] | none |
| Overlap at start | another durable filters `bloodbank.cmd.>` or `bloodbank.cmd.project.>` | runtime exits non-zero naming that durable; no consumer is created | operator resolves |
| `/jsz` unreachable | monitor URL down | refuse to create a missing durable; bind if the durable already exists | logged |
| Durable exists with drifted config | e.g. `ack_wait` changed by hand | updated to the canonical config, logged | update failure → exit non-zero |
| Fast lane full | 5 page commands, slow store | at most 4 run; the 5th waits and gets `+WPI` until it starts | none |
| Heavy kind | `data.artifact.kind` video/gallery (or unparseable → fast) | heavy lane, concurrency 1, independent of fast | contract rejects until epic 3 |
| No fake flag | `python3 -m artifact_service run` | exit 2 with "real storage arrives in story 1.4" | no NATS connect |
| Status | `--status` / `--dead-letters` [`--fake-storage`] | JSON (counts by state, outbox pending, dead letters, locations / dead-letter rows), db opened read-only | missing db → `exists: false`, exit 0 |

</intent-contract>

## Code Map

- `services/artifact-service/artifact_service/pipeline.py` -- READ-ONLY. `Pipeline.handle(delivery) -> Outcome` (thread-safe, never raises for port errors), `drain_outbox()`, `MAX_DELIVER = 20`, `nak_delay`, port protocols `Delivery(payload, num_delivered, headers, ack, nak(delay), progress)`, `Store`, `Verifier`, `Bus(publish_reply(payload,msg_id), publish_fact(payload,msg_id))`, `Policy`, `Ports`.
- `services/artifact-service/artifact_service/ledger.py` -- `Ledger`, `default_path()`; tables at `_SCHEMA` (17-53). Add read-only snapshot helpers here.
- `services/artifact-service/artifact_service/contract.py:72-75` -- `COMMAND_TYPE`, `FACT_TYPE`; subjects are `bloodbank.cmd|rpy.project.artifact.create` and `bloodbank.evt.project.artifact.published`.
- `services/artifact-service/tests/conftest.py` -- fakes (`FakeDelivery`, `FakeBus`), command builders from the 1.1 fixtures; reuse them.
- `services/artifact-service/tests/test_pipeline.py:568` `test_stdlib_only_sources` -- must now exempt `artifact_service/adapters/` only.
- `services/artifact-sidecar/main.py:156-187,240-330,455-490` -- nats-py precedent: `ConsumerConfig`, `pull_subscribe(durable=, stream=, config=)`, `fetch(batch, timeout)`, `js.publish(..., headers={"Nats-Msg-Id": id})`, reconnect settings, signal handling.
- `ops/live/bb41_consumer_retirement.py:33-60` -- `/jsz?streams=true&consumers=true&config=true` read via urllib (precedent for the overlap preflight and the before-snapshot).
- `ops/systemd/artifact-sidecar/artifact-sidecar.service` and `~/.config/systemd/user/ipm-metrics.service:9` -- unit template precedent and the `%h/.local/bin/op run --env-file=...env.op -- ...` form.
- `compose/nats/streams.json`, `compose/nats/README.md` -- `BLOODBANK_COMMANDS` (workqueue, `bloodbank.cmd.>` + `bloodbank.rpy.>`, `max_age` 1d, dup window 120 s).
- `bin/bb-emit` (`--kind command --type bloodbank.project.artifact.create --data ... --print-ids --strict`) -- derives `idempotency_key` and sets envelope id = command_id (lines ~534-550).
- Live: NATS at `nats://127.0.0.1:4222`, monitor `http://127.0.0.1:8222`; python `~/.local/share/mise/installs/python/3.14.4/bin/python3.14` has nats-py 2.15.0 and jsonschema 4.26.0; textfile dir `~/.local/state/node-exporter-textfile/`.
- Shared checkout for live proof: `~/code/33GOD/bloodbank` (`git pull --rebase --autostash` after push); the unit template paths point there.

## Tasks & Acceptance

**Execution:**
- `services/artifact-service/artifact_service/runtime.py` -- stdlib only:
  - consumer constants and `consumer_config()` (a plain dict in NATS API field names);
  - `subjects_overlap(a, b)` with NATS `*`/`>` semantics;
  - `overlapping_consumers(jsz, stream, durable, filter)`, which reads `filter_subject` and `filter_subjects` and skips our own durable;
  - `fetch_jsz(monitor_url)`;
  - `lane_for(payload)`;
  - `ProgressThrottle` (minimum interval, injected clock);
  - `Lanes` (one bounded thread pool per lane, `free_slots()`, `submit()`, `tick()` sending progress to queued deliveries, `shutdown()`).
- `services/artifact-service/artifact_service/fake_storage.py` -- `MemoryStore` (put/list_keys/delete), `MemoryVerifier` (sha256 of stored bytes), and `AllowAllPolicy` (returns None; policy arrives in 1.5).
- `services/artifact-service/artifact_service/metrics.py` -- `render(snapshot)` and atomic `write_textfile(path, text)` (mode 0644). Gauges, all without labels:
  - `artifact_service_stream_bytes`
  - `artifact_service_stream_messages`
  - `artifact_service_outbox_pending`
  - `artifact_service_dead_letters`
  - `artifact_service_fake_storage`
  - `artifact_service_metrics_timestamp_seconds`

  Default path is `~/.local/state/node-exporter-textfile/artifact-service.prom`, overridable with `ARTIFACT_SERVICE_TEXTFILE`.
- `services/artifact-service/artifact_service/ledger.py` -- add `Ledger.counts()` and read-only module helpers `read_snapshot(path)` / `read_dead_letters(path)` (sqlite `mode=ro` URI; return None when the file is absent), sharing one counting query.
- `services/artifact-service/artifact_service/adapters/__init__.py`, `adapters/nats_bus.py` -- nats-py:
  - `JsDelivery` (bridges ack/nak/in_progress from worker threads to the loop with `run_coroutine_threadsafe(...).result(timeout)`; throttled progress);
  - `JsBus` (`js.publish` of replies to `bloodbank.rpy.project.artifact.create` and facts to `bloodbank.evt.project.artifact.published`, header `Nats-Msg-Id`);
  - `ensure_consumer` (overlap preflight, then create or update or bind);
  - `Runtime.run()`: fetch only up to the free lane slots, tick progress, drain the outbox at start and every 5 s, write metrics at start and every 30 s from `stream_info`, stop cleanly on SIGTERM/SIGINT.
- `services/artifact-service/artifact_service/__main__.py` -- argparse. `run [--fake-storage] [--state PATH]`, plus `--status` and `--dead-letters` (JSON on stdout). `run` without fake storage exits 2 before importing nats. Settings come from env: `ARTIFACT_SERVICE_NATS_URL`, `ARTIFACT_SERVICE_NATS_MONITOR_URL`, `ARTIFACT_SERVICE_STATE`, `ARTIFACT_SERVICE_FAKE_STORAGE`, `ARTIFACT_SERVICE_TEXTFILE`, `ARTIFACT_SERVICE_PUBLIC_BASE`, `LOG_LEVEL`.
- `services/artifact-service/tests/test_runtime.py`, `test_metrics.py`, `test_main.py` -- adapter-free tests: the consumer config, the overlap truth table and a live-shaped `/jsz` fixture, lane classification, lane concurrency (4/1, independent), queued deliveries get progress on `tick`, the throttle, the metrics render and its 0644 atomic write, `--status`/`--dead-letters` on a seeded db and a missing one, `run` without the flag exits 2, and an end-to-end `Lanes` + real `Pipeline` + fake storage + `FakeBus` run reaching `published`. Update `test_stdlib_only_sources` to exempt only `artifact_service/adapters/`.
- `ops/systemd/artifact-service/bloodbank-artifact-service.service` + `artifact-service.env.op` -- the unit is a template (not installed, not enabled): `ExecStart=%h/.local/bin/op run --env-file=<...>/artifact-service.env.op -- <mise python3.14> -m artifact_service run`, with `WorkingDirectory` at the service dir, `Restart=on-failure`, and the fake-storage flag off. The env file holds only settings and `op://` refs, never a plaintext secret.
- `ops/live/artifact-service-command-probe.py` -- sends one artifact.create through `bb-emit`, waits for the reply whose `causationid` equals the command_id, and fetches the fact from `BLOODBANK_EVENTS` by the reply's `event_ids[0]`. It prints ids, states and subjects only and exits non-zero on any unmet check.
- `ops/live/command-stream-report.py` -- read-only report on `BLOODBANK_COMMANDS`: stream config and state, and per kind (`cmd`/`rpy`) and per subject the message count, bytes, and the oldest and newest message age. Messages are read via `$JS.API.STREAM.MSG.GET` by sequence. It never consumes or acks.
- `ops/live/evidence/artifact-service-1-3/` -- the saved `before-jsz.json` (the `BLOODBANK_COMMANDS` stream detail), the before and after stream reports, and the probe transcript.
- `compose/nats/streams.json`, `compose/nats/README.md` -- record the AD-9 audit outcome (`max_age` stays 1d unless the audit passes; reason) and the reply-cost measurement.
- `services/artifact-service/README.md`, `~/code/skillex/all-skills/artifact-service/SKILL.md` (Story status row for 1.3; skillex repo, commit + push there).

**Acceptance Criteria:**
- Given `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` with nats-py absent from the import path of every test, when it runs, then all tests pass, and `grep -rnE "^\s*(import|from) (nats|boto3)" services/artifact-service | grep -v artifact_service/adapters/` finds nothing.
- Given the live stream, when the unit starts with fake storage, then `/jsz` shows the durable `bloodbank-artifact-service` with filter `bloodbank.cmd.project.artifact.create`, explicit ack, `ack_wait` 120 s and `max_deliver` 20, and no other durable's filter overlaps it.
- Given the 10 existing durables, then the spec holds the audit table (stale-safe/guarded per durable with code evidence). `max_age` is 7d in the file and live only if every row is safe or guarded; otherwise it is 1d in both, and the README records why.
- Given `ops/live/command-stream-report.py` before and after the live proof, then `BLOODBANK_COMMANDS` size and count (total and `rpy` share) are recorded in the spec, and the textfile shows `artifact_service_stream_bytes` while the unit runs.
- Given the unit running with fake storage, when the probe sends one command with `bb-emit`, then a `published` reply arrives on `bloodbank.rpy.project.artifact.create` and the outbox fact is in `BLOODBANK_EVENTS`; `--status` and `--dead-letters` print JSON; the unit is then stopped, not enabled, and its fake-storage drop-in removed.

## Spec Change Log

## Review Triage Log

### 2026-12-04 — Review pass
- verdicts: 47 findings — high 0, medium 6, low 34, false 6, maybe-false 1
- findings:
  - `[false]` `[reject]` (intent) No status decision on human-only ACs — no AC needs a human (the unit stays uninstalled by design, the push is withheld by the loop and landed by the orchestrator, the hermes guards are deferred work for another service), so finalization writes `status: done` and the Auto Run Result reports it.
  - `[medium]` `[patch]` (intent) Live ACs rest on pure-logic tests; the nats-py layer is untested — grouped with the adapter-test gap: added `tests/test_nats_adapter.py` (stub `nats` in `sys.modules`).
  - `[low]` `[reject]` (intent) Live proof ran from the loop clone, not the shared checkout — forced by the loop's "do not push"; recorded as a deviation; the template's shared-checkout paths are correct once the orchestrator lands main.
  - `[medium]` `[patch]` (verification gap) `adapters/nats_bus.py` has no automated check — added `tests/test_nats_adapter.py`: ensure_consumer INFO→CREATE with action create (404) / update (drift) / bind (no create); non-404 → RuntimeRefused; JsBus subjects + `Nats-Msg-Id`; `JsDelivery.nak` delay; `_bridge` cancel; fetch give-up; exit codes 1/3; textfile removed on clean stop.
  - `[low]` `[patch]` (verification gap) `ARTIFACT_SERVICE_FAKE_STORAGE` env parsing untested — `from_env` now `.strip().lower() in {1,true,yes,on}`; env-only tests for `TRUE`/`On`/` yes ` → fake mode and `fake-storage.sqlite3`.
  - `[low]` `[reject]` (verification gap, other) Update on immutable-field drift fails — needs a hand-made durable with a different deliver/ack/replay policy (unlikely); the result is a loud RuntimeRefused, and a split mutable/immutable path adds branches.
  - `[medium]` `[patch]` (blind) Restart loop on permanent refusals — overlap now exits 3 (others 1, missing fake flag 2); unit adds `RestartPreventExitStatus=2 3`; codes in the `__main__` docstring and README, tested.
  - `[low]` `[reject]` (blind) Drift "updated" claim wrong for immutable fields — same as the verification-gap other finding: unlikely, loud, fix adds branches.
  - `[medium]` `[patch]` (blind) Whole NATS adapter has no automated tests — grouped with the adapter-test gap; see above.
  - `[low]` `[patch]` (blind) AC2 evidence never saved — captured `after-jsz.json`, `after-status.json`, `after-textfile.txt` and a third probe run into `ops/live/evidence/artifact-service-1-3/`.
  - `[low]` `[patch]` (blind) candybar-steward "guarded" verdict is circular — `streams.json` (`guard_notes`) and README now say its guard is derived from `max_age`: safe at 1d, re-judge before any raise to 7d.
  - `[maybe-false]` `[defer]` (blind) 19 `cmd.cron.candybar.invoke` messages up to 18.6 h old — pre-existing; settled by reading the candybar-executor-invoke consumer's pending/ack-pending/redelivered counts; deferred as medium (unverified).
  - `[low]` `[reject]` (blind) Fake facts reach the production event stream unmarked — AC5 requires the fact in `BLOODBANK_EVENTS`; the three fact ids are recorded for the epic 4 backfill and 1.7 parity; a contract marker is new public surface.
  - `[low]` `[reject]` (blind) Explicit `--state` to the real ledger plus the fake flag writes fake rows — needs a deliberate misconfiguration; `--status` prints the resolved path; a guard adds a branch.
  - `[low]` `[patch]` (blind) Slow outbox drain stalls ticks; `_bridge` does not cancel on timeout — `_bridge` now cancels the future on `TimeoutError` (tested); the stall half is the edge E4 claim, rejected (redelivery is answered from the ledger).
  - `[low]` `[patch]` (blind) Metrics have no alert; stale textfile lingers with `fake_storage 1` — a clean stop now removes the textfile (`metrics.remove_textfile`, tested; proven live); the stale live file is gone. Alerts and per-consumer gauges belong to story 1.5's metrics.
  - `[low]` `[reject]` (blind) `--status` crashes on a corrupt/empty db — a read-only diagnostic failing loudly with a traceback is acceptable; unlikely; a guard adds a branch.
  - `[low]` `[reject]` (blind) Retention audit is not re-runnable — the AC asks for a recorded audit; a re-derivation tool is new scope.
  - `[low]` `[reject]` (blind) Unit template brittle (pinned mise python, shared checkout) — follows the existing units' pinned-interpreter precedent; the shared-checkout path is right after landing; ops scripts state their deps.
  - `[low]` `[reject]` (blind) `free_slots()` totals lanes, so heavy backlog starves fast admission — no heavy kind has a handler until epic 3; recorded as a residual risk.
  - `[low]` `[reject]` (blind) Stream report scans non-atomically — the report records `state.messages` beside the scanned total; aging during a scan is inherent to a live stream.
  - `[low]` `[patch]` (blind) Fake flag parsing is case-sensitive — grouped with the env-parsing gap; fixed and tested.
  - `[low]` `[patch]` (blind) `from_env` ignores the injected env for the textfile default — `default_textfile_path(env)` now takes the mapping; tested with an injected override.
  - `[false]` `[reject]` (blind) Tests and boundary grep not wired into any gate — `.bmad-loop/policy.toml [verify]` runs the artifact-service pytest suite, and `test_stdlib_only_sources` enforces the import boundary inside it.
  - `[false]` `[reject]` (blind) skillex SKILL.md row unverifiable — skillex commit d56bdd7 is on `origin/main`.
  - `[low]` `[reject]` (edge) Heavy deliveries fill total free slots — same as blind `free_slots`; unreachable until epic 3.
  - `[medium]` `[patch]` (edge) Persistent fetch failure loops forever — consecutive failures are counted, reset on success or an empty batch; at 15 the run raises RuntimeRefused (exit 1) so systemd restarts and ensure_consumer recreates the durable; two tests.
  - `[low]` `[reject]` (edge) Queued deliveries get no progress during a SIGTERM wait — bounded by `TimeoutStopSec`; a lapse costs one of 20 deliveries and is answered from the ledger.
  - `[low]` `[reject]` (edge) Drain/metrics block the loop before tick — same rationale; the Lanes docstring now states it.
  - `[low]` `[patch]` (edge) `_bridge` leaves the coroutine running on timeout — `future.cancel()` then re-raise; tested.
  - `[false]` `[reject]` (edge) A mid-batch submit raises — `JsDelivery.__init__` only reads msg attributes, `lane_for` catches every parse error, and `Lanes.submit` handles a shut-down pool.
  - `[low]` `[reject]` (edge) Update rejected on immutable drift — same as the drift findings above.
  - `[low]` `[reject]` (edge) CONSUMER.INFO timeout gives a traceback — exit is non-zero and systemd retries; loud; unlikely with JetStream up.
  - `[low]` `[reject]` (edge) Fake flag plus `--state` at the real ledger — same as the blind finding.
  - `[low]` `[patch]` (edge) Fake flag `True`/`on` ignored — grouped with the env-parsing gap; fixed.
  - `[low]` `[patch]` (edge) Invalid `LOG_LEVEL` crashes start — `_log_level()` falls back to INFO.
  - `[low]` `[reject]` (edge) Corrupt db crashes `--status` — same as the blind finding.
  - `[low]` `[patch]` (edge) `run --status` silently drops `run` — `parser.error` for `run` with `--status`/`--dead-letters`; tested.
  - `[false]` `[reject]` (edge) inf/nan in the textfile — every gauge comes from an int (stream state, sqlite counts) or `time.time()`; nothing produces a non-finite float.
  - `[low]` `[patch]` (edge) Textfile never removed — grouped with the stale-textfile finding; removed on clean stop.
  - `[medium]` `[patch]` (edge) Deterministic refusal restarts every 5 s — grouped with the blind restart-loop finding; exit 3 + `RestartPreventExitStatus=2 3`.
  - `[low]` `[patch]` (edge) `After=nats.service` is a no-op in a user unit — no `nats.service` exists as a user or system unit; dropped from the template (start races are covered by `Restart=on-failure`).
  - `[low]` `[patch]` (edge) Stream report truncates silently on a non-404 MSG.GET error — breaks only on 404, raises SystemExit with the description otherwise.
  - `[false]` `[reject]` (edge) Probe KeyError on a reply without `data.state` — the probe only reads replies whose `causationid` matches its own command, and every service reply carries `data.state` (the reply schema requires it).
  - `[low]` `[patch]` (edge, claim) "A failing ack raises into the pipeline, which naks" — the adapter docstring now says a failing ack escapes `handle()`, is logged, and redelivers after `ack_wait`.
  - `[low]` `[patch]` (edge, claim) Fake restart reasoning in the fake_storage docstring — now states the sqlite survives a restart, so a resend is answered `duplicate` for bytes that are gone (fake-only).
  - `[low]` `[patch]` (edge, claim) "ack_wait never lapses" in the Lanes docstring — now states that a long drain, metrics write or shutdown wait can delay a tick, and the redelivery is answered from the ledger.

### 2026-12-04 — Review pass
- verdicts: 46 findings — high 0, medium 5, low 36, false 3, maybe-false 2
- findings:
  - `[low]` `[defer]` (blind) 61 `bloodbank.cmd.audio.task.start` messages with no durable, absent from the audit — pre-existing stream content, harmless at 1d; deferred (low) with how to settle it.
  - `[maybe-false]` `[reject]` (blind) Row 5 "guarded" contradicts the candybar backlog — `before-jsz.json` shows `num_pending` 0 and `num_ack_pending` 4 against 21 stream messages, so the stuck-or-guard question stays open (the existing deferred item covers it); even if true the AD-9 decision is unchanged (rows 1, 3, 4 already keep `max_age` at 1d), so it would only be low.
  - `[low]` `[reject]` (blind) DW-6 placeholder loses the hermes-gateway deferral text — the fix edits the orchestrator-owned deferred-work ledger or this spec's existing deferred item, both off-limits; the item's full text is in the spec frontmatter.
  - `[low]` `[reject]` (blind) carried — Fake facts on the live bus are unmarked: AC5 requires them; ids recorded below.
  - `[low]` `[reject]` (blind) carried — `free_slots()` shared cap couples the lanes: unreachable until epic 3.
  - `[low]` `[patch]` (blind) Fatal fetch path skips the lane shutdown — the 15-failure branch now awaits `lanes.shutdown()` before raising, so workers finish before the connection and ledger close; `test_fetch_that_keeps_failing_exits_after_15_in_a_row` asserts it.
  - `[low]` `[reject]` (blind) carried — Update ignores immutable-field drift: loud, unlikely.
  - `[low]` `[reject]` (blind) Missing nats-py import exits 1 and restarts — the unit pins an interpreter that has nats-py; unlikely; a permanent exit code adds a branch.
  - `[low]` `[reject]` (blind) carried — Template pins the mise python and wraps `op run` around an env with no refs; `op run` is required by the intent, and the textfile directory already exists, so UMask never creates it.
  - `[low]` `[reject]` (blind) Probe `--expect` offers outcomes a fresh-nonce run cannot produce — `rejected`/`failed` become reachable with 1.4/1.5; a wrong choice fails loudly; adding replay modes is new surface.
  - `[low]` `[reject]` (blind) Probe `find_fact` rescans a 300-message tail and parses replies unguarded — found the fact in all four live runs; forward scanning adds logic; replies come only from the service.
  - `[low]` `[patch]` (blind) Evidence lacks a textfile sample while the service runs — captured `ops/live/evidence/artifact-service-1-3/running-textfile.prom` (stream_bytes 115266, fake_storage 1) and appended probe run 4 with its rc.
  - `[low]` `[reject]` (blind) Audit duplicated in README, `streams.json` and spec — the task list asks for both records; consolidating is a docs restructure.
  - `[low]` `[reject]` (blind) No alert rules on the new gauges — new monitoring-stack surface; the textfile is removed on a clean stop; alerting belongs with the 1.5 metrics.
  - `[medium]` `[patch]` (blind) Adapter coverage gaps (run loop, ack/progress, overlap, metrics glue) — grouped with the run-loop gap; see the verification-gap rows.
  - `[low]` `[patch]` (blind) Timing-based negative lane checks and a wrong test comment — comment corrected to "4 running + 3 queued"; the sleep-based checks stay (they fail on a normal box if the cap breaks; replacing them adds gate counters).
  - `[low]` `[reject]` (blind) `assert` guard vanishes under `-O`; lane sizes not env-configurable — the unit never runs `-O`; 4/1 is the spec's fixed size.
  - `[low]` `[reject]` (edge) carried — `free_slots()` heavy backlog blocks fast fetches.
  - `[low]` `[reject]` (edge) carried — Immutable drift update loops on restart.
  - `[low]` `[patch]` (edge) Fetch-failure exit leaves running lanes — same fix as the blind row above.
  - `[low]` `[reject]` (edge) carried — Fake flag with `--state` at the real ledger.
  - `[low]` `[reject]` (edge) carried — Corrupt db crashes `--status`.
  - `[low]` `[reject]` (edge) Probe 300-message window — same as the blind row.
  - `[low]` `[reject]` (edge) Probe `--expect` non-published choices — same as the blind row.
  - `[low]` `[patch]` (edge) Stream report counts messages published after the snapshot — breaks at `seq > last`; a live run now shows total 85 = `state.messages` 85.
  - `[low]` `[reject]` (edge) carried — Pinned python path.
  - `[low]` `[defer]` (edge) Orphan `audio.task.start` subject — grouped with the blind defer.
  - `[maybe-false]` `[reject]` (edge, claim) candybar-executor-invoke "guarded" — same as the blind maybe-false row.
  - `[low]` `[reject]` (edge, claim) carried — Queued deliveries get no progress during the shutdown wait.
  - `[medium]` `[patch]` (verification gap) Run-loop dispatch, shutdown nak and drain untested — added `test_run_loop_takes_a_fetched_command_to_published_and_writes_metrics` (stub message → real pipeline → ack, reply `published`, fact drained, `Nats-Msg-Id`, clean stop) and `test_stop_naks_a_delivery_that_never_started` (leftover gets `nak(0)`).
  - `[medium]` `[patch]` (verification gap) `JsDelivery.ack` and the progress throttle unverified — added `test_jsdelivery_ack_and_a_throttled_progress` and `test_jsdelivery_swallows_a_failed_progress`.
  - `[medium]` `[patch]` (verification gap) Overlap "creates no consumer" untested at the adapter — added `test_ensure_consumer_refuses_an_overlap_without_creating` (404 and existing durable, only INFO sent) and `test_ensure_consumer_refuses_to_create_when_jsz_is_down`.
  - `[low]` `[patch]` (verification gap) `_write_metrics` glue only checked for file existence — the run-loop test reads the textfile written at start and asserts stream bytes/messages, outbox, dead letters and the fake flag.
  - `[low]` `[defer]` (verification gap, other) `ci.yml` does not run the artifact-service suite — pre-existing CI scope; deferred (low).
  - `[low]` `[defer]` (verification gap, other) Orphan `audio.task.start` messages — grouped with the blind defer.
  - `[false]` `[reject]` (verification gap, other) Whole `adapters/` exempt from the stdlib check lets boto3 in — the intent allows nats-py and boto3 only under `adapters/` (story 1.4's S3 adapter lives there); every other module stays checked.
  - `[low]` `[reject]` (verification gap, other) `RestartPreventExitStatus` coupled to exit codes — static unit text; codes documented in `__main__` and README.
  - `[low]` `[reject]` (intent) carried — Heavy lane not independent at fetch time (`free_slots`).
  - `[low]` `[reject]` (intent) Running deliveries get `+WPI` only at pipeline steps — design choice (Design Notes); a single store call over ~100 s is not reachable with fake storage; a timer heartbeat adds a path.
  - `[low]` `[reject]` (intent) Fast-lane-full proven at pool level, not with a slow store — the new run-loop tests drive the loop; a slow real store arrives in 1.4.
  - `[medium]` `[patch]` (intent) Overlap / `/jsz`-down proven by stubs and pure tests — grouped with the adapter overlap gap; the adapter tests now cover both refusals; a live overlap would mutate the production stream.
  - `[false]` `[reject]` (intent) Live proof covers the page kind only — the matrix says the contract rejects video/gallery until epic 3.
  - `[false]` `[reject]` (intent) `ops/live` scripts import nats outside `adapters/` — AC1 scopes the boundary to `services/artifact-service`; the ops scripts are operator tools and state their deps.
  - `[low]` `[reject]` (intent) The durable persists after the proof — deliberate: commands queue for it, `ensure_consumer` binds it next start, and deleting it is a production mutation with no gain.
  - `[low]` `[reject]` (intent) Hermes deferral is a string the ledger could not parse — same as the DW-6 row: the fix edits orchestrator-owned records.
  - `[low]` `[reject]` (intent) carried — Unit template points at the shared checkout.

## Design Notes

- **Threads and loop.** The pipeline is synchronous and thread-safe. Lanes run it in worker threads, and the asyncio loop owns the NATS connection. Every adapter call from a worker thread goes through `run_coroutine_threadsafe(coro, loop).result(timeout=10)`. A failing ack or publish raises into the pipeline, which already treats it as transient: it naks, and redelivery is answered from the ledger.
- **Progress.** The pipeline calls `progress()` per step and per object. `JsDelivery` sends `+WPI` at most once every 15 s. `Lanes.tick()` runs every 15 s and sends progress to deliveries still queued. 15 s sits far inside the 120 s `ack_wait`.
- **Fetch sizing.** Fetch `min(free_slots, 8)` with a 2 s timeout. When no slot is free, sleep briefly and tick instead.
- **Fake fact.** The live proof's fact is a real `artifact_service` fact for an artifact that fake storage never wrote. It uses the slug `bloodbank` and the name `artifact-service-bus-smoke`. Its id is recorded in the Auto Run Result so that the epic 4 backfill and the 1.7 parity can skip it.
- **AD-9 audit (read-only, 2026-12-04).** Verdict: `max_age` stays 1d. Rows 1, 3 and 4 are unsafe.

  | # | Durable | Action on a command | Staleness guard | Idempotent | Verdict |
  |---|---------|--------------------|-----------------|------------|---------|
  | 1 | bloodbank-hermes-gateway (`agent.invocation.start`) | runs a full agent turn (`services/hermes-gateway/bloodbank_hermes_gateway/adapter.py:1227`) | none (`contract.py:271` only parses `time`) | yes, journal by command_id | **unsafe**: a week-old PM prompt would run an agent turn on stale context |
  | 2 | bloodbank-hermes-gateway-cancel | cancels the target invocation (`adapter.py:2553`) | none | yes (`execution_state.py:232`) | safe: the target is already terminal, so the cancel is answered `already_terminal`/`unknown_invocation` |
  | 3 | bloodbank-hermes-gateway-feedback | hands human feedback to a PM turn | none | yes | **unsafe (soft)**: the answer arrives a week late |
  | 4 | bloodbank-hermes-gateway-interactive | runs a turn for a waiting human | none | yes | **unsafe**: nobody is waiting, and the turn's cost is wasted |
  | 5 | candybar-executor-invoke | spawns the job (`candybar/src/candybar/executor/worker.py:301`) | scheduled: `_backlog_decision` (`:695`, `BACKLOG_MAX_AGE` 2 min); manual: none | yes, idempotency_key | guarded (manual invokes are a small gap) |
  | 6 | candybar-steward | runs an OpenCode task (`steward/worker.py:329`) | reaper expires queued rows older than the stream `max_age` (`role.py:64-87`) | yes, task state machine | guarded (the window tracks `max_age`) |
  | 7 | milkshake-farm-invoice | billing ledger writes (`Milkshake/src/milkshake/consumer/handler.py:259`) | `require_apply_age` refuses an apply older than 900 s (`domain/farm_command.py:403`) | yes, `farm_commands.prior` | guarded |
  | 8 | milkshake-mercury-hook | idempotent Mercury transaction sync (`consumer/hook.py`) | "covered" check (`domain/mercury_hook.py:401`) | yes | safe |
  | 9 | pilot-harvest-worker | harvest review form / file accepted tickets (`pilot/src/harvest/worker.js:123,257`) | none | yes, journal by command_id | safe: lateness only delays |
  | 10 | zellij-sentinel | resurrects panes (`~/code/infra/scripts/zellij-sentinel:1747`) | `STALE_COMMAND_S` 10 min (`:136`, `:1730`) | yes | guarded |

## Verification

**Commands:**
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass.
- `grep -rnE "^\s*(import|from) (nats|boto3)" services/artifact-service | grep -v "artifact_service/adapters/"` -- expected: no output.
- `mise run smoketest:schemas` -- expected: exit 0.
- `curl -s 'http://127.0.0.1:8222/jsz?streams=1&consumers=1&config=1'` -- expected: the durable `bloodbank-artifact-service` with the canonical config; `BLOODBANK_COMMANDS` `max_age` is 86400 s.
- `python3 ops/live/artifact-service-command-probe.py` (unit running with fake storage) -- expected: exit 0, reply `published`, fact found.

## Auto Run Result

**Status: done.** Follow-up review pass on a `done` spec. No acceptance criterion needs a human, so no `operator_actions` are owed.

**Summary.** The 1.2 pipeline runs on the live bus. A NATS runtime binds the durable `bloodbank-artifact-service` after an overlap preflight against `/jsz`. Fast (4) and heavy (1) lanes run the pipeline and send throttled `+WPI`. The outbox drains at start and every 5 s, and a node-exporter textfile is written every 30 s and removed on a clean stop. Storage is an in-memory fake behind an explicit flag, on its own sqlite. The story also adds the `--status` / `--dead-letters` CLI, a unit template under `op run`, the AD-9 audit (`max_age` stays 1d: rows 1, 3 and 4 are unsafe), stream measurements, and the reusable command probe and stream report. One level up: the lanes serve every artifact kind, the preflight protects every consumer on `BLOODBANK_COMMANDS`, and the probe and report serve the 1.4/1.6/1.7 live proofs.

**Files changed (whole story, since `35cba25ce75d6968a6944e0dd3d01a3321334b1a`).**
- `services/artifact-service/artifact_service/runtime.py`: settings, consumer plan, overlap check, lanes, progress throttle (stdlib).
- `services/artifact-service/artifact_service/adapters/nats_bus.py`: the only nats-py module. This pass: the 15-failure exit now shuts the lanes down before the connection closes.
- `services/artifact-service/artifact_service/fake_storage.py`: in-memory store, verifier and allow-all policy.
- `services/artifact-service/artifact_service/metrics.py`: textfile render, atomic write and remove.
- `services/artifact-service/artifact_service/__main__.py`: `run` / `--status` / `--dead-letters`, exit codes 0/1/2/3.
- `services/artifact-service/artifact_service/ledger.py`: `counts()` and the read-only `read_snapshot` / `read_dead_letters`.
- `services/artifact-service/tests/`: runtime, metrics, main and adapter tests. This pass added six adapter tests (run loop to `published` plus textfile contents, stop-time `nak(0)`, `JsDelivery` ack and throttle, swallowed progress failure, overlap and `/jsz`-down refusals with no CREATE) and fixed a test comment.
- `ops/live/command-stream-report.py`: this pass stops the scan at the snapshot's `last_seq`.
- `ops/live/artifact-service-command-probe.py`, `ops/systemd/artifact-service/*`, `compose/nats/{streams.json,README.md}`, `services/artifact-service/README.md`: unchanged this pass.
- `ops/live/evidence/artifact-service-1-3/`: this pass added `running-textfile.prom` and probe run 4.

**Review findings (this pass).** 46 findings: high 0, medium 5, low 36, false 3, maybe-false 2.
- **Patched entries:** 3 medium and 5 low.
  - Medium: run-loop coverage (B15 + run-loop gap), `JsDelivery` ack/progress coverage, adapter overlap / `/jsz`-down coverage (with the intent-surface row).
  - Low: fatal-path lane shutdown, running-textfile evidence, test comment, stream-report snapshot bound, metrics glue assertions.
- **Deferred (2 new):** orphan `bloodbank.cmd.audio.task.start` subject (low); `ci.yml` not running the artifact-service suite (low).
- **Rejected, with reasons:**
  - Carried from the first pass (12): shared `free_slots` (3), immutable drift (2), fake facts unmarked, fake flag with real ledger, corrupt db, pinned template / `op run` (2), tick during shutdown, shared-checkout paths.
  - The candybar "guarded" verdict (2, maybe-false): the AD-9 decision is unchanged either way.
  - DW-6 / hermes deferral string (2): the fix edits orchestrator-owned records.
  - Missing nats-py import, `-O` assert, probe `--expect` (2), probe tail window (2), triplicated audit, alert rules, running `+WPI` cadence, pool-level fast-lane proof, persisting durable, `RestartPreventExitStatus` coupling: low and unlikely, or the fix adds surface.
  - False (3): `adapters/` exemption lets boto3 in, page-only live proof, ops scripts importing nats.

**Follow-up review recommended: false.** This is a follow-up pass and it patched no high entry (patched: high 0, medium 3, low 5).

**Verification (2026-12-04, after the patches).**
- `python3 -m pytest tests -q -p no:cacheprovider`: 171 passed. The adapter file was run three times in a row (17 passed each).
- The boundary grep printed nothing.
- `mise run smoketest:schemas`: exit 0.
- `/jsz`: `bloodbank-artifact-service` has filter `bloodbank.cmd.project.artifact.create`, explicit ack, deliver `all`, `ack_wait` 120 s and `max_deliver` 20, with 0 pending. `BLOODBANK_COMMANDS` `max_age` is 86400 s.
- Live: the runtime ran in the foreground with `--fake-storage`. The probe (run 4) exited 0 with reply `published` and the fact found. SIGTERM gave exit 0 and the textfile was removed. `--status` shows 4 published, 0 outbox pending and 0 dead letters, and `--dead-letters` shows no rows.
- The unit is `not-found` and `inactive`, so it is neither installed nor enabled.
- The patched stream report reads total 85, equal to `state.messages` 85.

**Fake facts to skip in the epic 4 backfill and the 1.7 parity** (slug `bloodbank`, name `artifact-service-bus-smoke`, artifact never written to storage):
- `c6dc7cce-23aa-52a0-bbeb-63431ec955ab`
- `e1be0374-a058-5da4-81b4-af1ecf30bd2a`
- `5079136f-5e3d-50fb-aaa7-9c5514d4883e`
- `0922bb10-65c5-5035-ae5d-4fd3ee8b7ecd` (run 4, this pass)

**Residual risks.**
- The shared `free_slots` cap means fetch-time lane independence doesn't hold. It only matters once epic 3 gives the heavy lane a handler.
- Immutable-field drift on the durable fails loudly and restarts.
- Running deliveries get `+WPI` only at pipeline steps, so a single store call over about 100 s (real storage, 1.4) could lapse `ack_wait`. The ledger answers that redelivery.
- The orphan `audio.task.start` subject and the candybar backlog need settling before any future `max_age` raise.
- The overlap and `/jsz`-down refusals are proven by adapter tests, not live.
