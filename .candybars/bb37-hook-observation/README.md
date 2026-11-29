# BB-37 hook observation desk — source only, not activated

Retain complete-window evidence for **all five named hook handlers**, rather than
another one-off missing-binary counter (`belsky-doctrine`). Bloodbank owns receipts;
Waybill owns native-turn discovery/capture; Pilot owns ticket access; Candybar is
the only clock. This desk does not restart anything or generate hook traffic.

**Readiness:** working bounded sampler and acceptance evaluator, not an autonomous
hold releaser. `enabled = false`; manifest also passes `--no-release`. No API
registration/resume, board write, or acceptance window was installed in development.
The focused tests use disposable SQLite and fake px only. See `AUDIT.md`.

## Why automatic hold removal is intentionally unavailable

The installed `px label remove BB-37 lifecycle:blocked` performs a fresh-read
label delta, but has **no expected-revision or commit-time human-absence guard**.
Pilot `src/commands/label.js:139–161` calls Board edit; `src/plane.js:255–265`
re-reads, builds the replacement label array, then PATCHes. A human/native writer
can change state, comment, assignment or labels after any read. The shared
board-driver lease only coordinates participating agents; it does not fence that
writer. Pilot's existing protected-PM adapter is refusal-only.

Consequently `release_hold` checks readiness, acquires the shared primary board
lease under one invocation-unique exact owner (120s), reads the project-scoped
ticket twice, validates both, compares snapshots, checks its lease and **refuses
without sending a mutation**. It reports
`operator_not_person_needed:px_atomic_label_guard_unavailable`. The lease is
released in `finally`. No support flag, untrusted row, fake evidence, fallback
HTTP write or guessed CLI option can override that refusal. This is an operator/
provider integration gate, **not a question for Jarad**, not `needs-input`, and not
permission to call readiness delivery. Never close, mark review, change state,
assign, launch an agent or rewrite labels here.

For eventual integration the *only* proposed effect is Pilot's one-label removal
of `lifecycle:blocked` on BB-37. Before wiring it, the owning provider must support
an atomic condition on the exact validated revision/marker, In Progress state,
unassigned people and human/needs-input/agentfailed/review absence. Then prove a
concurrent native change refuses and read back the effect. Do not activate this
source as if that integration already exists. This task does not change Pilot.

## One invocation and complete-window rules

`check.py` uses stdlib only, no installs, loops, daemons, timers or bus writes.
An invocation has finite budgets: 90s Candybar timeout; SQLite progress deadline
12s per snapshot, busy timeout 2s; main range/continuity/overlap each at most
20,000 rows, combined 20,000; one hour maximum watermark advance; 1,200 immutable
samples / 128 MiB ledger budget. Budgets refuse, never truncate-and-pass. At the
proposed ten-minute cadence normal receipt volume should fit; this is unmeasured
Candybar cost until a scheduled invocation exists. Zero LLM tokens are used.

* `init` starts **now**, never accepts a backdated start. End is precisely start
  +86,400 seconds UTC, half-open `[start,end)`. It saves the highest rowid+hashed
  original identity in the same read-only snapshot before choosing start.
* Receipt DB is opened URI `mode=ro` + `query_only`; no schema migration. The
  main `received_at >= watermark AND received_at < settled_cutoff` query is
  explicitly `INDEXED BY invocation_recent`; EXPLAIN must show indexed SEARCH.
  Cutoff is `min(now−120s, end, watermark+1h)`.
* A bounded integer-primary-key walk from the previous safe highwater detects
  missing/pruned unseen rowids and late inserts behind the timestamp watermark.
  It saves a highwater anchor identity to detect regressed/reused rowids. This
  relies on the current local ReceiptStore insert/prune contract; it is not a
  tamper-proof or arbitrary-delete audit log. Every detected gap invalidates
  the window permanently. No retention reset creates a quiet pass.
* Every unresolved invocation is revisited by primary key, including work with
  no target execution selected yet. A ten-minute timestamp overlap also revisits
  recent settled rows. Pending work pruned before its terminal result invalidates
  coverage. Original invocation+handler digests deduplicate revisions; changing
  an already-terminal result invalidates the window. Unrelated in-window pending
  work also prevents certifying that target selection was complete. This may
  conservatively leave a window blocked by historical stuck work; do not relabel
  it success. BB-38 owns stuck receipt repair.
* Config pins desk code hash, Python and SQLite versions, source file hashes, effective five handler config,
  registry files, journal device/inode/hub ID/schema version, service PID/start,
  and explicit `.project.json` route. Config/source/service changes refuse. No
  automatic reinitialization: retain the old desk runtime and deliberately begin
  a new window in another private ignored directory after owner reconciliation.
* Config and interval samples use O_EXCL, fsync(file+directory), hash-linked
  predecessor/config and private permissions. No sample overwrite/prune. Local
  tampering is not cryptographically authenticated; this protects accidental
  rewrite/reordering, not a malicious owner with filesystem access.

Tracked files are source only. Default runtime is ignored `runtime/`, directories
0700, files 0600; raw Waybill never leaves there. Sample fields are allowlisted
status/reason/native/CLI/timestamp/exit metadata and hashed identities, not prompts,
payloads, env, command output or stderr. Unknown reasons retain a digest and
`unknown`, never guessed causes. Wrapper exit remains explicitly `wrapper_exit`;
no claim about an unretained native child exit or user-heard sound is made.

## Non-test provenance (explicit gate, not a heuristic)

Original documented BB-37 fixture invocation IDs and known session prefixes
`bb37`, `bb-37`, `test-`, `test_`, `fixture`, `synthetic`, `pytest`, `hook-hub-test`
are excluded from natural counts using original safe receipt metadata. The
all-origin zero-missing-binary check remains conservative and includes them.

An arbitrary unmarked synthetic invocation can have the same CLI/session metadata
as real traffic. **Absence of a test prefix is not proof of natural use.** Thus
unattested receipts stay unknown. A trusted observation owner must verify a native
non-test session outside the raw receipt text and attest the exact CLI, session
and time range with the command below. The assertion's provenance is retained;
it is not magically inferred by this desk or imported from Waybill prompt text.
No auto-attestation, regex on prompts or fixture-to-natural switch exists.

Conservatively supported natural routes are Claude UserPromptSubmit for prompt,
SessionStart for graph status, PostToolUse for update, Claude/Codex Notification or
PermissionRequest for claude-notify, and **Codex Stop** for codex-turn-notify.
Other routes remain unknown; no fabricated Codex turn can fill the gap.

## AC6 evaluator (no weakened readiness shortcut)

All six must be true at once:

1. Exactly defined 24h elapsed.
2. Continuous immutable interval coverage reaches end with no invalidation.
3. Every observed in-window invocation and all target executions are terminal.
4. Zero `handler_binary_missing` for the five named handlers, all origins.
5. Each of all five has >0 terminal receipts in explicitly attested native
   non-test traffic, with retained finish time.
6. A **fresh** capture (recorded and turn ended within the last hour), joined by
   original invocation+handler+session+CLI to retained rows, has **all three**
   graph handlers. Every graph span in that capture must be either exact
   `succeeded/handler_completed` with Waybill `ok`, or exact
   `skipped/repository_not_indexed` with Waybill `skipped`; collector hookhub must
   be `ok`. Origin and receipt times must fit the pinned window/turn. A missing
   status span, timeout, unknown or nonzero cannot masquerade as success.

AC6 does **not** require all graph operations across the day to succeed. Their
failed/timed_out/unknown counts remain visible but do not independently veto a
separate valid fresh witness. No nearby-log historical reclassification occurs.
`ac6_ready` is evidence readiness, never source/deployment/closure completion.

## Read-only Waybill path

Once provenance exists, one pass calls installed `waybill list --cli claude
--limit 12 --json` (15s process bound), selects at most one recent attested native
transcript turn, then installed `waybill capture --session … --at … --cli claude
--profile public --only hookhub --timeout 5 -o PRIVATE_FILE` (25s whole-process
bound). All `WAYBILL_*` overrides are removed, output suppressed, process group
killed on timeout. No `record`, `--deep`, `publish`, transcript reader or session
lookup reimplementation. Raw public-profile output can contain private text and
is **still kept 0600 in a 0700 directory**, never committed/published. Captures
that lack graph status remain failed evidence, not readiness.

If no safely attested candidate exists it returns the explicit operator evidence
gate. Manual import validates the same source, time and exact returned span/row
joins; it is not an alternative to provenance or complete sampling:

```sh
# All commands from the reviewed owning checkout; examples, not executed setup.
DESK=.candybars/bb37-hook-observation/check.py
python3 -I "$DESK" init --hold-actor NATIVE_PM_ACTOR_UUID
python3 -I "$DESK" hold-comment
# PM later places EXACT returned text as latest comment, from EXACT actor, and
# applies its evidence hold. This worker has done neither.
python3 -I "$DESK" attest-session --cli claude --session REAL_NATIVE_SESSION \
  --start WINDOW_START_UTC --end SESSION_ATTESTED_END_UTC --verified-native-non-test
python3 -I "$DESK" attest-session --cli codex --session REAL_CODEX_SESSION \
  --start SESSION_ATTESTED_START_UTC --end SESSION_ATTESTED_END_UTC --verified-native-non-test
python3 -I "$DESK" run --no-release
python3 -I "$DESK" capture
python3 -I "$DESK" import-waybill /private/0600/capture.waybill.json
python3 -I "$DESK" report
```

`--runtime` before subcommand selects a distinct private ignored runtime for a
new reviewed window; do not delete old evidence to turn red into green. The
printed `BB37_OBSERVATION_HOLD <config_sha256>` binds desk/window/source/policy to
owner. Future release preflight requires that exact text in the **latest** live
comment from configured native actor, created after window start, plus live
In Progress/started, triaged+blocked, no human/needs-input/review/agentfailed,
unassigned, unarchived/nonterminal. A newer unrelated comment/hold refuses.

## Tests and later activation boundary

```sh
PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -I .candybars/bb37-hook-observation/test_check.py -v
candybar register -n bb37-hook-observation --dry-run
```

The manifest is deactivated source. Parent independently reviews/lands it and
owns any later registration (`-n` scopes only this job), readback and activation.
Do not register/resume while the source is under review; no native clock is
created. Do not park another empty repeating hold: evidence preserves the exact
reason for each false gate, no board comments or agent wake are sent on false,
and provider refusal stays visible. When human-held the runner stops before
sampling, capture or lease. Terminal/state/review/needs-input/assignment changes
also stop. Successful provider release is **not implemented or claimed**.
