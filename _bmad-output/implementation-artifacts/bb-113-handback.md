# BB-113 handback — accepted source, no live deployment

Pillar `belsky-doctrine`: native workspace attribution is shared for supported hooks; project identity remains PJangler-owned.

## Candidate

- Worktree: `/home/delorenj/code/33GOD/bloodbank/.worktrees/fix-bb113-verified-hook-project`; branch `fix-bb113-verified-hook-project`.
- Prior candidate `8a539c6ef1ddf38df3acde96d3d9027e10f315e1` was independently rejected. The repair follows that commit; resolve the exact final SHA with `git rev-parse HEAD`.
- `git pull --no-rebase origin main`: exit 0, already integrated `ddefff739fed229ef70b9b104399c8ffbc57a8fb`.
- Scope extension explicitly authorized: `ops/smoketest/smoketest-agent-hooks-ssot.sh` supplies a valid service attribution to its synthetic envelope fixture, without weakening validator or assertions.

## Repair and limitations

- Attribution overload transactions handle one receipt per transaction. Native journal lock acquisition is bounded at 25 ms; active writes are not abandoned. The existing reconciler revisits durable unresolved normal/overload pins in bounded batches after their workers finish, without retaining payloads or introducing a scheduler. Three-state carrier and old outbox bytes remain unchanged.
- Important fail-open limitation for independent review: when a native claim times out under a held journal lock, the handler runs **unjournaled**, following the existing journal-failure policy. The code checks the committed journal for existing claims and serializes same-id calls in process; a bounded 512-entry response cache suppresses same-process repeats of an unjournaled invocation. A crash or cache eviction before redelivery cannot provide durable deduplication for an unjournaled invocation. This tradeoff is not equivalent to a successful durable claim and may require a different owner-level design if strictly unacceptable.
- Fixture coverage: all eight allowed native-client adapters via synthetic client-to-hub payloads; actual Git linked worktree through the hub; real Unix-socket hub with `_observe` held within the actual fallback transaction; four injected failures in each pin mode followed by existing reconciler recovery. No installed client or deployed service was tested.

## Executed gates

- `PYTHONNOUSERSITE=1 "$TMPDIR/bb113-venv/bin/python" -m pytest services/hook-hub/tests/test_referenced_workspace.py services/hook-hub/tests/test_observations.py services/agent-hooks/tests/test_attribution.py -q --basetemp="$TMPDIR/b113-focused3"`: exit 0, 48 passed.
- `PYTHONNOUSERSITE=1 MISE_DISABLE_TOOLS=python PATH="$TMPDIR/bb113-venv/bin:$PATH" PYTEST_ADDOPTS="--basetemp=$TMPDIR/b113-hub3" mise run hub:test`: exit 0, 44 passed and two subtests after dedup guard.
- `PYTHONNOUSERSITE=1 "$TMPDIR/bb113-venv/bin/python" -m pytest services/hook-hub/tests/test_receipts.py services/hook-hub/tests/test_publisher_receipts.py services/hook-hub/tests/test_bb39_matrix.py -q --basetemp="$TMPDIR/b113-extra"`: exit 0, 77 passed.
- `PYTHONNOUSERSITE=1 MISE_DISABLE_TOOLS=python PATH="$TMPDIR/bb113-venv/bin:$PATH" mise run smoketest:schemas`: exit 0; 263 schemas, 250 consistency checks, 476 artifact tests, 76 binding checks.
- Prior review probes on `8a539c6`: actual fallback lock delayed reply 0.816 s; four transient fallback failures stranded a pending row. These are historical defect observations, not acceptance.

- Independent SPEC and QUALITY rejected `041d2ad350e7a926129c13b04e2a80ca845a3053` for duplicate-budget and claim/reconciler races. This subsequent repair publishes a per-ID pending future before admission and fences normal attribution before the journal claim is offloaded; cancellation keeps the fence until the thread-backed claim finishes. Concurrent duplicate receipt accounting stays within each duplicate's remaining budget.
- The private real-socket regression holds a committed claim at its await boundary through the actual reconciler and verifies both workspace `demo` and envelope `bound-project/project`; another runs a 1.5s handler and verifies a 100ms duplicate returns empty without a second execution.
- `PYTHONNOUSERSITE=1 "$TMPDIR/bb113-venv/bin/python" -m pytest services/hook-hub/tests/test_referenced_workspace.py services/hook-hub/tests/test_observations.py services/agent-hooks/tests/test_attribution.py services/hook-hub/tests/test_receipts.py services/hook-hub/tests/test_publisher_receipts.py services/hook-hub/tests/test_bb39_matrix.py -q --basetemp="$TMPDIR/b113-final-all2"`: exit 0, 127 passed.
- `PYTHONNOUSERSITE=1 MISE_DISABLE_TOOLS=python PATH="$TMPDIR/bb113-venv/bin:$PATH" PYTEST_ADDOPTS="--basetemp=$TMPDIR/b113-final-hub2" mise run hub:test`: exit 0, 46 passed, 2 subtests.
- `PYTHONNOUSERSITE=1 MISE_DISABLE_TOOLS=python PATH="$TMPDIR/bb113-venv/bin:$PATH" mise run smoketest:schemas`: exit 0; 263 schemas, 250 consistency checks, 476 artifact tests, 76 binding checks. Full log: `/home/delorenj/.hermes/profiles/bloodbank-pm/cache/terminal-output/out-1798789911-4007140-c3e0.log`.
- An intermediate receipt run failed duplicate accounting (1 failed, 76 passed); the current repair adds accounting and the 127-test rerun above passes.

## Final narrow correction after 8cc2b36 review

SPEC passed `8cc2b36af563685b6c59ef82f4d24f84b4e40f83`; QUALITY rejected its one-task-per-duplicate accounting backlog. This candidate coalesces a count and shared completion future per invocation, with one flusher for the hub. The existing reconciler retries failed batches; bounded shutdown gives a final attempt and warns if counts cannot be recorded. No native payload is stored in these counters. The count and per-batch event are committed atomically; aggregate counts waiting for a write remain memory-only and are not crash durable.

A private real-socket test sends 100 short-budget duplicates while a handler is running, holds then fails the one accounting write, drains and asserts 100 durable duplicates, one handler execution and one flusher. A cancellation regression holds the committed claim and verifies accounting waits for the admission fence. `mise.toml` adds these tests to `hub:test`.

- `PYTHONNOUSERSITE=1 "$TMPDIR/bb113-venv/bin/python" -m pytest services/hook-hub/tests/test_duplicate_coalescing.py services/hook-hub/tests/test_referenced_workspace.py services/hook-hub/tests/test_observations.py services/agent-hooks/tests/test_attribution.py services/hook-hub/tests/test_receipts.py services/hook-hub/tests/test_publisher_receipts.py services/hook-hub/tests/test_bb39_matrix.py -q --basetemp="$TMPDIR/b113-coalesce-final-focused"`: exit 0, 129 passed.
- `PYTHONNOUSERSITE=1 MISE_DISABLE_TOOLS=python PATH="$TMPDIR/bb113-venv/bin:$PATH" PYTEST_ADDOPTS="--basetemp=$TMPDIR/b113-coalesce-final-hub" mise run hub:test`: exit 0, 48 passed, 2 subtests.
- Schema gate was not repeated for this accounting-only change; the full gate passed on `8cc2b36` above. An initial new-test collection failed due to a missing local import path; fixed before these final runs.

## Bounded distinct-invocation correction after 53926b7 review

SPEC passed `53926b704d0340f2955af09cac15b89575636bd3`; QUALITY rejected its unbounded aggregate IDs and retry amplification. This correction caps aggregates at 512 distinct IDs; already-admitted IDs continue to coalesce. Overflow drops duplicate-accounting increments, never evicts retained facts, increments the status accountability metric `duplicate_accounting_dropped`, and emits rate-limited warnings. On the first journal failure the single flusher stops and defers retries for at least the existing reconciler interval; a bounded shutdown can make one final attempt. Counts remain best-effort, memory-only until committed: they are not a durable accounting guarantee.

The real-socket regression sets the cap to two, injects persistent accounting failure over four distinct invocations, checks deadlines, one flusher, exact retained and dropped counts, bounded failed attempts, and successful recovery after the actual retry interval. Existing 100-duplicate, cancellation and shutdown tests remain in the hub gate.

- `PYTHONNOUSERSITE=1 "$TMPDIR/bb113-venv/bin/python" -m pytest services/hook-hub/tests/test_duplicate_coalescing.py services/hook-hub/tests/test_referenced_workspace.py services/hook-hub/tests/test_observations.py services/agent-hooks/tests/test_attribution.py services/hook-hub/tests/test_receipts.py services/hook-hub/tests/test_publisher_receipts.py services/hook-hub/tests/test_bb39_matrix.py -q --basetemp="$TMPDIR/b113-cap-final-focused"`: exit 0, 130 passed.
- `PYTHONNOUSERSITE=1 MISE_DISABLE_TOOLS=python PATH="$TMPDIR/bb113-venv/bin:$PATH" PYTEST_ADDOPTS="--basetemp=$TMPDIR/b113-cap-final-hub" mise run hub:test`: exit 0, 49 passed, 2 subtests.

## Source delivery and remaining scope

Exact source `a488832164225afc233e2fbbffd9ab7a7a46ef96` passed independent SPEC and narrow QUALITY reviews; see `bb-113-review.md`. It was merged without source edits in integration commit `a1a3f3add649a10a99a6e19181d4b53f4740898f`, with prior main `ddefff739fed229ef70b9b104399c8ffbc57a8fb` as first parent. In that integration tree, `mise run hub:test` passed 49 tests and 2 subtests; seven focused suites passed 130 tests; the unchanged `mise run smoketest:schemas` passed with 263 schemas, 250 consistency checks and 76 hook bindings. All exited 0 using the isolated Python environment and private fixtures.

The source delivery is not an installation or live acceptance: no native clients, production registry, service deployment, historical data or subscriptions were changed or tested live. Duplicate accounting and fail-open durability limitations above remain.
