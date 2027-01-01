# BB-113 candidate handback — repair round, not accepted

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

## Next

Independent SPEC and QUALITY review the exact final commit, especially native journal failure/dedup semantics and the bounded reconciliation path. No main landing, installation, live-service change, history rewrite, board write or deployment in this worker turn.
