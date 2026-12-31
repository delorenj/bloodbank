# BB-116 replay admission: rejected work checkpoint

## Verdict and custody

**NOT APPROVED. Do not land or deploy this candidate.** This is unfinished work,
not a delivered fix. Independent review rejected source candidate
`c258875094ae32424e80f1b3abf83e8e8d238ffc`, based on
`f83ac7738e54850af8579e08378a8f21b1b1bf4c`. The work is retained on branch
`fix/bb116-replay-admission`. Ordinary standing authority permits preserving
this unfinished branch, including on the remote as a clearly identified hold
checkpoint; preservation is not approval to land or activate it. The parent
owns any branch push and blocked-state handoff.

No runtime activation or full-day acceptance proof was performed. The prior
main revision is not safe for unconditional activation either: its replay
hazards remain unresolved. Preserve historical envelopes and keep consumer
schema compatibility: both attribution fields may be absent for legacy
facts, while a present pair must be valid.

## Unresolved source boundaries

### Fleet — new causal facts versus old deterministic replays

Fleet derives a causal skip ID from operation and causation ID. An old producer
could already have published that ID without attribution, and a later pin or
current registry value does not prove otherwise. The candidate avoids changing
such a fact by withholding **every** causal skip, including genuinely new
ones; the workflow continues but consumers lose those audit facts. This is an
availability regression, not a final admission boundary.

The Fleet owner must establish durable evidence that distinguishes genuinely
new facts from legacy published IDs, or prove a delivery cutover excluding all
old replays. Pin the complete chosen new envelope before first send; withhold
ambiguous IDs or replay their proven original envelope. Do not use wall-clock
guesses or infer non-publication from a new pin. Add a real old-node-to-new-node
redelivery regression and a positive new causal skip/retry control. The current
upgrade test inspects old source and constructs a representative old envelope;
it does not execute the old node. Do not change existing tests merely to bless
suppression.

### Gateway — legacy recovery and finite delivery budget

The candidate atomically saves a new pre-start failure envelope with rejection
state before publishing; its journal regression covers replay after resolver
changes. Older non-feedback rejected rows with queued facts and no saved
closure are ambiguous: the deterministic failure may already have escaped.
The candidate NAKs instead of guessing, but JetStream delivery limits are
finite; repeated NAKs can exhaust the budget and leave the lifecycle unclosed.
This is a bounded quarantine, not durable recovery. Before activation, the
gateway owner must classify affected rows, arrange monitoring and recovery of
exhausted deliveries, and use retained exact envelopes or authoritative
per-command publication/non-publication evidence. Exercise final-delivery and
operator recovery using private journal/broker fixtures.

The feedback guard also strands a potentially recoverable legacy cohort. For
rows **proven** to have been written under the persist-before-publish feedback
protocol, a missing stored closure means that protocol did not publish it;
recovery can use the stored queued envelope and preserve its legacy missing
attribution. That proof does not extend automatically to earlier or unknown
writers. Establish a trustworthy protocol-era/source boundary, recover the
proven cohort through the existing immutable outbox, and quarantine genuinely
ambiguous rows. Add real-journal crash/restart coverage for an unattributed
protocol-era queued row, a retained-closure/lost-PubAck case, and an older
ambiguous control. Never add attribution to an already published historical ID.

### External owner and acceptance

The 33GOD platform owner must separately fix and review session enricher
cross-version deterministic annotation replay. This Bloodbank branch does not
fix it. After reviewed repairs, passing gates and owner-controlled activation,
verify loaded versions, backlog/replay admission, natural producer traffic,
projection and delivery reconciliation across instances. Begin the acceptance
window only after the last required activation; at least 24 hours of new facts
without omissions or invalid pairs, with explicit legacy classification, is
still required. No such evidence exists now.

## Recorded verification, not new execution

- Parent-reported gateway combined suite: **299 passed**.
- Parent-reported full Fleet suite: **59 passed, 15 failed**, reflecting
  suppressed causal skip publication. The targeted Fleet build and two tests
  passed, but do not establish correct old-to-new execution.
- Independent reviewer focused gateway/feedback selection: **22 passed, 226
  deselected** using disposable SQLite and fake transport, not a real broker.
- Full `mise run smoketest:schemas` **failed** after schema validation passed:
  `test_interpreter_without_nats_fails_loudly` failed in project-artifact
  contracts; later chained gates did not run. Cause was not independently
  established. This is not a passing full schema gate.

## Resume locally after handoff

Prerequisites: an authorized isolated checkout of the preserved branch, Python
and `uv`, Node >=24.6 with package dependencies installed in that checkout,
`mise`, and profile scratch for temporary files. Do not run against production
Redis, publish synthetic events, or use a bare `test_asm.py`. Use disposable
fixtures. Confirm the branch and inspect the recorded source candidate before
making any further edits:

```sh
cd /home/delorenj/code/33GOD/bloodbank/.worktrees/fix-bb116-replay-admission
git status --short --branch
git show --stat c258875094ae32424e80f1b3abf83e8e8d238ffc
git diff --check f83ac7738e54850af8579e08378a8f21b1b1bf4c..HEAD
export TMPDIR="$HOME/.hermes/profiles/bloodbank-pm/cache/scratch"
```

From the gateway directory, run the source-focused suite after adding the
missing migration/recovery cases:

```sh
cd /home/delorenj/code/33GOD/bloodbank/.worktrees/fix-bb116-replay-admission/services/hermes-gateway
PYTHONDONTWRITEBYTECODE=1 uv run --no-project --with pytest --with pytest-asyncio --with jsonschema --with pyyaml python -m pytest -q -p no:cacheprovider tests/test_adapter.py tests/test_contract.py tests/test_review_feedback_regressions.py
```

From the Fleet package, install dependencies in the isolated checkout according
to its lockfile if absent; build generates local assets before running tests:

```sh
cd /home/delorenj/code/33GOD/bloodbank/.worktrees/fix-bb116-replay-admission/integrations/n8n-nodes-bloodbank
npm ci
npm run build
./node_modules/.bin/tsx --test test/fleet-node.test.cjs
```

From the worktree root, rerun the full schema gate and diagnose any failure;
a partial run is not a pass:

```sh
cd /home/delorenj/code/33GOD/bloodbank/.worktrees/fix-bb116-replay-admission
mise run smoketest:schemas
git diff --check
```

Do not land or deploy until an independent reviewer approves the subsequent
exact candidate and required gates pass. No private event payloads are linked
or included in this checkpoint.
