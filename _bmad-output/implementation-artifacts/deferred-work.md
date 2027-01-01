### DW-1: Existing minio-share facts were emitted under the old id formula (no share_token_sha256 term) and now fail assert_contract on replay or re-backfill.
origin: spec-deferred 885eae82c9b2
location: services/agent-hooks/core/validate.py project_artifact_location; skillex artifacts/scripts/backfill_events.py
source_spec: `spec-1-1-contract.md`
severity: medium
reason: maybe-false: test_old_share_id_formula_is_refused pins the refusal, and backfill_events.py now re-derives different ids. Settle by counting bloodbank.project.artifact.published facts with data.artifact.host minio-share in Candystore; if any exist, add a legacy-id replay path or re-derive them once. (declared severity: medium (unverified))
evidence: Candystore holds 9 bloodbank.project.artifact.published facts with data.artifact.host minio-share from producer artifacts-skill (2026-11-19 to 2026-12-04 15:40Z; ids acf52629, 196b64fa, a3cd1126, 67533a40, 089f85dd, 49ea837d, 08ec8464, ea6ca7fe, d4545d0e); all 9 fail validate.assert_contract on artifact_id (old formula). Re-backfill is safe: skillex backfill_events.py candystore_locations()/already_held skips a minio-share location by 'share:'+sha256(token), so the old ids are never re-derived into duplicates. The vault projector's dead letters for them are acknowledged in ops/live/parity-acknowledged.json (vault_facts, 9 'legacy share id (pre-DW-1 formula)' rows, story 4.3). New minio-share facts come from artifact-service under the new formula and pass. Do not re-emit them (duplicates).
status: open (deferred 2026-12-06, settled and accepted: the 9 historic facts stay; nothing replays Candystore through assert_contract, and a legacy-id path would loosen the id contract for 9 immutable past events)

### DW-2: The artifact_service fact's lineage to its command (correlationid, origin.tool/machine/agent, actor.agent_id) is documented in 11.4 but asserted by no test or validator rule.
origin: spec-deferred e4cb2c7306ce
location: services/agent-hooks/tests/test_project_artifact_published.py; docs/event-naming.md 11.4
source_spec: `spec-1-1-contract.md`
severity: medium
reason: A single envelope cannot see its command; editing the service fact fixture's correlationid, origin.machine or actor.agent_id still passes both gates. Land a cross-fixture test with the story that builds the service emitter (epic 2).
resolution: One lineage assertion, assert_fact_lineage(fact, command) in services/artifact-service/tests/conftest.py: correlationid carried over from the command, causationid == command_id, origin.basis artifact_service, origin.tool/machine/agent equal to the command's, actor == contract.SERVICE_ACTOR (agent_id bloodbank.service.artifact-service). with_distinct_lineage(env) gives a command a correlationid that differs from its command_id (every builder sets them equal, which is too weak a probe) and a non-fixture machine and agent; origin is no part of either idempotency key. tests/test_fact_lineage.py (10 tests) runs it on every fact kind the service emits: published on minio-projects, minio-share, minio-private, r2-video video and gallery, and deleted on the three MinIO hosts and r2-video (the delete's lineage, not the create's). Mutation-checked: building the fact correlationid from command_id fails 9 of 10, hardcoding origin.machine fails 5.
status: resolved 2026-12-06 (dw-bus: services/artifact-service/tests/test_fact_lineage.py + conftest with_distinct_lineage/assert_fact_lineage)

### DW-3: test_sync_coexistence.py (sync.py vs project-notebook hook coexistence) runs in no CI job and no mise task, so it only executes when invoked by hand.
origin: spec-deferred 48af7f8d2014
location: .github/workflows/ci.yml; mise.toml validate:agent-hooks
source_spec: `spec-1-1-contract.md`
severity: medium
reason: Pre-existing: .github/workflows/ci.yml and mise validate:agent-hooks select test_attention*.py, test_asm.py, test_statekit.py and test_hotreload.py only. Wiring it in needs a skillex checkout (or SKILLEX_ALL_SKILLS) on the self-hosted runner.
status: resolved (gates group, 2026-12-05: test_sync_coexistence sets BB_HOOK_OWNERSHIP to an absent tmp path itself, so it is hermetic under unittest, pytest and CI (it failed deterministically under `python3 -m unittest` on this machine before); `mise run validate:agent-hooks` now runs it; ops/test_gate_wiring.py pins both; the bmad-loop verify list already ran it through the whole-directory agent-hooks pytest. Not a ci.yml step by design: the hosted runner cannot see the private skillex repo and a vendored project-notebook fixture would drift)

### DW-4: The dead-letter error text scrubs only the exact raw share token, so an adapter exception that percent-encodes or truncates a share storage key could leave a token fragment in the dead_letter row.
origin: spec-deferred 866f71a6d4a5
location: services/artifact-service/artifact_service/pipeline.py _exhausted (dead_letter["error"])
source_spec: `spec-1-2-ledger-outbox-pipeline.md`
severity: medium
reason: maybe-false: the fake ports raise plain messages, and no real store/verify adapter exists yet. Settle in story 1.4 by checking what text the boto3 and https-verify adapters put in their exceptions for a minio-share key (prefix "<token>/<name>/"); if it can carry an encoded token, store the exception type only. (declared severity: medium (unverified))
status: resolved (stale, checked 2026-12-05: share tokens are `[0-9a-f]{16,64}` (agent-hooks/core/validate.py), so percent-encoding leaves them unchanged; the only adapter text that carries a key is botocore's endpoint-URL errors, which hold the raw token and are replaced by `contract._scrub` (contract.py:216); `https_verify` raises messages with no URL (adapters/https_verify.py:53-64); pipeline.py scrubs the full text before the [:500] cut, so truncation happens after the token is gone; live `dead_letter` table has 0 rows)

### DW-5: BLOODBANK_COMMANDS holds 19 bloodbank.cmd.cron.candybar.invoke messages, the oldest about 18.6 h old, while the candybar-executor-invoke durable exists and its guard has a 2-minute BACKLOG_MAX_AGE.
origin: spec-deferred 9c81c69b9ec4
location: candybar executor (consumer candybar-executor-invoke on BLOODBANK_COMMANDS)
source_spec: `spec-1-3-bus-runtime-and-retention.md`
severity: medium
reason: Seen in ops/live/evidence/artifact-service-1-3/stream-report-after.json (pre-existing, not caused by story 1.3). Either the consumer is stuck or its guard does not fire. Settle it by reading the candybar-executor-invoke consumer's num_pending, num_ack_pending, num_redelivered and last-delivered sequence in /jsz?consumers=1 and checking the candybar executor's logs. (declared severity: medium (unverified))
evidence: Live /jsz 2026-12-06T01:38Z: candybar-executor-invoke (filter bloodbank.cmd.cron.candybar.invoke, ack_wait 1h) num_pending 0, num_ack_pending 0, num_redelivered 0, delivered stream_seq 635587 = ack_floor 635587 = stream last_seq 635587. The stream held no cron.candybar.invoke message; the 19 old ones seen on 12-04 were consumed (workqueue removes on ack) or aged out. The DW-7 stranded check in command-stream-report.py --strict would report any invoke left behind its ack floor.
status: resolved 2026-12-06 (stale: the consumer is current, not stuck)

### DW-6: Unreadable `deferred:` items in spec-1-3-bus-runtime-and-retention.md
origin: spec-deferred-malformed f0c6fd34f7a1
location: n/a
source_spec: `spec-1-3-bus-runtime-and-retention.md`
severity: low
reason: The dev session recorded deferred findings the orchestrator could not parse, so they were NOT filed as entries: item 1: not a mapping (got str). Read `spec-1-3-bus-runtime-and-retention.md`'s frontmatter and re-file them by hand.
status: resolved 2026-12-06 (spec-1-3 item 1 re-filed by hand as DW-57; items 2 to 4 were mappings, already filed as DW-5, DW-7, DW-8)

### DW-7: BLOODBANK_COMMANDS holds 61 bloodbank.cmd.audio.task.start messages (oldest about 23 h) that no durable filters, and the AD-9 audit covers durables only, not orphan subjects.
origin: spec-deferred 22a8ac8654d0
location: BLOODBANK_COMMANDS subject bloodbank.cmd.audio.task.start (producer unknown)
source_spec: `spec-1-3-bus-runtime-and-retention.md`
severity: low
reason: ops/live/evidence/artifact-service-1-3/stream-report-before.json and stream-report-after.json list the subject; none of the ten audited durables filters it (pilot-harvest-worker takes audio.harvest.start and audio.harvest.publish). Pre-existing, not caused by story 1.3. Harmless at max_age 1d; any future raise toward 7d, or a new durable with deliver_policy all bound to it, would replay a week of stale commands. Settle it by finding the producer of audio.task.start and deciding whether it needs a consumer.
resolution: Producer found: wax (HeyMa components/wax src/wax/events.py emit_ep_command, source //big-chungus/wax). Wax issues the command and immediately mirrors it as bloodbank.evt.audio.task.requested (same command_id), because Candystore ingests events only; nobody was ever meant to consume the command, so it is orphan by design and needs no consumer. The audit gap is closed for every subject: command-stream-report.py now lists the stream's consumers and reports an `audit` section, `orphans` (a bloodbank.cmd.> subject no durable filters, exact or wildcard; a filterless durable takes all) and `stranded` (a message matching a durable but at or below its ack floor, i.e. skipped; a durable gaining a filter does not rewind). Replies (bloodbank.rpy.>) are unacked by design and not audited. ORPHAN_BY_DESIGN holds reviewed orphans (only audio.task.start, with its reason); `--strict` exits 1 on anything else. The README AD-9 section says a max_age raise needs a clean --strict run first. Removed from the stream: exactly two messages, deleted by sequence with $JS.API.STREAM.MSG.DELETE on 2026-12-06 ~01:44Z: seq 624521 (command_id d36fe508-aa9c-432a-9f1e-8a893bd96be4) and seq 624549 (a40bb433-e799-4963-8ac2-99b4f67f5bef), both bloodbank.cmd.project.artifact.delete for r2-video name `clip`, project all-skills, 2026-12-05 12:25:50Z and 12:28:00Z, stranded below bloodbank-artifact-service's ack floor 634729 because they arrived before the durable gained its delete filter. Neither is in the service ledger (by command_id or idempotency_key); they were delete-proof probes, and later proof runs (12:37Z, 12:53Z, 13:09Z) re-sent publish/delete/absent cycles under new ids. The 21 audio.task.start messages were NOT purged (they expire within 24 h and wax refills the subject).
evidence: live `command-stream-report.py --strict` after the delete, 2026-12-06T01:44:28Z: exit 0, orphans [audio.task.start 21 messages, by_design], stranded [], unexplained 0. Before it: stranded [project.artifact.delete 2 messages, consumer bloodbank-artifact-service], unexplained 1, exit 1.
follow-up: optional, the wax owner's call: publish the mirror only as the event, which removes the ~100/day dead commands.
status: resolved 2026-12-06 (dw-bus: ops/live/command-stream-report.py audit + --strict, ops/live/test_command_stream_report.py in [verify], compose/nats/README.md AD-9 section)

### DW-8: .github/workflows/ci.yml does not run the services/artifact-service test suite; only the bmad-loop policy verify step does.
origin: spec-deferred 4010d6292c09
location: .github/workflows/ci.yml
source_spec: `spec-1-3-bus-runtime-and-retention.md`
severity: low
reason: Pre-existing CI scope (CI runs the attention tests only). The artifact-service suite is gated by .bmad-loop/policy.toml [verify] but a normal push to main never runs it.
status: resolved (gates group, 2026-12-05: ci.yml job artifact-service-tests on ubuntu-latest (bloodbank is PUBLIC), Python 3.12, runs the artifact-service suite and the vault-projector suite, 15 min cap; proven in a clean `env -i` 3.12 venv: 686 passed. The 3.12 run found a test-helper bug (Path.is_file ENAMETOOLONG on a filtergraph argument, tests/conftest.py _content_key) that 3.14 hid; fixed. test_sidecar (needs the machine's git config), test_broker (docker) and the skillex-backed suites stay out of hosted CI; ops/test_gate_wiring.py pins the job)

### DW-9: The unit template restarts every 5 s forever when `op run` itself fails (op-router down, a ref that no longer resolves), because that exit is not covered by RestartPreventExitStatus and there is no
origin: spec-deferred 8752512a8248
location: ops/systemd/artifact-service/bloodbank-artifact-service.service
source_spec: `spec-1-4-inline-store-to-minio.md`
severity: low
reason: Pre-existing: `op run` wrapped ExecStart since story 1.3. Story 1.4 adds the first real op:// refs, so a resolve failure is now possible. RestartSec=5 against the default StartLimitIntervalSec=10s / Burst=5 never trips the start limit, so the loop is unbounded and polls op-router every 5 s. The unit is not installed yet, so nothing loops today. Settle it when story 1.7 installs the unit: add StartLimitIntervalSec/StartLimitBurst (or a longer RestartSec), and check how op-router reports a failed resolve.
status: resolved (epic 1 gate: StartLimitIntervalSec=300, StartLimitBurst=5, RestartSec=10 in the unit; the unit now ends `failed` after 5 starts in 5 minutes)

### DW-10: The content-policy patterns inherited verbatim from publish.py miss case variants (.ENV, ID_RSA, Credentials.json, x.PEM), armored PGP private-key blocks and other credential formats (.p12, .pfx,
origin: spec-deferred 05a069ccd8c8
location: services/artifact-service/artifact_service/policy.py:37-38
source_spec: `spec-1-5-policy-hubs-metrics.md`
severity: low
reason: Pre-existing: publish.py REFUSE_FILES / KEY_MATERIAL (lines 61-62) have the same gaps today, and story 1.5 AC1 requires the service to behave exactly like the legacy path (moved, not copied; parity-tested). Widening the rules is a policy change: make it once in artifact_service/policy.py (append to DEFAULT_RULES or widen the patterns with re.IGNORECASE and a PGP alternative) and either mirror it in publish.py with the parity tests updated, or land it after story 5.5 deletes the legacy copy.
status: resolved (34cead6, 2026-12-05: REFUSE_FILES is case-insensitive and adds .p12 .pfx .jks .keystore .ppk .kdbx .netrc; KEY_MATERIAL adds armored PGP private key blocks and the PuTTY .ppk header; policy.py is the only copy since 5.5, tests in test_policy.py incl. near-miss negatives)

### DW-11: Hub page hrefs are HTML-escaped but not URL-quoted, so an entry path containing '#', '?', '%' or a space yields a broken link (the reply's index URLs are quoted, the page links are not).
origin: spec-deferred 4acabb1233d7
location: services/artifact-service/artifact_service/hubs.py:render_day
source_spec: `spec-1-5-policy-hubs-metrics.md`
severity: low
reason: Pre-existing: publish.py build_indexes renders the same href (html.escape only), and story 1.5 AC2 requires byte-identical hub output to the legacy path (golden fixture plus live parity). Artifact names are slug-safe (^[a-z0-9][a-z0-9._-]*$) but entry paths are only safe_path. Fix in hubs.render_day by quoting name/entry in the href, deliberately regenerating tests/fixtures/hubs/*.html, once parity with the legacy renderer no longer binds (story 5.5) or with publish.py changed in the same commit.
status: resolved (6b4c48e, 2026-12-05: render_day quotes name and entry (entry keeps '/') then html-escapes; the legacy renderer is gone since 5.5; golden day pages regenerated deliberately because `café` and the notes row are not quote-safe; new test with 'a b#c?.html')

### DW-12: The artifacts client suite (artifacts/scripts: test_publish_service.py, test_bus.py) was gated only by bloodbank's bmad-loop [verify]; nothing in the skills repo ran it.
origin: spec-1-6 `deferred:` item 1 (a bare string the orchestrator could not parse; re-filed by hand in the epic 1 gate)
location: ~/code/skillex/all-skills/artifacts/scripts
source_spec: `spec-1-6-publish-py-via-service.md`
severity: low
reason: skillex pyproject `testpaths = ["tests"]` does not collect all-skills/artifacts/scripts, and all-skills has no CI. Settled in part: `mise run test:artifacts` in all-skills runs the suite (commit f5671d9 in delorenj/skills). Still open: nothing runs it automatically on a client-only commit (no CI or hook in that repo), and the orchestrator drops a bare-string `deferred:` item instead of filing it (a bmad-loop defect, not in this repo).
status: resolved (gates group, 2026-12-05: delorenj/skills is private, so repo runner delonet-skls-r1 (~/actions-runner/skls1, online) plus .github/workflows/skill-tests.yml, a matrix with one row per skill suite (artifacts today: add a row and a path glob for the next), `mise run test:artifacts` on Python 3.12 from uv. The 3.12 run found a real client bug: publish.py is_video crashed on a name over 255 chars (Path.is_file raises there); fixed in the same skills commit. Inventory rows added to delonet-conventions/references/ci-runners.md. The bmad-loop bare-string `deferred:` drop is a bmad-loop defect, out of scope)

### DW-13: The installed unit's canonical WorkingDirectory/ExecStart (shared checkout) has never run; the live proof ran through the temporary loop-clone drop-in.
origin: spec-deferred 7d03f6c4dbd6
location: ops/systemd/artifact-service/bloodbank-artifact-service.service
source_spec: `spec-1-7-live-proof-and-finalized-skill.md`
severity: medium
reason: Unverified. The canonical unit differs from the proved one only in the two paths the drop-in overrode, and today it is a clean ConditionPathExists skip because epic 1 is not yet in ~/code/33GOD/bloodbank. Settle it after the orchestrator lands epic 1: pull the shared checkout, run `systemctl --user start bloodbank-artifact-service`, confirm `is-active`, and rerun `ops/live/artifact-service-e2e-proof.py` (that start also begins the owner's 1.7 soak gate). (declared severity: medium (unverified))
status: resolved (stale, gates group, 2026-12-05: the canonical unit has run from the shared checkout with no drop-in since 2026-12-05 17:27:39 EST: PID 1953505, cwd /home/delorenj/code/33GOD/bloodbank/services/artifact-service, DropInPaths empty, NRestarts 0, installed unit byte-identical to the repo file, journal shows commands published at 17:47, 18:02, 18:47, 19:35; epic 5 live proofs ran after the drop-in was gone)

### DW-14: The artifact-service skill says "Candybar runs it hourly" for artifact-parity.py, but the Candybar manifest is `enabled = false` and runs the 33GOD bloodbank submodule, whose ALL_LEGS has no `command`
origin: spec-deferred 6861f1e33dcb
location: ~/code/skillex/all-skills/artifact-service/SKILL.md:129
source_spec: `spec-1-7-live-proof-and-finalized-skill.md`
severity: low
reason: `~/code/33GOD/.candybars/artifact-parity.candybar.toml:24` reads `enabled = false`. The sentence was already in SKILL.md before story 1.7 (the 1.7 diff only appended the command-leg sentence after it), so the stale claim is pre-existing. Settle it when the parity Candybar is enabled after epic 1 lands in the shared checkout, or reword the sentence to "runs hourly once its Candybar is enabled".
status: resolved (stale, gates group, 2026-12-05: ~/code/33GOD/.candybars/artifact-parity.candybar.toml is `schedule = "7 * * * *"`, `enabled = true`; the 33GOD gitlink for bloodbank equals the shared HEAD and ops/live/artifact-parity.py ALL_LEGS includes `command`; artifact-parity.prom, last-report.json, state.json and streak.json were all rewritten at the 20:07 EST slot, so SKILL.md's "Candybar runs it hourly" is true. Unrelated, for the parity watch: the 20:07 run read artifact_parity_missing{leg="hook"} 6)

### DW-15: A recreated BLOODBANK_COMMANDS stream restarts its sequence at 1, so every location row's `head_seq` would then outrank new commands and they would be answered `superseded`.
origin: epic 1 gate (AD-12 stream-sequence order)
location: services/artifact-service/artifact_service/pipeline.py (`_is_out_of_order`)
source_spec: `spec-1-2-ledger-outbox-pipeline.md`
severity: low
reason: The stream is never recreated in normal operation (a purge keeps the sequence; `max_age` expiry does not reset it), and the failure is loud (`superseded` replies for fresh publishes). If the stream is ever deleted and recreated, clear the column first: `sqlite3 <ledger> "UPDATE location SET head_seq = NULL"`. Not worth storing a stream identity today.
evidence: pipeline.py _is_out_of_order returns True only when the delivery sequence is below head_seq AND view.requested_at <= the location watermark; a fresh publish after a stream recreate has a newer requested_at than every stored watermark, so it is applied, not answered superseded. Residual: a tie or older-clock command in the same second after a recreate. The stream has not been recreated (live created 2026-08-28T00:00:31Z; compose/nats init.sh only adds streams). Keep the recovery note (`UPDATE location SET head_seq = NULL`) if the stream is ever deleted.
status: resolved 2026-12-06 (stale: the intent-first rule replaced seq-alone ordering)

### DW-16: The in-flight guard still acks a redelivery of a command another worker is running; a worker that stalls past `ack_wait` inside a single S3 call (no `+WPI` can be sent mid-call) loses the original's nak.
origin: epic 1 gate (finding: lock waits and prune loops sent no +WPI)
location: services/artifact-service/artifact_service/pipeline.py (`handle`), artifact_service/hubs.py
source_spec: `spec-1-3-bus-runtime-and-retention.md`
severity: low
reason: The gate fixed the reachable causes (lock waits poll `+WPI` every 10 s, the prune loop sends one per delete, every put and verify already did). What remains is one blocking S3/https call or one hub rewrite (two lists and two puts, no progress inside) lasting over 120 s: boto3 is set to 5 s connect, 30 s read, 3 attempts per call. The client spool recovers such a command (resend after at least 10 minutes). Revisit with a heartbeat thread per running delivery if a 120 s stall is ever observed in the journal.
resolution: The heavy lane's heartbeat thread (_heartbeat, +WPI every HEARTBEAT_S 10 s) already wrapped downloads, uploads, video list/delete and purges. The page path's per-object loops (_write store.put, _verify verifier.sha256, _prune list_keys/delete, _delete_objects store.delete on the MinIO hosts, _head_is_served verifier.sha256, _materialize staging.fetch) and the hub rewrite (two lists and two puts inside one hubs.rewrite call) now run under one heartbeat each, so a single stalled S3/https call keeps sending progress and cannot outlive ack_wait. The in-flight guard's ack semantics are unchanged. tests/test_heartbeat.py blocks each call for 15 heartbeat periods and requires >= 5 progress calls during it (all fail on the old code); the delete, claim-check fetch and duplicate head check were found unwrapped by the dw-bus review and are covered by their own cases, and checks no heartbeat thread outlives the command. No stall had been observed: 3 days of bloodbank-artifact-service journal had no in-flight/redelivery/exhaust/dead-letter line.
status: resolved 2026-12-06 (dw-bus: pipeline.py _write/_verify/_prune/_rewrite_hubs; rep-bus: _delete_objects, _head_is_served, _materialize; tests/test_heartbeat.py)

### DW-17: The pipeline holds every materialized file in memory before the first write, so a command with many or very large staged refs can exhaust service memory.
origin: spec-deferred 66db11277080
location: services/artifact-service/artifact_service/pipeline.py:493
source_spec: `spec-2-1-staging-bucket-and-ref-reads.md`
severity: medium
reason: Pipeline._materialize builds a list of Material(bytes) for every file before _write (pipeline.py L493-509, L397-402); this predates story 2.1, but refs now let a command carry far more than 512 KiB. 2000 files at the schema's per-file maximum is unbounded. Matters for epic 3 video; settle it with a cumulative materialized-bytes cap or streaming writes when the heavy lane lands.
status: resolved (d72d5b4, 2026-12-05: one `FAST_LANE_MAX_BYTES` = 1 GiB in pipeline.py, checked against the declared bytes_total at the top of `_materialize` before any fetch: rejected `too_large`, non-retryable, nothing written; skillex bus.py mirrors it (`check_fast_lane_bytes`, skills e9278fb) and publish.py refuses on stat before spooling. Streaming writes were not needed)

### DW-18: The share link lint misses some internal links: non-UTF-8 text, text types outside SHARE_LINT_EXT (.xml, .csv, .yaml, .map, .webmanifest, .ipynb) and files over 5 MB.
origin: spec-deferred 95c5ca65f81c
location: services/artifact-service/artifact_service/policy.py:48 (INTERNAL_LINK, SHARE_LINT_EXT, LINT_SIZE_LIMIT); skillex artifacts/scripts/publish.py INTERNAL_LINK
source_spec: `spec-2-3-share-through-the-service.md`
severity: medium
reason: (Multi-label hosts fixed at the epic 2 gate: legacy parity was no reason to wait, story 2.3's review had already changed both copies together, and the service lint is the only enforcement on the default path.) Verified on the regex: at `b` the lookbehind (?<![\w.-]) fails after a dot, and from `a` the run [\w-]+ cannot cross `.b`, so a.b.delo.sh has no hit. The regex, extension list and 5 MB limit are publish.py's legacy lint, copied by design (spec Always: parity-tested; matrix row "Lint scope": legacy parity), so the gap predates this story and lives in both copies. Fixing it changes both copies and the parity test together.
status: resolved (34cead6, 2026-12-05: the lint covers .xml .csv .tsv .yaml .yml .toml .map .webmanifest .ipynb plus any text/*, *json or *xml media type, the 5 MB skip is gone (a 20 MB word run still lints in linear time, tested), and UTF-16/32 text is read when a BOM says so, the UTF-8 reading always runs too; BOM-less UTF-16 is still not detected; follow-up 2026-12-05: with no size skip a 1 GiB share text file took about 88 s of GIL-held regex and could outlive ack_wait, so the lint now scans in 8 MB chunks that tick delivery progress, the same matches as the whole-text scan, tested)

### DW-19: The ops/live harness tests (test_artifact_caller_compat.py, like the sibling test_artifact_parity.py and test_bb41_consumer_retirement.py) run in no mise task or CI step, so the anchor-drift and
origin: spec-deferred 936a0ebc43d6
location: mise.toml (unittest tasks), .github/workflows/ci.yml, ops/live/test_*.py
source_spec: `spec-2-4-caller-compatibility-sweep.md`
severity: medium
reason: mise.toml and .github/workflows/ci.yml discover only services/* and cli/tests; grep for test_artifact_caller_compat / ops/live finds no task. The gap is a convention of the whole ops/live directory, predating this story; close it for every ops/live test in one change.
status: resolved (gates group, 2026-12-05: `mise run test:live-ops` is one `unittest discover -s ops/live -p 'test_*.py'` (259 tests, ~35 s), so a new test_*.py is collected with no edit; the bmad-loop [verify] list swapped its three per-file lines for the same discover line, which now also runs test_artifact_caller_compat and test_bb41_consumer_retirement; ops/test_gate_wiring.py fails when either is dropped. Also run on every push: ci.yml job ops-gate-tests (ubuntu-latest, 3.12, 268 tests with an empty HOME and no skillex, the machine-only tests skip) and `mise run test:ops-gates`, chained into smoketest:ops; rep-gates follow-up)

### DW-20: Unreadable `deferred:` items in spec-2-5-default-on.md
origin: spec-deferred-malformed 4002870cc9a0
location: n/a
source_spec: `spec-2-5-default-on.md`
severity: low
reason: The dev session recorded deferred findings the orchestrator could not parse, so they were NOT filed as entries: item 1: not a mapping (got str); item 2: not a mapping (got str). Read `spec-2-5-default-on.md`'s frontmatter and re-file them by hand.
status: resolved (epic 2 gate re-filed both items: the ghost row is acknowledged in `ops/live/parity-acknowledged.json` and the proof now restages and resends its ghost; the bridge guard is `ops/bmad-loop-landed.sh`, run before `bmad-loop run` and after the push)

### DW-21: One share URL, two artifact ids: `--share-token T` from a second project slug is the same storage prefix and now the same ordering location, but its wire `artifact_id` and `idempotency_key` still follow AD-5 (slug included).
origin: epic 2 gate (finding: share location included the slug but the storage prefix did not)
location: services/agent-hooks/core/validate.py (`project_artifact_location`), services/artifact-service/artifact_service/contract.py (`CommandView.location` vs the wire id)
source_spec: `spec-2-3-share-through-the-service.md`
severity: low
reason: The gate fixed the harmful part (ordering, locking, watermark and prune now key on `minio-share|<token_sha>|<name>`, so a late older resend from another slug is superseded and two slugs cannot interleave puts). The AD-5 id formula is the wire contract shared with the legacy publisher and every consumer of `project.artifact.published`; changing it re-ids every share fact ever published. Consequence left: a republish of one share URL from another slug is announced as a new artifact id (and answers `published`, not `duplicate`, because the head key differs). Existing share rows in the ledger `location` table are keyed by the old slug form, so the first command per share URL after the gate re-publishes once. Revisit only if a consumer needs one id per share URL.
status: resolved (2026-12-06, dw-ident: mapped, not rejected. The location row now stores the `slug`, project name and `artifact_id` of the project that first published it (`location.slug`, `location.project_name`, backfilled from the outbox facts at open: 29 of 29 live share rows and every r2-video row recovered). While a location is live, `Pipeline._claimed` rebinds every later create to that identity (`CommandView.with_identity`), so a second slug's republish of one share URL is `duplicate` for the same bytes and announces the SAME `artifact_id` for new ones (fact `data.project` and reply `ordering_key` name the owning project; the fact id is the owner's formula, so Candystore dedupes it). The share head key compares through `dedupe_key`, recomputed from the head's slug, so nothing already published re-publishes and no wire id changed. Why mapped: AD-12 already makes the URL one location and video.py takes its slug from the current directory, so rejecting would break republishing a URL from another directory. Contract: `_create_reply_artifact` no longer recomputes a share reply's `idempotency_key` (the sender's slug is not in the reply; same carve-out r2-video has), fixture `project.artifact.create.reply.share.claimed.json`, docs/event-naming.md 11.4.1 "Location identity". A deleted location is free again and the next sender claims it. Tests `services/artifact-service/tests/test_identity.py` (20, 11 fail without the fix), `test_project_artifact_create.py`)

### DW-22: A `failed` retryable ledger row has no terminal fate of its own: an orphan (its blob gone for good, its spool entry removed) stays non-final and counts as a parity `command` miss until someone acknowledges it by hand.
origin: epic 2 gate (finding: the 2.1 proof's ghost row blocked the soak gate)
location: services/artifact-service/artifact_service/pipeline.py (`_answer_error(final=False)`), ops/live/artifact-parity.py (`leg_command`, `load_acknowledged`)
source_spec: `spec-2-1-staging-bucket-and-ref-reads.md`
severity: low
reason: The gate fixed the cause (the proof restages and resends its ghost) and gave parity a reviewed, git-tracked acknowledgment file for the one row that cannot be resent (`ops/live/parity-acknowledged.json`, shown as `acknowledged_non_final`, never a miss). A service-side expire/dismiss command (a final row written through the ledger) was NOT built: it would be a new operator command and state with one known user, and AD-7 keeps `failed` retryable on purpose. Build it if a second orphan ever appears outside a test.
status: resolved (2026-12-06, dw-ident: `abandoned`. `Ledger.abandon_stale` turns a retryable `failed` row not updated for 14 days (`pipeline.ABANDON_AFTER`: past the 10 day staging ILM, the 1 day stream age and the 1 day resend backoff cap) into `abandoned`, final = 1, its last reply kept; the runtime sweeps hourly and once at start (`Pipeline.sweep_orphans`, ids only logged). Parity `command` counts it as final, not non-final. Not a dead end: `final_reply` and `commit` treat `abandoned` as open, so a resend from a client spool that still holds the blob re-runs and publishes. Live: on a copy of the live ledger, a 1 day window abandons the one ghost row f300247b-f1ea-47ea-a0ef-e668b51c3b9b and the real 14 day window will when it ages out on 2026-12-18; its `parity-acknowledged.json` entry stays until then and is harmless after. Tests `test_identity.py` (sweep, resend), `test_ledger.py`, `test_nats_adapter.py` (sweep at start, a failing sweep never stops the runtime), `test_artifact_parity.py`)

### DW-23: `redeploy-landed.py` `WATCH` is a hand-kept map from unit name to imported trees, so a new service that imports a sibling tree is invisible until someone adds its row.
origin: epic 2 gate (finding: a validator-only landing never restarted artifact-service)
location: ops/systemd/redeploy-landed.py (`WATCH`)
source_spec: `spec-2-5-default-on.md`
severity: low
reason: Rows cover the three artifact units (core.validate and the project schemas). A unit-file metadata line (`# redeploy-watch:`) was considered and rejected: the installed unit is a copy that would have to be re-installed to change what is watched, while the map ships with the checkout the redeploy runs from. `test_every_artifact_unit_that_imports_the_validator_watches_it_and_the_schemas` pins the current rows. Other bloodbank units (`bloodbank-http`, `agent-hooks-health`) run from the repo root, so their WorkingDirectory already covers what they import.
status: resolved (gates group, 2026-12-05: redeploy-landed.py `unwatched()` reads each unit's code for imports of agent-hooks `core` (and, through core.validate, the schemas tree it caches) and the dry run prints a `warn:` per WATCH row that is missing; a test runs it over every tracked *.service template, so a new unit that imports core fails a test instead of a landing. The guard found one live gap on its first run: hook-hub imports core.envelope -> core.validate and had no `schemas` row; added. The `# redeploy-watch:` unit metadata stays rejected)

### DW-24: The artifact-service ordering location for r2-video is the slug-scoped wire location, but the R2 URL (<token>/<name>) does not depend on the slug, so the same name published from two projects would
origin: spec-deferred 387311efa6cb
location: services/artifact-service/artifact_service/contract.py:254
source_spec: `spec-3-1-video-contract.md`
severity: medium
reason: CommandView.from_envelope sets location = wire_location ("r2-video|<slug>||<name>") for r2-video, while minio-share deliberately drops the slug because the URL is slug-independent. video.py resolves a name's token across the whole bucket, so two projects publishing "demo" reach the same R2 prefix. Unreachable today (the pipeline rejects r2-video with kind_not_served before any lock or write); it matters once story 3.3 decides token authority and the physical ordering key (e.g. "r2-video|<name>"). (declared severity: medium (unverified))
status: resolved (story 3.3 (281e9ad) made the ordering location `r2-video|<name>` (no slug) with the token authority; the epic 3 gate (6ea1e70) added the dedupe key so two slugs publishing one name answer duplicate, pinned by test_token_authority)

### DW-25: Unreadable `deferred:` items in spec-3-2-service-video-encode.md
origin: spec-deferred-malformed 7eae553b482c
location: n/a
source_spec: `spec-3-2-service-video-encode.md`
severity: low
reason: The dev session recorded deferred findings the orchestrator could not parse, so they were NOT filed as entries: item 1: not a mapping (got str); item 2: not a mapping (got str); item 3: not a mapping (got str); item 4: not a mapping (got str); item 5: not a mapping (got str); item 6: not a mapping (got str); item 7: not a mapping (got str). Read `spec-3-2-service-video-encode.md`'s frontmatter and re-file them by hand.
status: resolved (epic 3 gate: the items are re-filed by hand below. #8 (fact_by_key had no index) is fixed: `ledger_idempotency_key` plus a reply-based lookup; #9 and #10 and #19 landed in 3.3 (the R2 sink answers from stored metadata, the purge precedes the prune, the heartbeat is pinned); #12 -> DW-28, #22 -> DW-29, #11/#18 -> DW-30)

### DW-26: Two locations (different project slugs) that send the same token and name write to one sink prefix, so the second overwrites and prunes the first's media without a token_conflict.
origin: spec-deferred aec04aa0a962
location: services/artifact-service/artifact_service/pipeline.py:_check_token
source_spec: `spec-3-2-service-video-encode.md`
severity: medium
reason: _check_token only refuses a page under the prefix for another NAME; the same name from another location passes, and the location lock is per location, not per token. Token ownership is token resolution, which the intent assigns to 3.3 (it also carries 3.1's slug-scoped r2-video ordering-location deferral). Unreachable in 3.2: the live unit is unwired.
status: resolved (story 3.3 (281e9ad) resolves a name's token through one authority (ledger binding, else the sink, else the sent token) and orders on `r2-video|<name>`, so two slugs sending one name serialize on one lock; the epic 3 gate (6ea1e70) closed the stale-binding hole. Two DIFFERENT names sending one explicit token at once is a separate gap: DW-31)

### DW-27: The thin client's --gallery path is not served by the live artifact-service yet, so no live gallery publish through video.py has run.
origin: spec-deferred 149c33a75e57
location: skillex all-skills/artifacts/scripts/video.py service_gallery; bloodbank-artifact-service.service deployment
source_spec: `spec-3-5-video-py-thin-client.md`
severity: medium
reason: 2026-12-05 follow-up review: ARTIFACTS_VIA_SERVICE=1 video.py --gallery artifact-service-3-5-gallery-proof a.mp4::A::warm b.mp4::B passed the live service's contract validation but was answered rejected kind_not_served ("kind 'gallery' is not served yet"). bloodbank-artifact-service.service runs from ~/code/33GOD/bloodbank at aefd5c6 (story 3-3); story 3-4 (galleries) is only in the loop clone until the epic lands. Settle by rerunning the same command after epic 3 lands and the unit redeploys, then fetching receipt.manifest_url (2 items) and entry_url.
status: resolved (epic 3 gate, 2026-12-05: the unit runs 3.4 and plain `video.py --gallery` (default-on) published a two-clip gallery to https://v.delo.sh, both players and gallery.json served 200, both mp4s video/mp4, the rerun answered duplicate; evidence `ops/live/evidence/artifact-service-epic3-gate/video-live-proof.json`)

### DW-28: The video page tags captions `srclang="en" label="English"` unconditionally.
origin: epic 3 gate (re-filed from spec-3-2 review #12)
location: services/artifact-service/artifact_service/video.py (page renderer, `<track>`)
source_spec: `spec-3-2-service-video-encode.md`
severity: low
reason: A caption file in another language is announced as English. Fixing it needs a language field on `artifact.video` (a contract and schema change in the validator, the fixtures and video.py's `--captions` flag), which is an epic-level change for a cosmetic attribute nobody has hit: every caption file today is English.
status: resolved (DW group video, 2026-12-06: `artifact.video.captions.lang` (optional BCP-47 shape, 2-35 chars) through `core/validate.py`, `schemas/bloodbank/project/artifact.create.json`, fixture `project.artifact.create.command.video-lang.json` and `bb emit --check`; the player page renders `<track srclang>` and a menu label from it (`en` -> English, `pt-BR` -> Portuguese (pt-BR), unknown tag -> the tag); absent stays `en`/English and leaves the idempotency key unchanged, a given tag moves it. Client: `video.py --captions-lang TAG` (local BCP-47 check, refused without `--captions`) and `bus._video_shape_check` mirror, skills commit 3acfbb9. Tests: agent-hooks `test_project_artifact_create.py`/`test_bb_emit_artifact_create.py`, service `test_video.py` (page, escaping, e2e default and es/de, key moves), client `test_video_service.py`/`test_bus.py`)

### DW-29: `has_space` assumes the output is no larger than the staged inputs (2 x bytes_total + reserve).
origin: epic 3 gate (re-filed from spec-3-2 review #22)
location: services/artifact-service/artifact_service/video.py `VideoEncoder.has_space`
source_spec: `spec-3-2-service-video-encode.md`
severity: low
reason: A low-bitrate source transcoded at maxrate 8M can exceed its source. The estimate needs the duration, which exists only after the probe (after the disk check), and ENOSPC already answers `insufficient_disk` (failed, retryable) with the workspace removed, so the failure is clean and only late. Move the check behind the probe if a real clip ever fills the disk.
status: resolved (DW group video, 2026-12-06: `output_bytes_bound` + `VideoEncoder.require_room` run after the probe, before ffmpeg writes: a transcode is bounded by `duration x (maxrate 8 Mbit/s + 160 kbit/s audio) x 1.1` (the ffmpeg command line takes its rates from the same constants), a remux by the source size, an unknown duration by 2 x the source, plus the reserve; a miss raises `NoSpace`, answered `insufficient_disk` (failed, retryable, workspace removed) like the early check. Applies to every video, audiogram and each gallery item (the free space already counts earlier items' outputs). Mid-encode ENOSPC verified: `NoSpace` -> `insufficient_disk` retryable with the workspace removed, tested for video (existing) and now for a gallery. The early `has_space` check stays, documented as inputs only. Tests in `test_video.py` and `test_gallery.py`; real-ffmpeg run: a 2 s hevc clip with `free=1 GiB` is refused `NoSpace`, with room it encodes)

### DW-30: Missing service-video tests: a real HDR tone-map encode, `build_fact` failing after an encode, concurrent same-key deliveries on a lane wider than one.
origin: epic 3 gate (re-filed from spec-3-2 review #11 and #18)
location: services/artifact-service/tests/test_video.py, tests/test_pipeline.py
source_spec: `spec-3-2-service-video-encode.md`
severity: low
reason: The heavy lane is one wide and `done.json` resume is pinned, so the concurrent case is unreachable; `build_fact` is a pure function over the outputs and the epic 3 live proof ran the whole path. An HDR sample file is needed for the tone-map test and none is kept in the repo.
status: resolved (DW group ops. Items 1 and 2 are tested: test_video.py now carries a real HDR PQ tone-map encode through ffmpeg (zscale + tonemap=hable, synthesised with lavfi and libx265 `colorprim=bt2020:transfer=smpte2084`, so no sample file is kept), its mocked twin and the no-zscale fallback, and `build_fact` failing after a finished encode with the redelivery completing (61abc14). Item 3 is unreachable: video and gallery run only on the heavy lane, which is one wide (`LANE_SIZES = {"fast": 4, "heavy": 1}`, `HEAVY_KINDS`, runtime.py:70), and page kinds on the wide lane never touch the encoder or `done.json`.)

### DW-31: Two different names that send the same explicit `--token` at the same moment can write interleaved objects under one prefix.
origin: epic 3 gate (review of story 3.3)
location: services/artifact-service/artifact_service/pipeline.py (`_check_token`, `_process_video`)
source_spec: `spec-3-3-r2-publish-and-token-authority.md`
severity: low
reason: The location lock is per name and `_check_token` refuses a prefix that already holds another name's page, but the check and the first put are not atomic across two names. The window needs two producers handing the same hand-picked token to two names within one encode; minted tokens are random and the token lookup binds a name to its token first. If it ever happens the next publish of either name answers `token_conflict`, nothing is lost silently. A per-token lock would close it.
status: resolved (stale, checked 2026-12-05: `LANE_SIZES = {'fast': 4, 'heavy': 1}` is a constant with no env override (runtime.py:70) and every video/gallery create goes to the single heavy lane (lane_for, HEAVY_KINDS), so two names can never encode or put at once; live video_token has 10 rows, 10 distinct tokens. If the heavy lane is ever widened, make ledger.bind_video_token refuse a token already bound to another name inside the same lock (token_conflict))

### DW-32: The service writes R2 and purges Cloudflare with the credentials legacy `video.py` uses, not its own.
origin: epic 3 gate (review of story 3.3)
location: ops/systemd/artifact-service/artifact-service.env.op (the five R2 / Cloudflare refs)
source_spec: `spec-3-3-r2-publish-and-token-authority.md`
severity: medium
reason: The unit's refs point at item "Cloudflare R2 - video bucket (v.delo.sh)", the item agents' `video.py` reads, so the service holds the shared key pair and purge token. Minting a bucket-`video` writer token and a zone Cache Purge token for the service is credential creation, which is the operator's, and the lock-down that makes the service the only R2 writer is story 5.4 (AC3 now names it). Until then log scrubbing covers every one of these values (`logscrub._SECRET_ENV`, tested against the adapter's reads).
status: resolved
resolved: story 5.4. The unit's five refs now name item `he4o3os42dxug2wms35uz1cwrc` (bucket-`video` R2 writer token plus a zone Cache Purge token, minted for the service alone); the shared item is untouched until 5.5. Proof: `ops/live/artifact-scoped-credentials-proof.py` step K and `ops/live/artifact-service-r2-publish-proof.py` (PASS on the new tokens).

### DW-33: A republish of the same name and url_date with different bytes mixes versions in one vault folder (old index.html kept, new bytes at index-<sha8>.html, relative links resolve to the old siblings).
origin: spec-deferred a92c5e534620
location: services/artifact-vault-projector/main.py Projector.commit_published / VaultWriter.write
source_spec: `spec-4-1-projector-consumes-published.md`
severity: medium
reason: The no-clobber and deterministic -<sha8> rules apply unchanged by epic AC3 and AD-16, so the sink never replaces its own earlier projection. The created input has always behaved this way for revisions. Owner decision needed: keep it, use a whole-folder <name>-<manifest8> sibling when any file conflicts, or let the sink replace files it wrote itself (tracked in projections).
status: resolved (epic 4 gate, 2026-12-05: the projector records (vault_path, sha256) of every file it writes in `vault_files`; a republish replaces an untouched owned file atomically in place, removes owned files the new manifest dropped, and keeps a -<sha8> sibling only for a file a human edited or one the sink never owned. The Obsidian plugin's `pipeline-status` frontmatter does not count as an edit. Files projected before the gate carry no ownership row, so their FIRST republish still takes a sibling: DW-37)

### DW-34: Nested file-where-a-directory-is-needed substitution (a regular file named `assets` inside the artifact folder sends `assets/style.css` to `assets-<sha8>/style.css`) has no test; only the
origin: spec-deferred caebf791d21c
location: services/artifact-vault-projector/test_published.py TwoInputTests (add a case with a pre-made file at <folder>/assets)
source_spec: `spec-4-1-projector-consumes-published.md`
severity: low
reason: VaultWriter._walk substitutes every component from subst_from on (index >= subst_from), and commit_published passes subst_from = len(project_parts) + 1. TwoInputTests plants a clash only at the artifact folder itself; a regression to index == subst_from would pass every test and turn a nested clash into MappingError -> retry-exhausted hold. Review pass 2 verification-gap layer.
status: resolved (d26caf2, 2026-12-05: TwoInputTests case with a human file at <folder>/assets; asserts projected, the file untouched, assets-<artifact_id[:8]>/style.css written, replay lands in the same sibling; mutation-checked: `index == subst_from` at main.py:856 fails it)

### DW-35: The production unit bloodbank-artifact-vault-projector still runs the shared checkout's epic-3 code, so the published durable has no consumer until epic 4 lands and the unit restarts.
origin: spec-deferred bfe2b9dcd5a4
location: ~/.config/systemd/user/bloodbank-artifact-vault-projector.service
source_spec: `spec-4-3-backfill-and-live-proof.md`
severity: medium
reason: systemctl --user cat bloodbank-artifact-vault-projector: ExecStart runs ~/code/33GOD/bloodbank/services/artifact-vault-projector/main.py; that checkout is at 142d4fe (epic 3) and has no published input. The live proof (07/08) ran a projector from this clone, which is no longer running. Code defaults ARTIFACT_VAULT_INPUTS to created,published, so pulling the landed epic into the shared checkout and restarting the unit closes it. Loop mode forbids pushing from this story, so the cut-over belongs to the epic landing/gate. Facts published meanwhile wait on the durable (7-day max_age) and stay in Candystore for --backfill.
status: resolved (epic 4 gate, 2026-12-05: the shared checkout was pulled and the unit restarted; the parity vault leg then read the real backlog)

### DW-36: The hub token that artifact-service 4.3 evidence committed (index-<token>.html) is still valid and still in git history of a public repo.
origin: epic-4-gate finding H
location: ops/live/evidence/artifact-service-4-3/07-live-publish.txt (history before the epic 4 gate commit)
source_spec: `spec-4-3-backfill-and-live-proof.md`
severity: medium
reason: The file is redacted to `index-<hub-token>.html` and `services/artifact-service/tests/test_evidence_redaction.py` fails on any such token under ops/live/evidence. Rotating the bb project hub token is a credential change and rewriting a public repo's history is a force-push: both are Jarad's call, not an agent's. The token only makes a browse page of already-public objects unguessable; the objects themselves are public.
status: resolved 2026-12-31 (rotated on Jarad's yes: new value in the vault item, unit restarted, `artifact_service retire-hubs --apply` rewrote 451 hub pages across 64 projects and deleted the old ones; the old links answer 404 and no object carries the old token. The token was one shared suffix for every project, not only bb. The string left in git history opens nothing. History is not rewritten: it would change 190 main commits, 9 remote branches and 26 commits pinned by 33GOD)

### DW-37: Files the vault projector wrote before the epic 4 gate have no `vault_files` ownership row, and six live folders already merge two artifacts into one.
origin: epic-4-gate findings F and G
location: ~/.local/state/artifact-vault-projector/state.sqlite3; DeLoDocs Projects/*/<date>/<name>/
source_spec: `spec-4-1-projector-consumes-published.md`
severity: low
reason: Ownership is recorded from the gate on. A pre-gate file therefore behaves as before on its first republish (a -<sha8> sibling), then is owned and replaced in place. Folders that two artifacts already share are not split: the new rule only stops a NEW artifact from joining an owned folder. Splitting means choosing which files belong to which artifact, and the vault is a Syncthing-synced Obsidian vault that is never committed to, so an operator does it with --move-folder when one is noticed.
status: resolved (DW group ops. Root cause was wider than the reason above: `commit_published` looked ownership up by the PRIMARY path while the owned row was the `-<sha8>` sibling, so a pre-gate primary stayed stale for ever and every republish wrote a new sibling. 5542ace: `artifact-vault-projector --adopt-ownership [--split] [--apply]` adopts a file equal to one of its artifact's own fact revisions (sha history from Candystore, time-bounded), collapses the stale primary to the current owned bytes, and splits a folder two artifacts share (the first projected keeps `<name>/`, the other gets `<name>-<token8>/`, with its pointer note and projection rows); a hand-edited file is never touched; the republish self-heals the same case. Live: dry run then `--apply` on the real vault, 0 unowned folders and 0 merged folders left, both launch-dashboard folders hold only the current owned index.html and dashboard.json, 477 folders and 4291 ownership rows; evidence ops/live/evidence/artifact-service-dw/dw37-*.json)

### DW-38: The epic 1-3 proof scripts leave their probe artifacts in MinIO, R2 and the vault.
origin: epic-4-gate finding J
location: ops/live/*proof*.sh and evidence readmes
source_spec: `spec-4-3-backfill-and-live-proof.md`
severity: low
reason: The probe notes, folders and MinIO objects of epics 1-3 were removed by hand at the epic 4 gate (the epic 3 video/gallery probes were no longer in R2). The service has no delete command (`mc rm` and `video.py --delete` are operator tools), so a self-cleaning proof needs a delete door first. Epic 4's own live proof removes its probe note and artifact by hand and says so in its evidence.
status: resolved (DW group ops. Bucket side: the 51 confirmed probes (MinIO project pages, share links and folders, and two R2 clips; the full list is in the evidence file below) were deleted through `publish.py --delete` and `video.py --delete`, each receipt `deleted`, objects gone, anonymous URL 404, and 51 `deleted` facts landed in Candystore (ops/live/evidence/artifact-service-dw/dw38-probe-list-before-delete.txt, dw38-bucket-purge-receipts.json). Vault side: 2c96a93 adds `artifact-vault-projector --retire ARTIFACT_ID... [--apply]` (removes only untouched sink-written files and a pointer note still in the sink's own shape, drops the ownership rows, tombstones the projection rows so a replay does not bring the probe back); 67 probe artifacts retired live, 0 edited, 0 left behind (dw38-vault-retire-*.json). Proofs: 4931347 adds ops/live/probe_ledger.py and wires every publishing ops/live proof to it (delete through the service, then retire, on exit, receipts in the evidence; the three in-process proofs are listed with the reason in test_probe_ledger.py); a live run of artifact-service-store-proof.py left nothing in MinIO or the vault. Reserved and untouched: the index-<retired-hub-token>.html hubs (DW-36) and projects/tolt-311-proof. Still waiting for the owner's yes: artifact-parity-proof, artifact-parity-busdown, artifact-event-selftest (+ R2 -video/-gallery/-gallery-one/-gallery-two, share artifact-event-selftest-share), R2 rv-dupkey-014215, i16-rev-correctness-013624, i16-rev-gal-013650 and their vault notes, plus the older direct-write probes in the vault with no bucket twin (scoped-cred-*, scoped-del-*, private-2026*-page, epic3-gate-*, review-binding-probe-*))

### DW-39: The docker-NATS suite services/artifact-sidecar/test_broker.py, the only real-broker check of the command path, runs in no gate.
origin: spec-deferred acb230a05719
location: services/artifact-sidecar/test_broker.py
source_spec: `spec-5-2-sidecar-sends-commands.md`
severity: medium
reason: .bmad-loop/policy.toml [verify] runs test_sidecar.py and test_artifact_parity.py but not test_broker.py; smoketest-project-artifact-contracts.py loads only test_sidecar; no mise task or CI workflow names test_broker. Its assertions (Nats-Msg-Id == command_id on a real WorkQueue stream, no Bb-Resend on the first send, the reply over the core subscription, no durable on BLOODBANK_COMMANDS, crash-recovery resend) are protected only when someone runs it by hand. The gap predates story 5.2; the story moved more of the broker contract into this file.
status: resolved (gates group, 2026-12-05: `mise run test:sidecar-broker` (docker, ~65 s, the description says so); the policy.toml [verify] lines no longer hardcode /home/delorenj/.local/share/mise/installs/python/3.14.4/bin/python3.14 (they use python3, which is that interpreter on this machine's PATH); ops/test_gate_wiring.py fails on a hardcoded home interpreter or a dropped test_broker line. Deliberately not in hosted CI (docker NATS, flake for no gain))

### DW-40: An r2-video delete sent from a different project directory carries a deleted fact and reply whose artifact_id differs from the original published fact's.
origin: spec-deferred 35d255af23df
location: services/artifact-service/artifact_service/contract.py:736
source_spec: `spec-5-3-delete-through-the-service.md`
severity: low
reason: video.py takes the project slug from the current directory (video_project). The r2-video ledger location is name-only (`r2-video|<name>`), but artifact_id is uuid5 of the wire location, which includes the slug (contract.py:736-744). The delete still removes the right objects because the lock and head key on the name. Create from a second directory already has the same mismatch, so the root cause is the pre-existing r2-video identity model (story 3.x), not the delete path. Settle it by choosing one rule: make r2-video artifact_id name-only, or use the head's artifact_id in the deleted fact and reply.
status: resolved (2026-12-06, dw-ident, with DW-41 and DW-21: a delete reads the location's identity from the ledger (`Pipeline._retiring`, `DeleteView.with_identity`), so an r2-video delete sent from another directory carries the `published` fact's `artifact_id`, its `data.project` slug and the reply's `ordering_key` bucket. The validator needed no change (the fact's slug is the head's, so `_delete_artifact_shape` recomputes the same id). Tests `test_identity.py::test_an_r2_video_delete_from_another_directory_retires_the_id_that_was_published`, the create side `test_a_second_directory_publishing_an_r2_video_name_announces_the_same_artifact_id`)

### DW-41: A minio-share delete sent under a different project than the share's create carries a deleted fact and reply whose artifact_id differs from the published fact's.
origin: spec-deferred 356593121a39
location: services/artifact-service/artifact_service/contract.py:737
source_spec: `spec-5-3-delete-through-the-service.md`
severity: low
reason: The share ordering location is `minio-share|<token_sha>|<name>` (no slug), so the delete finds and removes the right share whatever project it names. But DeleteView.artifact_id is uuid5 of the wire location `minio-share|<slug>||<name>|<token_sha>`, which includes the slug. publish.py --delete takes the project from the current directory. This is the same pre-existing identity model as the r2-video item above (slug-free ordering location, slug-scoped artifact_id), on a second host. Settle it with the same one-rule choice for both hosts.
status: resolved (2026-12-06, dw-ident, with DW-40: the same rule for minio-share, including `absent` (a tombstoned head's id is the one retired), `superseded` (a late delete resend) and a share nothing published (the sender's own id). minio-projects and minio-private hold the slug in the location, so another project's delete is a different location and cannot cross. Tests `test_identity.py` (share delete from another project, already deleted, late resend, never-published, projects/private); parity and the vault projector see one id: `test_parity_reads_one_id_per_location_after_a_cross_slug_publish_and_delete`, `test_the_vault_projector_keeps_one_note_for_one_share_url_across_slugs`)

### DW-42: The writer inventory exits 0 while four registered read-only consumers still depend on root `delo`/`deloroot` or the shared R2 item, so a PASS does not by itself mean root and the shared token can be
origin: spec-deferred 25cf4af9fa41
location: ops/live/artifact-writer-inventory.py (build_report), ops/live/artifact-writer-inventory.json
source_spec: `spec-5-4-scoped-credentials-and-inventory.md`
severity: medium
reason: build_report fails only on unclassified hits or open entries (ops/live/artifact-writer-inventory.py). The registry marks client-backfill (alias deloroot), waybill-audit (ARTIFACTS_MC_ALIAS default delo), holocene-artifacts-api (mc ls with delo plus the SHARED R2 item) and parity-and-proofs (artifact-parity.py default delo) as read-only, each with a non-empty `needs`. Story 5.5 removes root from agents and revokes the shared token; if it gates only on exit 0, these four readers fail with AccessDenied or an unresolvable credential. Settle it in 5.5's lock design: either migrate the four to `artifacts`/`artifacts-video`/the reader item first, or add a strict mode that fails while any hit entry still has a `needs`.
status: resolved (epic 5 gate: `artifact-writer-inventory.py --strict` is the lock gate and exits 0 now; the registry also lists the parity and live-gate tests as classified proofs, and a self-scan test fails when any file of this checkout hits a pattern unclassified)

### DW-43: tiny-chungus alias sweep: its mc config was never read; the rest of the MinIO writer residue is closed.
origin: spec-deferred e1936e0c48f1 (rewritten at the epic 5 gate)
location: _bmad-output/implementation-artifacts/spec-5-5-before/mc-admin-user-list.json, delorenj-svcaccts.jsonl
source_spec: `spec-5-5-lock-writes-retire-legacy.md`
severity: low
reason: The ship-board half is closed: ship-board-rw (story 5.4, 5fa8533) grants only s3:PutObject on projects/33god/a88a63b1-.../g33-ship-board/*, exactly what its one writer (33god-platform/aperture/scripts/update-ship-board.sh) puts there; ops/live/evidence/artifact-service-5-4/scoped-credentials-proof-local-20261205-111022.json and artifact-service-5-5/lock-proof-local-verify1.json refuse a put outside the prefix and any delete, and artifact-parity.py ignores exactly that prefix. Moving it onto the command path is not possible (the service cannot produce its legacy layout) and not needed. What is left is the alias sweep on tiny-chungus, offline since about 2026-12-01 (`tailscale status`, ssh times out). When it is back: `python3 ops/live/artifact-lock-proof.py --ssh tiny-chungus --skip-service-writes`, then rebind any root or shared alias it lists to agent-general / artifact-agent.
status: open

### DW-44: The lock proof does not verify that the shared Cloudflare purge token 81fc35db is disabled; step R only checks that the R2 S3 keys are refused.
origin: spec-deferred 7e701db41037
location: ops/live/artifact-lock-proof.py step_shared_r2
source_spec: `spec-5-5-lock-writes-retire-legacy.md`
severity: medium
reason: The cutover record says both shared tokens were disabled, but no automated check reads token 81fc35db's status back. Settle it with a GET /user/tokens/81fc35db... (or a purge attempt with that token) inside artifact-lock-proof.py.
status: resolved (epic 5 gate: `artifact-lock-proof.py` step T reads both shared Cloudflare tokens (e245dca1, 81fc35db) back and fails unless each is disabled)

### DW-45: artifact-service-share-proof.py's POLICIES lists three service policies, but the service user has four (artifact-service-private-rw was added by the private-sink story), so the S check fails.
origin: spec-deferred de5813eae3f2
location: ops/live/artifact-service-share-proof.py:72
source_spec: `spec-5-5-lock-writes-retire-legacy.md`
severity: low
reason: Rerun at review: 113/114, "FAIL S: exactly the three committed policies are attached" with attached = private-rw, projects-rw, share-rw, staging-ro. private-rw was already attached in the before state, so this predates 5.5. Fix by adding the private policy to POLICIES (and its committed-file comparison) or by checking a superset.
status: resolved (epic 5 gate: POLICIES in `artifact-service-share-proof.py` is the four policies and the check text says four)

### DW-46: Unreadable `deferred:` items in spec-5-6-parity-and-live-status.md
origin: spec-deferred-malformed 7a9de2b1700f
location: n/a
source_spec: `spec-5-6-parity-and-live-status.md`
severity: low
reason: The dev session recorded deferred findings the orchestrator could not parse, so they were NOT filed as entries: item 1: not a mapping (got str); item 2: not a mapping (got str); item 3: not a mapping (got str); item 4: not a mapping (got str). Read `spec-5-6-parity-and-live-status.md`'s frontmatter and re-file them by hand.
status: resolved (epic 5 gate: the four items are re-filed as DW-48 to DW-51; the oversized note stays in the spec)

### DW-47: The ops/live test suites (artifact-parity, live-gate) and the promtool rule test run in no mise task or CI step.
origin: spec-deferred fa77a150dde6
location: mise.toml, .github/workflows/ci.yml, ops/live/
source_spec: `spec-5-6-parity-and-live-status.md`
severity: medium
reason: mise.toml unittest discover entries cover only agent-hooks and cli/tests; .github/workflows/ci.yml has no ops/live step; spec-2-4 already records the same gap for ops/live. The unattended live gate (flip plus push) and the streak it reads are therefore guarded only by hand-run tests. Pre-existing for the whole ops/live tree; the fix is repo-wide wiring (a smoketest:live-ops task chained into smoketest:ops or CI, plus an automated promtool run).
status: resolved (gates group, 2026-12-05: (a) ops/live is covered by the DW-19 `test:live-ops` discover; also run on push by ci.yml job ops-gate-tests and chained into smoketest:ops via test:ops-gates (rep-gates); (b) delorenj/monitoring (private) gained scripts/test-rules.sh / `mise run test:rules`: promtool check config plus test rules over every prometheus/tests/*.yml from the pinned prom/prometheus:v3.16.0 image (live is 3.16.0), workflow rules.yml on repo runner delonet-moni-r1 (online), tests/test_rules_gate.py. All four rule suites SUCCESS)

### DW-48: Parity audit coverage keys on max(ledger.updated_at) with no write-kind column, so a later non-write ledger transition can mask a direct rewrite and ledger pruning would cause false direct_write misses.
origin: spec-deferred (spec-5-6 frontmatter item 2, re-filed at the epic 5 gate)
location: ops/live/artifact-parity.py (leg_published coverage)
source_spec: `spec-5-6-parity-and-live-status.md`
severity: low
reason: A direct rewrite needs a write path that no longer exists since 5.5 (the lock refuses it), so the mask needs a refused write plus a later ledger touch. The fix needs a ledger column the service does not carry, which is a schema change for a case the lock already closes. Revisit if the ledger gains pruning.
status: resolved (f61efcf, 2026-12-05: read_service_locations ignores duplicate/superseded/rejected/absent ledger rows when taking the newest time per artifact_id; failed stays. No schema change: ledger.state already tells writes from non-writes, so the 'needs a ledger column' reason was wrong. Tests in test_artifact_parity.py; live read-only run unchanged at 23 expected, 0 missing)

### DW-49: No soak stall signal: nothing alerts when the zero streak stays at 0 for N days.
origin: spec-deferred (spec-5-6 frontmatter item 3, re-filed at the epic 5 gate)
location: ops/live/artifact-parity.py, monitoring alert rules
source_spec: `spec-5-6-parity-and-live-status.md`
severity: medium
reason: The ArtifactParityStale alert fires when the reconciler stops running, not when it runs clean-of-progress. Until the hook leg's unpaired calls (DW-50) are settled the streak cannot reach 7, and the stall would be silent. Add a Prometheus rule on artifact_parity_zero_streak_days that pages when it is 0 for 3 days after the first run.
status: resolved (DW group ops. monitoring e13c3f1: alert `ArtifactParitySoakStalled` in prometheus/rules/artifact-parity.yml, expr `max_over_time(artifact_parity_zero_streak_days[3d]) == 0 and present_over_time(artifact_parity_zero_streak_days[1h] offset 71h)`, for 15m, severity warning, with five promtool cases in prometheus/tests/artifact_parity_test.yml (fires after 3 days at 0; silent when younger, when it reached 1, when absent). The series first appeared 2026-12-05 16:59Z, so it can fire from about 2026-12-08 unless DW-55 brings the hook leg to zero first)

### DW-50: The hook leg counts about 5 to 7 genuinely unpaired tool calls per day (a rejected edit, a crashed agent) that no write ever follows, so the 7 day streak cannot reach zero without an owner decision.
origin: epic 5 gate
location: ops/live/artifact-parity.py (leg_hook)
source_spec: `spec-5-6-parity-and-live-status.md`
severity: medium
reason: The query is now set based and runs in about 2 s (the old one timed out), so the count is real: tool.requested events for a write command with no tool.completed and no artifact. Options are a tolerance (a few per day, named in the live-gate config), an exemption list of tool_call_ids a person reviewed, or a longer pairing window. This changes what counts as parity, so it is the owner's call; the leg keeps reporting the misses meanwhile.
status: resolved 2026-12-05 (owner decision, implemented in artifact-parity.py `leg_hook` + `leg_clean`; proof rule replaced at the DW-50 review the same day)
resolution: Owner decision (Jarad, 2026-12-05). (A) A provably abandoned unpaired call is not a miss. The proof is the CLI's own record of how the call ended, read only: the claude transcript (`~/.claude/projects/*/<invocation_id>.jsonl` and `<invocation_id>/subagents/**`) or the hermes profile `state.db` (`messages`, role tool, by tool_call_id). A result recorded as an error (user rejected, interrupted, a PreToolUse hook deny, a failed patch) wrote nothing, so it is abandoned (detail.abandoned_count, capped detail.abandoned sample with the reason). A result that ran, no result, no record on this host, a remote host field or a CLI without a reader (codex) stays a miss with a reason. The first implementation used the file system (absent file with parent present, or an mtime older than the request minus 2 s); the review showed that is not proof: 213 of 1494 landed, paired writes in 24 h (14%) would have been classed abandoned (files later deleted or renamed: *.tmp atomic writes, /tmp scratch, removed scripts), and the request time trails the real write by up to 13 s (hook-hub publishes after a per-session lock and a slot queue), so two content-verified landed Writes passed the old-mtime arm. The record rule classes 0 of 1522 landed writes abandoned and 60 of 60 failed hermes calls abandoned on the same 24 h. (B) The remaining misses stay listed and counted in `missing`, but the leg is tolerated (leg.tolerated) while EVERY CLI is within floor(--hook-unpaired-budget * that CLI's write requests), default rate 0.002, and a CLI none of whose calls paired is never tolerated (a leg-wide budget let a small CLI with total loss hide under claude and hermes). One helper `leg_clean` drives report ok, the zero streak, the alerts, the reset alert and the exit code. Raw `artifact_parity_missing` is unchanged; `artifact_parity_leg_tolerated{leg}` is new. Pairing is on tool_call_id AND invocation_id. Hermes calls nested in execute_code before the DW-56 deploy cutoff are out of the leg (DW-56). A tolerated leg that crosses its budget alerts once per episode and respects the 12 h rate limit unless its new misses alone exceed the budget (a systemic jump).
evidence: Live read-only run 2026-12-05 after the review fix (`--legs hook --no-state --no-metrics`): expected 1579 (hermes 960, claude 619), 6 missing, 0 abandoned, 3 nested excluded, allowed 1 + 1, tolerated false. The DW-50 diagnosis ("denied or interrupted, then retried") was wrong for every one of them: all six are landed writes whose completed event was lost in transit. Claude toolu_01AEw4DbeTcAGDoqvyDc61CF (SessionFocusClient.kt), toolu_01QCKQhVwpHWv2hJ7GjudFab and toolu_01RckcoNhVwbMFwo2GugKw4X have a successful tool_result and a successful PostToolUse hook in their transcripts; hermes chatcmpl-tool-9bdb7ec5e383da89, call_ec9bd8dc2d7d4001bac3627c690fba99 and call_aa256560a7f141eea1b40ea803290c84 have `{"success": true, "diff": ...}` in state.db. The other three of the original nine are DW-56. So the residue is hook-hub publish loss (DW-55), roughly 0.4% of write calls, not abandonment.
follow-up: With the residue understood as real lost completions, the rate budget tolerates real lost events, not denied calls. The owner's knobs are the rate, an absolute cap per CLI (not added), or fixing DW-55 so the residue goes to zero. The codex arm has no reader: no codex apply_patch event has reached the bus in the last 10 days (codex sends only bash and webrun), so there is no recorded shape to build on; a codex call stays a miss until one exists.

### DW-51: Sidecar attribution holds from the bmad-loop clone: tooling is in place, the live dismissal has to run once from the shared checkout.
origin: spec-deferred (spec-5-6 frontmatter item 3, re-filed at the epic 5 gate)
location: services/artifact-sidecar/main.py (--hold-dismiss-workdir), ops/bmad-loop-landed.sh
source_spec: `spec-5-6-parity-and-live-status.md`
severity: medium
reason: The sidecar leg read 31 holds, all captured from /home/delorenj/code/bloodbank-loop. `main.py --hold-dismiss-workdir DIR --apply` dismisses them and the landing hook now runs it after every landing, so new loop captures do not accumulate. The first dismissal runs from the shared checkout once this code lands there.
status: resolved (stale, gates group, 2026-12-05: the dismissal already ran: last-report.json sidecar leg at the 20:07 run reads status ok, unresolved_holds 0, captures_without_command 0; every artifact_hold_oldest_age_seconds{stage=sidecar_*} is 0; `main.py --hold-dismiss-workdir /home/delorenj/code/bloodbank-loop --dry-run` from the shared checkout matches 0; ops/bmad-loop-landed.sh runs it with --apply after every landing)

### DW-52: Install drift for the sidecar unit and no automatic unit-header refresh.
origin: epic 5 gate
location: ops/systemd/artifact-sidecar/, ~/.config/systemd/user/bloodbank-artifact-sidecar.service
source_spec: `spec-5-5-lock-writes-retire-legacy.md`
severity: low
reason: The installed artifact-service and vault-projector units were refreshed from the repo at the gate (comment-only differences). The sidecar unit was not touched: restarting it is a separate change and redeploy-landed.py restarts on code, not on unit text, so a unit comment drifts until someone copies it. Add a unit-text compare to redeploy-landed.py's dry run.
status: resolved (gates group, 2026-12-05: redeploy-landed.py compares every unit that has a repo template (installed name = template name or bloodbank-<name>) with the installed text after undoing per-machine rendering (%h, checkout root, interpreter) and prints an advisory `drift:` line, directive differences first, then comment-only; it never restarts or fails. The installed sidecar unit reads as comment-only drift (30 lines); refresh it with `python3 ops/systemd/render-install.py --install --force` from the shared checkout plus daemon-reload after this lands, no restart needed)

### DW-53: spec-5-5-before/ROLLBACK.md is written but has never been exercised.
origin: epic 5 gate
location: _bmad-output/implementation-artifacts/spec-5-5-before/ROLLBACK.md
source_spec: `spec-5-5-lock-writes-retire-legacy.md`
severity: low
reason: Running it would re-open the root and shared-token paths the lock closed, and the two shared Cloudflare tokens are disabled, not deleted (a rollback is re-enabling them). The path in step 5 was corrected at the gate. A dry rehearsal against a scratch bucket is the only safe exercise and has no owner yet.
status: resolved (DW group ops. 8b67d5b: ops/live/artifact-rollback-rehearsal.sh runs ROLLBACK.md steps 1-6 verbatim against a throwaway MinIO container seeded from spec-5-5-before (stubbed mc/op/docker/ssh/curl; never touches live MinIO, R2, ~/.mc or the Cloudflare API), asserts the lock, the restore and the re-lock, 32/32 checks; evidence ops/live/evidence/artifact-service-5-5/rollback-rehearsal-*.txt. The first run found a real defect: step 6's `git revert` of eb18acf cannot apply (later commits edited the same files); ROLLBACK.md now carries the order preface and a client-only `git revert --no-commit -X theirs f5ce68d 26fddff` step, and says this repo needs no code revert. 96de55e classifies the script in the writer inventory)

### DW-54: The writer inventory keeps cosmetic "gone" entries for files and consumers that no longer exist.
origin: epic 5 gate
location: ops/live/artifact-writer-inventory.json
source_spec: `spec-5-4-scoped-credentials-and-inventory.md`
severity: low
reason: The entries read gone in the report and do not fail the strict gate; they document what was migrated away. Prune them once the soak has passed.
status: open (DW group ops, kept: the gone entries document what was migrated away and do not fail the strict gate; prune after the soak passes, the zero streak is still 0)

### DW-55: hook-hub drops about 0.4% of write-tool completed events (the real hook leg residue).
origin: DW-50 review (artifact parity)
location: services/hook-hub/hub.py (spawn_async, bloodbank-publisher)
source_spec: `spec-5-6-parity-and-live-status.md`
severity: medium
reason: Six landed writes in 24 h (3 claude, 3 hermes) have a requested event and no completed event although the tool ran and, for claude, its PostToolUse hook exited 0. For toolu_01AEw4DbeTcAGDoqvyDc61CF the hub's PostToolUse invocation 5af47aa2-ec1a-522f-b3b9-06e363b65f1d (2026-12-05 17:17:52Z) shows bloodbank-publisher `selected` and then never `started` in its hook.updated timeline, while hindsight-retain and code-review-graph-update ran. The publisher runs under a per-session lock and a publish slot queue, and the envelope time is taken at publish, which also explains a 10 to 14 s lag between a write and its requested event. The hub journal had no entry for that minute. Find why a selected publisher task never starts (cancelled by a drain, a dependency gather, a lost task) and make it either publish or record a failure.
status: resolved 2026-12-05 (hook-hub 6b1ad32, live 20:10:28Z); narrowed residue below
root_cause: The receipt journal opened and closed a SQLite connection per call from up to 32 executor threads. The last close checkpoints the WAL (about 25 MB, into the 400 MB database file) under an exclusive lock (~10 ms per call, ~1 ms on a kept connection), and the threads raced SQLite's unfair busy poll, so under hook bursts (peak 165 writes/s) a write waited past its 2 s timeout and raised `database is locked`. In `spawn_async.guarded`, a failed `update(started)` was caught and logged as one line in `~/.local/state/33god/hook-hub/hub.log` (not journald), and the handler never ran: the publisher stayed `selected` (invocation 5af47aa2, 17:17:52Z). A failed `claim` or `select` failed the whole dispatch (381 `dispatch:OperationalError` request failures on 2026-12-05). Before the fix, 2 h of attribution: 55 of 93 unpaired calls were a publisher stuck `selected`, 12 a dispatch that died after its claim, 25 had no PostToolUse at all.
fix: services/hook-hub/receipts.py (one kept connection per thread, in-process write mutex, lock-free reads, one-transaction select_all, update creates a missing selection row, orphan/stale_work), services/hook-hub/hub.py (journal writes are best effort via record(): a refused write never skips the handler and always leaves a log line; a refused claim dispatches unjournaled; a 30 s reconciler rewrites unrecorded outcomes and records any selection with no live task as failed/hub_orphaned; `hub.accountability` counters in /v1/hooks/status), services/agent-hooks/core/{publisher,envelope}.py (envelope `time` is the hub's observed time of the hook via BB_HOOK_OBSERVED_AT, publisher only; malformed, future or older than 15 min falls back to publish time). Tests: services/hook-hub/tests/test_handler_accountability.py (10, all fail on the old code) and test_publisher_receipts.py (observed time).
evidence: Before (2 h to 2026-12-05 ~20:00Z): requested without a completed/failed event claude 76/2567 (3.0%), hermes 17/1761 (1.0%). After (hook-hub restarted 20:10:28Z, window 20:10:30Z to 20:34:00Z, 23.5 min, not the full 2 h): claude 1/358 (0.3%), hermes 1/491 (0.2%), both attributed `no_post_receipt` (no PostToolUse reached the hub, i.e. denied or interrupted tools, not a dropped handler); completed with no requested: claude 0, hermes 1. Hub accountability after the window: journal_failures 0, unjournaled 0, orphaned 0; no OperationalError or `receipt * lost` line in hub.log since the restart (last one 15:08:07 EST, before it).
open: (1) RESOLVED 2026-12-05 (see `restart:` below). (2) Publish queue tail lag (session lock plus 2 slots, p99 ~45 s) delays delivery; only the envelope `time` is corrected. (3) Accountability counters are local status only (not in the hook_observability schema); an unjournaled outcome is recorded only in the log. (4) The full 2 h post-deploy re-measure is due at 22:10Z: `~/.cache/dw55-bench/pairs.sh 2026-12-05T20:10:30Z 2026-12-05T22:10:00Z`.
restart: (open item 1, closed 2026-12-05) A hub restart is lossless. When the 2 s drain grace ends, the stopping hub writes every publisher still queued or running to ONE fsynced 0600 file in `publish-spool/` beside the receipt journal (services/hook-hub/publish_spool.py), marks their receipts `selected`/`spooled` instead of `interrupted`, and the next hub keeps them through `recover()`, replays each once in order and deletes the files when the last replay ends. Idempotent by event id (hardened 2026-12-05 after review: a replay of a STARTED publisher used to recount the turn and resend on the wire; now the session `replay_ledger` skips the steps already applied, `Nats-Msg-Id` rides the PUB, an alert carries the pinned id plus an `alert-sent` marker; tests/test_publish_replay_idempotent.py): every publisher run gets `BB_HOOK_EVENT_ID=uuid5(invocation_id)` (services/agent-hooks/core/publisher.py `pinned_event_id`), so a replay of a publisher that already reached the broker re-sends the same id and Candystore's `ON CONFLICT (id) DO NOTHING` keeps one row. A missing spool fails the row `spool_lost`, an unreadable file is quarantined `*.corrupt`, a write failure falls back to `interrupted`, behavioral handlers stay `interrupted` (not idempotent). TimeoutStopSec stays 5 s in the TRACKED unit (services/hook-hub/systemd/hook-hub.service, symlinked live, so no separate live edit): the spool write is one fsync, and a stop past ~3 s loses hooks to the bb-hook client's 3 s ping deadline. Tests: tests/test_publish_replay.py (in-process: restart mid-queue of 5, second restart mid-replay, behavioral handler, no space, spool lost, killed after spool) and tests/test_publish_replay_process.py (two real hubs on one activated socket, a fake broker reading the wire: 4 hooks, 4 event ids, the already-sent one twice under one id), both in the bmad-loop [verify] gate. Live: hook-hub restarted by ops/bmad-loop-landed.sh at 17:04:47 EST (pid 1075251), then once more at 17:05:06 on the new code (`shutdown drain finished; spooled 0 publishers for replay; interrupted 0 remaining tasks`); /v1/hooks/status accountability journal_failures 0, unjournaled 0, orphaned 0, outcomes_abandoned 0, publish_spool files 0; no interrupted publish in hub.log. Same landing fixed two defects that made this loss routine: ops/bmad-loop-epic.sh ran [verify] in a `while read` loop whose commands swallowed its stdin (8 of 12 ran, verify_rc=0; now ops/bmad-loop-verify.sh, every command on </dev/null, prints `verify ran N of M`, fails a partial gate), and ops/systemd/redeploy-landed.py only found `bloodbank-*` units so hook-hub never restarted after a landing (now every --user unit whose WorkingDirectory or ExecStart script is in the shared checkout or the clone, plus WATCH rows for what hook-hub imports from services/agent-hooks).
review: Reviewer (2026-12-05) found two defects, both real. (1) The before/after numbers compared a burst with a calm period: the 3.0% window is dominated by 17:40-18:20Z; the 1h50 before the fix (18:10-20:10Z) was already 9/1784 claude and 6/2226 hermes (~0.5%, ~0.3%), and the after window ran ~460 requests per 20 min against 650-880 in the burst. Live numbers therefore prove "no regression", not "fixed under load"; burst behaviour is proved by the 32-thread replay against a copy of the live 400 MB journal (old code: 1,615 `database is locked`; new: 0). The 22:10Z re-measure only counts if it includes a high-load interval, and `hub.accountability.journal.wait_p99_ms` is now the load-independent evidence. (2) Capacity: with synchronous=FULL the serialized writer measured 4.4 ms a commit, about 180 writes/s against the 165 writes/s peak, and the mutex queue was unbounded. Fixed: WAL synchronous=NORMAL (0.5 ms a commit, 32 threads 174 hooks/s on a live-journal copy against 27-55 for FULL), a 3 s bound on the mutex wait (`JournalBusy`, handled by the existing unjournaled/rewrite-later paths), and `hub.accountability.journal` write-pressure stats. Tests: test_handler_accountability.py (5 more). Residual risk: NORMAL can lose the last few commits on an OS crash or power loss (recover() fails unfinished work; the bus event of an affected hook may be missing).

### DW-56: Hermes tool calls nested in execute_code can never pair, and their ids collide.
origin: DW-50 review (artifact parity)
location: ~/.hermes/hermes-agent tools/code_execution_rpc.py + model_tools.py (suppress_post_tool_call_hook), services/agent-hooks/clients/hermes.py (_tool_call_id)
source_spec: `spec-5-6-parity-and-live-status.md`
severity: low
reason: A write_file or patch called from an execute_code script fires pre_tool_call with no tool_call_id and no api_request_id; its post_tool_call is suppressed because the RPC thread inherits the outer call's suppress_post_tool_call_hook context. The adapter then synthesizes sha1(session:tool:input)[:32], so two identical calls in one session share an id. In the 2 days to 2026-12-05 hermes had 27 such requested events (3 write_file, 7 terminal, 17 search_files) with 25 distinct ids and no completed event for any of them. The hook leg now excludes them (both markers required: a 32 hex id AND payload.extra.tool_call_id empty) and counts them in detail.nested_unpairable; the files they write are real artifacts the hook leg cannot see, like any write the script makes with plain Python. Fix in hermes: give nested calls a real id and emit their post_tool_call; then drop the exclusion.
resolution: Hermes a4a21828208 (delorenj/hermes-agent main): model_tools.enclosing_tool_call binds the running call in _execute_tool; an id-less handle_function_call beneath it (local CellAuthority cell or remote RPC thread, both via propagate_context_to_thread) takes `<outer id>#nested-<n>` (lock-guarded sequence), inherits api_request_id, and lifts suppress_post_tool_call_hook for itself only, so it fires its own post_tool_call and the outer call's post still fires once. Bloodbank adapter (clients/hermes.py) already preferred a native id; it now also stamps data.parent_tool_call_id for `#nested-<n>` and connector `#<position>` ids. artifact-parity.py: the exclusion is narrowed to rows older than HOOK_NESTED_CUTOFF (2026-12-05T20:45Z, gateway restarted on the fix at 20:44:03Z); newer nested calls are measured like any call and counted in detail.nested_measured. Tests: hermes tests/tools/test_code_execution_hook_identity.py (3 new), agent-hooks test_hermes_adapter.py (4 new), ops/live/test_artifact_parity.py (cutoff, measured, postgres shape).
evidence: Before (72 h to 2026-12-05): 27 nested requested events, 25 distinct ids, 0 completed; hook leg expected 1631, 6 missing, 3 nested_unpairable. Live after, hermes chat --yolo execute_code calling write_file x3 (two identical) at 20:51:26Z on the restarted gateway (pid 2444523): execute_code call_29b555f337544d638e23357551159169 requested + completed, write_file `call_29b555f337544d638e23357551159169#nested-1/2/3` each with requested AND completed (success) in Candystore under the same id, identical calls no longer collide. Before the restart the same script produced synthesized ids and no nested completed events (20:24Z, 20:31Z). Parity hook leg after: nested_cutoff 2026-12-05T20:45:00Z, nested_unpairable 9 (all pre-cutoff, includes the pre-restart proof runs).
left open: an id-less call with no enclosing call (the MCP bridge) still gets the collision-prone input-hash fallback; any still-old Hermes process emitting old-shape nested rows after the cutoff counts as a miss.
status: resolved

### DW-57: No staleness guard in the hermes-gateway durables, so BLOODBANK_COMMANDS.max_age cannot rise to 7d (AD-9).
origin: spec-1-3-bus-runtime-and-retention.md deferred item 1 (re-filed by hand from DW-6)
location: services/hermes-gateway/bloodbank_hermes_gateway/adapter.py (_refuse_if_expired; the recorded aperture vendor path was stale, the plugin is symlinked from this repo)
source_spec: `spec-1-3-bus-runtime-and-retention.md`
severity: low
resolution: One guard per consumer, each with its own bound and an `expired` answer in its own vocabulary (contract: docs/command-staleness.md, twin: streams.json retention_audit.staleness). Hermes (this repo): batch, interactive and feedback lanes refuse a command older than 24 h (`command_max_age_seconds`, per lane) with invocation.failed rejected_pre_start / command_expired, at fetch and again at admission; cancel exempt. Candybar 31c9c5d: executor 24 h for every trigger (`skipped reason=expired`), steward 24 h of its own, reaper no longer follows stream max_age. Infra f4b96c1: zellij-sentinel answers multiplexer.resumed noop `expired`. Pilot: harvest.start 24 h (`audio.harvest.failed` expired), publish exempt. Exempt with reasons: cancel, milkshake-mercury-hook, artifact-service (idempotent, producer-intent ordered), harvest.publish. milkshake-farm-invoice was already guarded (900 s). command-stream-report.py --strict now fails on an undeclared durable, a malformed declaration or max_age drift.
evidence: Tests: hermes-gateway 526 passed (10 new in tests/test_command_staleness.py), candybar 10 new (tests/test_executor_staleness.py, tests/test_steward_hardening.py), infra 5 new (tests/test_zellij_sentinel_staleness.py), pilot 4 new (233 harvest tests pass), ops/live 6 new (undeclared, malformed, drift), gate ops/bmad-loop-verify.sh ran 13 of 13 commands, 0 failed. Live 2026-12-06: guards made live first (candybar-executor, candybar-steward, pilot-harvest-worker, zellij-workspace restarted when idle; shared checkout ff-pulled to 9761e21; one hermes-gateway-restart, pid 2444523 -> 296698). `command-stream-report.py --strict` before the raise: 0 orphan/stranded, 11 declared, 0 undeclared, only finding max_age_drift (streams.json 7d vs live 86400 s). Raise via JetStream update: stream info BLOODBANK_COMMANDS max_age 86400 s -> 604800 s (604800000000000 ns), 106 msgs and 11 consumers unchanged, subjects bloodbank.cmd.> + bloodbank.rpy.>, workqueue; `--strict` after: rc 0, max_age_drift null (note compose/nats/init.sh only reconciles subjects for an existing stream, so a max_age change is applied by hand, as here). Expired-command proof: published agent.invocation.start (seq 650315, command_id a0226f65-0a2c-445e-b329-8cc54d3b7114, envelope time 3 days old) to the live gateway; it answered bloodbank.evt.agent.invocation.queued then bloodbank.evt.agent.invocation.failed error_code rejected_pre_start, error_message "Command expired before dispatch: ... no Hermes turn ran", and the message left the stream.
repair: review of 4ad83fc found 4 minor defects, all fixed. (1) `command-stream-report.py` staleness_audit now treats live max_age 0/absent as 0 (unbounded) and reports drift against streams.json, so a stream recreated unbounded no longer passes `--strict`. (2) a row that had already started past the bound is closed with COMMAND_EXPIRED_STARTED_MESSAGE (a turn began and may have partly run, not rerun) instead of claiming no turn ran. (3) stale `max_age 1d` text corrected in the artifact-service building.md rollback step, the unit template, docs/interactive-command-lane.md and docs/event-naming.md. (4) the hermes-gateway suite is now in the loop [verify] list, `mise run test:hermes-gateway` and a `hermes-gateway-tests` CI job, guarded by ops/test_gate_wiring.py; the candybar/pilot/infra guard suites live in their own repos and stay under those repos' gates.
left open: a command with a missing or unparseable envelope time is judged by action cost per consumer (refused by the sentinel and hermes lanes via their schema/time checks, run by pilot publish); no per-message TTL (needs NATS 2.11+).
status: resolved 2026-12-06

### DW-58: Live probe for deferred-work tickets (px deferred sync): this entry exists to prove a new ledger entry becomes a BB ticket and closes when marked done
origin: operator request 2026-12-07 (deferred work becomes tickets going forward), live proof of pilot fac75ee
location: n/a
severity: low
reason: Probe entry, not real work: it is committed open to prove the post-commit hook files a BB ticket, then marked done to prove the ticket closes.
status: done 2026-12-07 (probe verified: post-commit hook filed BB-81 from 24a6a97)

### DW-59: The statekit Redis (system redis-server on 127.0.0.1:6379) has no liveness alert; it was down 18 h with nobody told.
origin: I-17 activeSeat build, 2026-12-18 (found while loading the earshot_seat library)
location: services/agent-hooks/core/statekit.py consumers (asm, crank, earshot_seat); the monitoring stack's alert rules
severity: high
reason: The redis-server unit failed at 2026-12-17 17:55 EST with "Bad file format reading the append only file appendonly.aof.227.incr.aof", meaning a torn AOF tail. systemd gave up restarting it, and ASM, crank and every other statekit consumer ran without state for about 18 h. No alert fired. The fix was `redis-check-aof --fix` on the manifest, which truncated 1,884 bytes; a backup is at /var/lib/redis/appendonlydir.bak-20261218-aof-corrupt. After that came reset-failed and a start, and DBSIZE is 1841. The fix needed here: a Prometheus redis_up (or blackbox TCP 6379) alert routed like other paging alerts, plus a unit `OnFailure=` that runs `redis-check-aof --fix` once with `aof-load-truncated yes`. Check whether that setting is already on and why it didn't apply to an .incr file.
status: done 2027-01-01 (alert: MONI-12; repair: delorenj/infra 01a640f, `redis-aof-recover.service` is the OnFailure= of redis-server. `aof-load-truncated yes` was already on; it covers a file that ends too early, not one that ends in zeros)
