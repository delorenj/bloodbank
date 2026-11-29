# BB-37 hook observation desk — interpreter alignment pending review

Retain complete-window evidence for **all five named hook handlers**, rather than
another one-off missing-binary counter (`belsky-doctrine`). Bloodbank owns receipts;
Waybill owns native-turn discovery/capture; Pilot owns ticket access; Candybar is
the only clock. This desk does not restart anything or generate hook traffic.

The observation implementation is independently approved at
`ad3296f9fb92ea7e9774847e73c3cad06a802f04`; application code is unchanged.
Parent registered the desk and established a pinned window/owned hold, but paused
the registration after two failed manual invocations. This **unlanded correction**
aligns only the runner interpreter with the existing Python/SQLite pin; it does
not update or resume Candybar. `enabled = false` remains create-disabled metadata.
The parent must review/land the delta, sync only this runner while paused, read
back its definition, and verify before resuming. No board write or new window is
performed by this correction. See `AUDIT.md` for source-review history.

## Interpreter identity and paused-run diagnosis

Use the **exact absolute manifest interpreter** for init, reports and execution,
not the caller's ambient `python3`. The current window pins Python 3.14.9 and
SQLite 3.53.1; the old `/usr/bin/python3` runner supplied 3.13.7/3.46.1 and a
read-only report under the executor environment returns
`interpreter_version_changed`. Shell `python3` and executor-venv `python3` are
also different. `-I` does not align Python or bundled SQLite versions.

The replacement is the existing standalone installed Python, not a transient
Hermes environment venv. Its versions match the live pin. A bounded no-release
pass under the executor environment succeeded and retained an additional sample
without invalidation. No auth overlay or app-code change was needed. The two old
Candybar records retain only exit 1 and empty stderr; stdout was not stored, so
their exact historical desk error cannot be recovered. This is a reproduced
current mismatch, not invented historical stdout.

This config-only correction does not change the desk code hash or existing
config/hold binding; preserve them and all samples append-only. If the pinned
interpreter disappears or changes versions, pause and reconcile deliberately:
never edit old pins or weaken the check. Any future app-code/source pin change
still requires a new private window, preserving the old one.

## Supported release and its limits

When all six evidence gates pass, `release_hold` acquires the shared primary
board-driver lease with one invocation-unique exact owner (120s). Two fresh
project-scoped ticket reads must agree on the bound hold identity, state,
assignment and labels/revision. Immediately after the last eligible read it
verifies the lease and invokes **only** the installed supported delta:
`px --workspace 33god --board 10d06f8d-c110-4ce5-beaa-0914534b090a label remove BB-37 lifecycle:blocked --json`.
No close, move, review, assignment, agent dispatch, full-label rewrite or HTTP
bypass is implemented. False evidence does not acquire a board lease or wake PM.

Readback must prove the same comment ID/actor/exact body, In Progress/started,
unassigned, triaged, unarchived/nonterminal, no human/needs-input/review/failed or
unknown lifecycle hold, and precisely the previous label names/IDs minus blocked.
Only then does an immutable `released.json` record the effect; later runs stop.
A pre-write immutable intent permits exact read-only reconciliation after a lost
response/crash but **never a second write**. Inconclusive readback retains the
intent, reports refusal, releases its exact lease and neither retries nor rolls
back another writer's changes.

This is ordinary supported Pilot behavior: **not CAS, not atomic human exclusion**.
The lease coordinates participating agents only; a native human/API writer can
race between final GET and Pilot's GET/PATCH, or after readback. Detected changes
refuse/report without a success receipt; undetected native races remain possible.
No nonexistent provider capability is required or claimed. Independent source
re-review approved this implementation; parent authorized the activation config.
Development executes that argv only against private fakes. The documented native
writer race is ordinary supported-tool semantics, not an atomicity guarantee.

## One invocation and complete-window rules

`check.py` uses stdlib only, no installs, loops, daemons, timers or bus writes.
An invocation has finite budgets: 180s Candybar timeout; SQLite progress deadline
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

Raw Waybills remain private 0600 in 0700 directories. A local malicious writer
can forge either original native data or imported Waybill files; this is not
cryptographic attestation. Unknown collector/native metadata never passes.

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
as real traffic. **Absence of a test prefix is not proof of natural use.** Installed
Waybill reads the native transcript/rollout. Both transcript and hookhub sources
must be `ok`, and its prompt must join exactly to a sampled original
UserPromptSubmit invocation, CLI, session and timestamp (≤5s native write skew).
Claude requires `promptSource=typed`, `turnOrigin=human`, `entrypoint=cli`,
`surface=claude-code`, main-thread transcript evidence. Codex requires CLI rollout
prompt evidence with `turn_trigger=user` and joined `user_message_t`; exec,
automation, sidechain and unknown origin are excluded. Prompt text, receipt
reason text and list `turn_source=transcript` alone grant no provenance.

A valid turn retains a private raw hash, native basis and narrow original
turn/pre-roll interval, plus **only exact joined invocation+handler identities**.
Each must join its original hook native/CLI/time and handler status/finish/exit.
It never attests an entire session/day. Durable native origin is revalidated
against raw capture and retained rows even after capture freshness expires;
freshness is separately required for a graph witness. Operator assertion and
`attest-session` flags were removed. Unknowns remain unknown.

Conservatively supported natural routes are Claude/Codex UserPromptSubmit for prompt,
SessionStart for graph status, PostToolUse for update, Claude/Codex Notification or
PermissionRequest for claude-notify, and **Codex Stop** for codex-turn-notify.
Other routes remain unknown; no fabricated Codex turn can fill the gap.

## AC6 evaluator (no weakened readiness shortcut)

All six must be true at once:

1. Exactly defined 24h elapsed.
2. Continuous immutable interval coverage reaches end with no invalidation.
3. Every observed in-window invocation and all target executions are terminal.
4. Zero `handler_binary_missing` for the five named handlers, all origins.
5. Each of all five has >0 terminal receipts in machine-verified native
   non-test traffic, with retained finish time.
6. A **fresh** capture (recorded within the last hour; original turn anywhere in
   the pinned day, no final-hour traffic requirement), joined by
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

One pass calls installed `waybill list --cli claude|codex --limit 12 --json`
(8s process bound per CLI), merges those with original sampled prompt PK lookups,
and rotates **at most three** candidates using an immutable hashed attempt cursor.
Unseen/least-recently-attempted candidates lead, with missing-handler session
coverage as a bounded tie-breaker. Incomplete first turns do not stop the pass or
repeat forever ahead of older candidates. Earlier retained original turns remain
eligible even if no longer in the recent list; only sampled original prompt PKs
are recovered, never a new transcript/fleet scanner.

Each uses installed `waybill capture --session … --at … --cli … --profile public
--only hookhub,transcript --timeout 5 -o PRIVATE_FILE` (18s whole-process bound).
All `WAYBILL_*` overrides are removed, output suppressed, process group killed on
timeout. Raw capture and failed validation stay private; file/byte/process and
attempt budgets refuse rather than truncate/pass. No `record`, `--deep`, `publish`
or private clock. A valid transcript turn can prove terminal native rows without
being a passing graph witness; the runner keeps acquiring missing provenance
even when a graph witness already exists. Manual import applies identical gates:

```sh
# All commands from the reviewed owning checkout; examples, not executed setup.
DESK=.candybars/bb37-hook-observation/check.py
PY=/home/delorenj/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3.14
"$PY" -I "$DESK" init --hold-actor NATIVE_PM_ACTOR_UUID
"$PY" -I "$DESK" hold-comment
# PM later places EXACT returned text as latest comment, from EXACT actor, and
# applies its evidence hold. Read back and bind that exact native comment ID:
"$PY" -I "$DESK" bind-hold --comment-id PM_CREATED_NATIVE_COMMENT_ID
# This worker did none of that live setup. No provenance assertion is needed.
"$PY" -I "$DESK" run --no-release
"$PY" -I "$DESK" capture
"$PY" -I "$DESK" import-waybill /private/0600/capture.waybill.json
"$PY" -I "$DESK" report
```

`--runtime` before subcommand selects a distinct private ignored runtime for a
new reviewed window; do not delete old evidence to turn red into green. The
printed `BB37_OBSERVATION_HOLD <config_sha256>` binds desk/window/source/policy to
owner. Release requires immutable `bind-hold` readback of the exact comment ID,
actor and full native text/body. Only one anchored `[px-agent:hermes[:session]] `
prefix is recognized, followed by the entire exact config marker; arbitrary tags,
other prefixes, appended hold text and a replacement comment ID refuse. The bound
comment must remain **latest**, created after window start, plus live
In Progress/started, triaged+blocked, no human/needs-input/review/agentfailed,
unassigned, unarchived/nonterminal. A newer unrelated comment/hold refuses.

## Tests and planned activation boundary

```sh
PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -I .candybars/bb37-hook-observation/test_check.py -q
PYTHONDONTWRITEBYTECODE=1 /home/delorenj/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3.14 -I .candybars/bb37-hook-observation/test_check.py -q
candybar register -n bb37-hook-observation --update --dry-run
```

The 35-test focused suite passes under both interpreters (25.230s system,
24.061s pinned standalone). An initial standalone run failed eight actual-CLI
fixtures because the harness initialized with its parent interpreter but invoked
hardcoded system Python. The harness now uses `sys.executable` for desk children;
a regression independently mismatches each Python/SQLite pin and verifies refusal
before provider calls, samples or release. Production `check.py` is unchanged.
The scoped registration dry-run plans a runner-only update, not an activation.

Registration is currently **paused**. This correction is pending source review,
landing and a scoped definition sync; no sync or resume occurred in development.
Runner argv still omits `--no-release` so eventual scheduled invocations can
release only the bound hold after all gates pass. `enabled = false` is creation
metadata and definition sync does not resume an existing job. Parent owns the
scoped update, paused runner/version readback and later resume. A dry-run is not
registration, an update or a successful scheduled invocation.

Do not park another empty repeating hold: evidence preserves each false gate,
with no board comments or PM wake on false. Human-held tickets stop before
sampling, capture or lease; terminal/state/review/needs-input/assignment changes
also stop. The `run --no-release` example above remains a deliberate safe probe,
not the scheduler argv. Source/fixture proof is not scheduled observation, live
daily acceptance or a live hold-release receipt.
