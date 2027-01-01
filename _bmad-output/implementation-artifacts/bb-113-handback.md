# BB-113 blocked handback

## 2027-01-01 candidate checkpoint

- Integrated `origin/main` (`ddefff739fed229ef70b9b104399c8ffbc57a8fb`) into the retained branch; no conflicts. This source is **not accepted or landed**.
- Three-state carrier: new lookup stores a durable looked marker and emits a verified slug or explicit null; old pinned rows retain omission. Pending serialized outbox bytes are untouched by migration. Overload is marked in the existing claim, then drained in bounded batches by one background task, with four bounded attempts on transient journal failures; startup recovery resolves durable leftovers to null. No per-overload native payload queue.
- On this candidate, `PYTHONNOUSERSITE=1 "$TMPDIR/bb113-venv/bin/python" -m pytest services/hook-hub/tests/test_referenced_workspace.py services/hook-hub/tests/test_observations.py services/agent-hooks/tests/test_attribution.py -q --basetemp="$TMPDIR/b113-final"` exited 0, 46 passed. The real hub socket test holds and fails the overload journal batch and confirms native output and retry. Migration/recovery checks cover omission, null and preserved pending bytes.
- `PYTHONNOUSERSITE=1 MISE_DISABLE_TOOLS=python PATH="$TMPDIR/bb113-venv/bin:$PATH" PYTEST_ADDOPTS="--basetemp=$TMPDIR/b113-hubfinal" mise run hub:test` exited 0, 42 passed, two subtests.
- Full unchanged `PYTHONNOUSERSITE=1 MISE_DISABLE_TOOLS=python PATH="$TMPDIR/bb113-venv/bin:$PATH" mise run smoketest:schemas` exited **1**: final agent-hooks-ssot check generated agent events without the mandatory top-level `project`, failing 49 bindings at current 2027 date. Earlier stages passed, including 263 schemas, 250 consistency checks and 476 artifact tests. The test fixture and mandatory 2027 envelope rule are unchanged from main; do not claim this required gate green.
- Remaining: independent SPEC and QUALITY reviews of the exact final commit; resolve the unchanged schema-gate failure with its owner and rerun the full gate. Synthetic native fixtures are not installed CLI/live evidence; no deployment, installation, history write or service change performed.

## Retrieval and scope

Owner: bloodbank-pm. This is unfinished ordinary-delivery work, not a local-only authorization and not an accepted main delivery.

- Worktree: `/home/delorenj/code/33GOD/bloodbank/.worktrees/fix-bb113-verified-hook-project`
- Branch: `fix-bb113-verified-hook-project` (preserved on origin).
- Source candidate: `024b8fe543747523ca12b881a35dbdc7706e3d31`; preceding source commit `07486cdbf5f2c1ae8d71d5254f016914d38e42af`.
- Base: `eab8c66c0b241f0c1ee4bf97bc56958c4b7f1a3f`.
- Owned paths: `services/agent-hooks/core/attribution.py`, `services/hook-hub/hub.py`, `services/hook-hub/receipts.py`, `services/hook-hub/tests/test_referenced_workspace.py`, `services/hook-hub/tests/test_observations.py`, `schemas/bloodbank/agent/hook.updated.json`, the narrow `hub:test` entry in `mise.toml`, this handback and `bb-113-execution.md`.
- Primary checkout has unrelated dirty work; it was not edited, cleaned, stashed or switched. A concurrent agent assigned itself on BB-113 while reporting its Candystore changes; this turn did not claim or alter assignment.

## Changes and actual checks

The supervised worker added separately pinned `data.project` from existing native workspace evidence and fresh registered identity, keeping BB-118's five-kind envelope pair. The journal migration leaves historical facts and stored outbox bytes untouched in tested fixtures. A bounded four-worker attribution executor fixes the independently reproduced shared-executor slowdown. The automated hub task now selects the new regressions. Detailed initial failures and controlled environment reruns are in `bb-113-execution.md`.

Parent verification on exact source candidate, cwd the worktree above:

- `git diff --check eab8c66c0b241f0c1ee4bf97bc56958c4b7f1a3f HEAD`: exit 0.
- `mise run hub:test`: exit 0, 40 passed, two subtests.
- `mise exec -- python3 -m pytest services/hook-hub/tests/test_referenced_workspace.py services/hook-hub/tests/test_observations.py services/agent-hooks/tests/test_attribution.py -q --basetemp="$TMPDIR/b113-pm"`: exit 0, 44 passed, no deselections.
- `PYTHONNOUSERSITE=1 MISE_DISABLE_TOOLS=python PATH="$TMPDIR/bb113-venv/bin:$PATH" mise run smoketest:schemas`: exit 0, full unchanged schema command; 263 schemas, 250 consistency checks, 76 bindings, including the 476 artifact tests.
- Independent QUALITY slow-registry real-hub probe: exit 0, 0.005 seconds idle and loaded, four registry calls. This proves the previous executor-contention repair, not the remaining journal-contention case.
- `git unpushed`: exit 1 fleet-wide, initially named this branch's missing upstream plus extensive foreign state. Only this branch is ours to preserve; foreign state remains untouched. Final branch push and readback are required before stopping.

## Independent review: not accepted

Independent SPEC and QUALITY reviewed both source candidates. SPEC remains not fully compliant; QUALITY is conditional. Both identify `hub.py:1197-1200`: when attribution capacity is saturated, dispatch awaits a new fallback journal pin before native handlers. A journal wait therefore remains on the native response path. The fallback gets only one attempt and can leave attribution pending until startup recovery after a transient failure. This is source-confirmed, not a reproduced lock timing failure; green registry-slow tests do not cover it. Bloodbank owns repair and a real-hub regression holding/failing that write without delaying native output or retaining an unbounded payload queue.

Additional coverage limits: native client-to-hub tests use source-backed synthetic payloads, not running installed CLIs; linked-worktree coverage is currently helper-level. Isolated migration/retry and one process-interruption probe do not prove every crash boundary or power-loss durability. No installation or live impact is claimed.

## Consumer dependency

[CANDYS-113](https://plane.delo.sh/33god/browse/CANDYS-113/) is filed in the owning repo's Backlog and blocks BB-113. Candystore owns agreeing and testing the forward-only consumer semantics. Its current `PROJECT_EXPR` at `9738bb0148ad6569d8c4920217347cc19d004961` reads `data.project`, but absent data.project falls through to BB-118's top-level project pair, which can originate from an agent binding rather than a verified invocation workspace. A private PostgreSQL probe demonstrated that fallback. The concurrent agent's BB-113 comment reports its deployed envelope consumer and no independent review; that does not settle strict unknown-workspace semantics. No Candystore source was edited here. Preserve historical raw facts and existing five-kind behavior outside this narrow seam.

## Executable next action

A Bloodbank coding worker should resume the retained worktree, inspect `git status --short` and `git rev-parse HEAD`, repair only the overload fallback seam and add a real-hub journal-contention regression. Then run `mise run hub:test` and the focused pytest command above. Use a private environment with declared dependencies and `PYTHONNOUSERSITE=1` for the full schema gate. Obtain independent acceptance of the repaired exact candidate and coordinate CANDYS-113 with Candystore's PM. Do not merge or deploy this rejected source candidate. Once criteria pass, follow authorized ordinary integration and push to main, verify remote ancestry, then retire only this owned worktree/branch. No renewed commit/push permission is needed.
