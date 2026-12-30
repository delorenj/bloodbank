# BB-33 execution — CHANGES REQUIRED; NOT merge-ready

Worktree `/home/delorenj/code/33GOD/bloodbank/.worktrees/fix-bb33-asm-identity-20261230`; branch `fix/bb33-asm-identity-20261230`; baseline `839f55c7bac8e20f51cc96783056891051c4bee4`; initial candidate `44845126a0db2453fc42de6e577574fbb7c79402`. Independent review requires changes; the follow-up source checkpoint is `162e8b1e474b5d87d83bf9b23f64dbdbedf8399d` and is not ready for re-review or landing.

## 2026-12-30 fail-closed follow-up — still not full r3 acceptance

Publisher now **always emits `session_incarnation=uncertified` and omits `turn_seq`/`submitted_at`**, including normal live owners. It no longer calls the binding ledger: this deliberately prevents false certification after an unobserved prompt, but does **not** deliver the r3 certified per-incarnation turn contract. Existing ledger rows remain on disk unchanged; their original outcomes are not replayed by the publisher. Do not describe this as the requested accounting repair or a merge-ready source candidate.

The unused ledger API has a configurable `BB_BINDING_LEDGER_CAPACITY` (default 100000 invocation records per harness); new records fail once full, without deleting replayable entries; existing invocation lookups remain immutable. Existing databases already above the limit are not shrunk. This is a count bound for future API inserts, not a general disk quota or complete replay-lifecycle integration.

`bb-hook` captures caller PID/start synchronously, and `PublishSpool` copies those fields, but neither field by itself attests request provenance or establishes prompt ordering at durable acceptance; a dead capture is not used as a current ASM process. Test exercises real `agent_process`, an on-disk `PublishSpool` round-trip, an owned process exit, simulated PID reuse and publisher, not the whole socket/hub restart. Hermes `pre_llm_call` can run multiple times; the current fail-closed publisher does not certify any turns, including when a native turn ID is present. A proven per-submit producer boundary and durable ordering remain required to meet r3.

Checks from the worktree: `uv run --no-project --with pytest --with jsonschema python -m pytest services/agent-hooks/tests/test_binding_turns.py services/hook-hub/tests/test_dependencies.py -q` exit 0, 16 passed; `python3 -m unittest discover -s services/agent-hooks/tests -p test_asm.py` exit 0, 94 passed, disposable Redis port 36007 with namespace audit and child teardown; `mise run validate:schemas && mise run smoketest:schema-contract-consistency && mise run hooks:check && git diff --check` exit 0 (260 schemas, 8 tests, 248 consistency passes, hooks synchronized). Reviewer probe exit 0 reports all four post-exit and both lock-gap events as uncertified with no sequence; this verifies safe suppression, not delivery of certified turns.

## Independent-review repair checkpoint (2026-12-30)

**Not ready for re-review or landing.** Independent findings 1, 3 and 5 remain unresolved: a missed SQLite accounting operation can be followed by a falsely certified count; first delivery after owner exit loses the captured incarnation and order; and the SQLite invocation ledger is unbounded. Receipt pruning (`receipts.py:740–747`) protects held and pending work; spool files can persist across restarts without a fixed time horizon, so its 30-day receipt default is not a safe unconditional replay-ledger TTL. No acceptance claim is made for producer capture or Hermes per-submit semantics. Host-dependent CLI test remains unchanged; the earlier failure has not been reproduced on base.

Source checkpoint `162e8b1e474b5d87d83bf9b23f64dbdbedf8399d` adds session-end retirement for matching live process/profile rows without claiming process death, refuses stale end against a different current session, escapes reserved SID digest prefixes, and adds positive ASM regression tests and the binding pytest gate in CI. True SID scopes still reap. The owner row remains live with state `unknown`, empty SID/correlation; review whether this matches the consumer contract.

Actual checks, cwd worktree above:
- `python3 -m unittest discover -s services/agent-hooks/tests -p test_asm.py`: exit 0, 94 passed; owned Redis port 56003, isolated namespace audit passed and child reaped.
- `uv run --no-project --with pytest python -m pytest services/agent-hooks/tests/test_binding_turns.py -q`: exit 0, 4 passed.
- `python3 /home/delorenj/.hermes/profiles/bloodbank-pm/cache/scratch/bb33-review-probe.py`: exit 0; still demonstrates `LOCK_GAP [(None, 'uncertified'), (1, '10:100')]` and post-exit first delivery as `(1, 'uncertified')`. Session end shows `unknown`, blank identity; hash collision is false. This is a defect probe, not a positive accounting regression.
- `git diff --check 839f55c7bac8e20f51cc96783056891051c4bee4 HEAD`: exit 0; source checkpoint pushed. No live Redis, board, restarts or schedules.

## Previous evidence

1. Hub forwards caller PID, captured process/starttime and CLI hints; hints must agree with actual caller ancestry, and a rejected captured incarnation does not fall back to a potentially recycled caller. Direct hooks walk their own ancestry. Tests include stale same-CLI PID and reused PID. A missing/unverifiable caller degrades to SID/unobservable; not a claim that every harness exposes an owner.
2/7. Native SID and correlation are included in hook metadata and preserved by Lua when discovery supplies empty values. Long native SID is kept intact in metadata; long SID scope keys are hashed. Isolated convergence and metadata tests cover this.
3. Isolated hook+discovery Claude attention regression shows a single process-incarnation row retains `awaiting_human` and native identity. No live acceptance claim.
4. Sweeper no longer assumes per-profile gateway units. A discovered profile-specific process can keep a Hermes profile warm; missing profile observation and stopped shared gateway do not falsely prove individual exit. Shared router without profile is not seeded as an agent. Individual in-router profile liveness is unobservable without an individual process/hook; TTL and explicit native signals remain distinct from proof of exit. No live restart used.
5. `services/agent-hooks/asm_ghost_inventory.py` requires explicit Redis URL and is dry-run only: SCAN then exact five named scopes, their hash/stream/lane, exact live member, and pane pointer. No apply capability, no live inventory/cleanup was executed. Parent/reviewer must revalidate actual ghosts and assess a separately reviewed exact mutation procedure with before/after evidence.
6. ASM suite uses BB-32 disposable loopback Redis only, random non-6379 port, unique prefix, connection/dispatch guard, namespace audit and reaped owned child.
8. Exact supported native terminal names reap SID-keyed rows; interactive Stop maps to turn quiescence. Isolated test exercises Claude, Codex, Copilot, Gemini, Hermes and OpenCode terminal names. Profile/process scopes remain subject to their respective liveness rules. Fresh Waybill and deployed native-hook behavior remain unverified.

r3 5.1–5.2: four existing session/turn schemas declare optional harness/native_session_id/session_incarnation/turn_seq/submitted_at. Publisher emits native fields; process scopes are `<pid>:<starttime>`, Hermes shared-router identity is `uncertified`. Transactional SQLite binding accounting serializes increments and stores pinned event outcomes so replay, including replay after another event and owner becoming unobservable, retains original sequence and submit time. A real publisher-path test verifies sequence 1, 2, 1 on replay and long native SID. `pre_llm_call` is existing Hermes prompt-submit SSOT binding. Accounting failures degrade to uncertified/no sequence; direct invocations without a pinned event ID do not have replay deduplication. SQLite invocation records currently have no retention mechanism: review storage-growth/retention and long-lived processes before deployment.

## Actual checks (cwd worktree above)

- `python3 -m unittest discover -s services/agent-hooks/tests -p test_asm.py` exit 0: 91 tests; disposable Redis port 38867; namespace audit passed; child reaped. This run preceded only the final commit, no source edits followed.
- `uv run --no-project --with pytest --with jsonschema python -m pytest services/agent-hooks/tests/test_binding_turns.py services/hook-hub/tests/test_dependencies.py -q` exit 0: 12 passed.
- `uv run --no-project --with pytest --with jsonschema python -m pytest services/agent-hooks/tests/test_hub_migration.py services/agent-hooks/tests/test_binding_turns.py services/hook-hub/tests/test_dependencies.py -q -k 'not test_cli_discovery_works_with_user_service_path'` exit 0: 54 passed, 1 deselected, 8 subtests. Full earlier run exit 1: CLI discovery fixture expected its fake mise Copilot but host `/usr/bin/copilot` was selected; 49 passed, 1 skipped. This host-dependent failure was not changed in BB-33.
- `mise run validate:schemas` exit 0: 260 schemas and 8 tests. `mise run smoketest:schema-contract-consistency` exit 0: 248 pass, 0 fail. `mise run hooks:check` exit 0. `git diff --check` exit 0.
- `git push origin HEAD:refs/heads/fix/bb33-asm-identity-20261230` exit 0.

## Live and review gates

No live Redis writes/cleanup, board writes, service restarts, or schedule changes. No main landing. Parent must arrange independent source review, fresh Waybill recording and live verification; cleanup remains explicitly deferred. Review should probe delayed first delivery after process exit, replay/ledger durability and storage growth, shared-router profile identity, and exact inventory against live state before considering any mutation.
