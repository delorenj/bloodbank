# BB-37 hook observation desk — capture-progress recovery

## BB-94 source candidate — not activated

A new source hash requires a separately authorized new window; existing configs,
source/interpreter pins, samples and the paused observation remain unchanged.
This source does not reconstruct old failures or certify BB-37.

Unresolved identities are revisited by exact primary key, bounded at 12,000 per
pass (and still subject to the existing 20,000 combined-row and SQLite deadline
limits). Each observed pending entry retains hashed identity/session and safe
original metadata. Only deltas are appended, while target execution revisions
remain in the immutable sample chain. Missing or reused pending originals are
retained in the checkpoint and permanently invalidate coverage; no terminal
outcome is inferred. Exceeding the bound refuses before appending. Actual source
pruning before a first successful sample cannot be prevented or reconstructed.

Collector refusals emit fixed allowlisted codes on stderr and private bounded
per-code counters in `.bb37-diagnostics/<sha256-of-absolute-runtime>/counts.json`
next to the runtime. The directory is ignored; permissions are 0700/0600. Counters
are atomic and fsynced, saturate at one billion, and preserve repeated reasons
across runs and pin/ledger guards; unknown exception text is never emitted. A
failed or stopped `run` latches `run_failed`, making coverage false even when a
stale prior sample reached the end. Stopped passes retain the allowlisted stop
reason as well as `missed_pass`. The desk lock serializes attempt and diagnostic
transitions with readiness and release; an overlapping duplicate refuses with
`collector_active` without altering the owner's diagnostics. Initialization
creates the counters before use. A separately fsynced attempt marker remains if
the process dies or fails to
persist diagnostics; a missing, invalid or unsafe counter file or remaining marker
makes reporting unknown, never healthy. Report validates private path permissions,
file type and bounded allowlisted schema without rewriting the old samples or pins.
`diagnostic_unavailable` appears on stderr when persistence fails. Disk failure or
external removal/tampering can defeat any local durability guarantee.
Nonfatal Waybill candidate errors also retain safe codes without classifying an
unavailable native capture as a successful witness.

Capacity test assumption: 24,000 invocations/day, five target executions each,
144 synthetic ten-minute CLI passes and 1,200 accumulated pending, followed by a
terminal transition and a pruned pending original. Run the deliberately expensive
private fixture separately with `BB37_HEAVY_PEAK=1 /usr/bin/python3 -I -B
.candybars/bb37-hook-observation/test_check.py
DeskTest.test_cli_peak_five_handlers_ten_minute_cadence -q`. This is an assumption,
not measured live traffic, proof of scheduler jitter, captures, source-retention
horizon or deployment readiness. Existing file, ledger, time and query budgets
remain unchanged; source tests do not establish daily acceptance.

The capture-progress source at `209069df8c532fbc47df3ea7d81cdd83f72fe44b`
passed independent SPEC and QUALITY review; landing and prospective activation
remain parent-owned. No new runtime has been initialized or registered. The
manifest selects the distinct ignored `runtime-20261213/` for that prospective
window; the existing Candybar remains paused until the parent acts after landing.
Read live Candybar state rather than inferring it from manifest `enabled`.

The observer selects captures against retained session-level receipt identities
that could add missing natural handler coverage. It refreshes graph-only evidence
only when the other five gates are ready. Exact Waybill transcript/rollout and
receipt joins remain authoritative; the prefilter does not attest provenance.

The 2026-12-06 window ended without any Codex target receipt and cannot satisfy
all-five coverage. Preserve its runtime, config, pins and evidence unchanged;
this code change cannot resume its desk-code pin. Parent owns any later reviewed
activation and distinct prospective window, not an edit to historical state.
No board, schedule or hub changes are part of this source change.

## Historical recovery candidate (2026-12-06)

The December 6 delta retention and pre-write budget correction landed and was
activated in the separate `runtime-20261206/`; it superseded the earlier
`runtime/`. The following ledger-budget findings refer to that earlier runtime,
not the prospective runtime selected above.

The exact pinned interpreter's read-only report reproduced `ledger_budget`.
Historical samples total 134,271,777 bytes, beyond the unchanged 134,217,728-byte
limit. There are 376 samples, 234 with zero watermark advance; the last one still
lists 1,434 unresolved invocations, all absent on current read-only PK lookup.
The old window is not recoverable as a complete acceptance proof. Do not prune,
repin or reset it; historical scheduled stdout was not retained, so individual
past exit causes remain unknown. See the latest `AUDIT.md` section.

## Historical activation (2026-11-29)

Retain complete-window evidence for **all five named hook handlers**, rather than
another one-off missing-binary counter (`belsky-doctrine`). Bloodbank owns receipts;
Waybill owns native-turn discovery/capture; Pilot owns ticket access; Candybar is
the only clock. This desk does not restart anything or generate hook traffic.

The observation implementation is independently approved at
`ad3296f9fb92ea7e9774847e73c3cad06a802f04`; production application code is unchanged.
The interpreter correction independently approved at
`6f6f314809164aba183ea91a17860d7638fcf5bb` landed on main at
`2409e12e66620b2cb36611dd1bf959e9b32db3ef`. Parent-authorized scoped registration
readback/resume and a real Candybar manual invocation succeeded on 2026-11-29.
The single job `01a22776-8cbf-7379-8b7b-9987a30209b1` was **enabled** at that
time, every ten minutes UTC. `enabled = false` in source is creation-only metadata.
**AC6 is false**: the defined day ends 2026-11-30T13:22:49.317Z; complete natural
all-five coverage is still unproven. The first actual scheduled fire also succeeded
at 14:00 UTC and retained a valid fresh graph witness. No board write, restart,
synthetic hook traffic or new window was performed. `AUDIT.md` records exact
invocations, retained sample effects, timestamped gates and external warnings.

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
No nonexistent provider capability is required or claimed. Source and interpreter
corrections were independently approved; parent authorized activation. Unit tests
execute against private fakes; the real activation invocation retained a sample
while AC6 was false, without entering release. The documented native writer race
is ordinary supported-tool semantics, not an atomicity guarantee.

## One invocation and complete-window rules

`check.py` uses stdlib only, no installs, loops, daemons, timers or bus writes.
An invocation has finite budgets: 180s Candybar timeout; SQLite progress deadline
12s per snapshot, busy timeout 2s; main range/continuity/overlap each at most
20,000 rows, combined 20,000; one hour maximum watermark advance; 1,200 immutable
samples / 128 MiB ledger budget. Budgets refuse, never truncate-and-pass. At the
ten-minute cadence normal volume should fit; sustained scheduled cost remains
unproven. The successful actual manual invocation measured 2.662 CPU seconds,
230,039,552 peak-memory bytes and zero LLM tokens; it is not a daily cost proof.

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
* Candidate delta retention compares canonical safe-row digests, including each
  unknown reason's digest. Unchanged overlap rows are not copied. A changed
  terminal row is retained and permanently invalidates coverage; pending work
  with no selected target handler is still revisited. An omitted `pending` field
  inherits the previous set; an explicit empty list clears it only after a real
  terminal revisit (or alongside a permanent prune invalidation).
* After end, indexed final-overlap, PK continuity, source pin and all pending
  checks still execute. Only when watermark, anchor identity, pending set, safe
  rows and invalidations are unchanged does sampling omit an append. New
  out-of-window traffic advances a small continuity checkpoint; a real terminal
  transition or late in-window insert is retained. Waybill acquisition/readiness
  still runs, including freshness checks. This is not a promise of zero storage
  growth forever: actual new evidence and captures remain bounded and may refuse.
* Before **every immutable append**, count and exact canonical bytes plus newline
  are checked against the unchanged 1,200-file / 128-MiB per-collection ceiling,
  as well as the 16-MiB per-file limit. Refusal leaves existing evidence readable.
  External Waybill capture retains its conservative two-file/32-MiB reservation.
  No budget increase, sample compaction, historical migration or quiet-pass reset.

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
(8s process bound per CLI), merges original sampled prompt PK lookups, and
prefilters against terminal, route-compatible receipt identities in the same
session and CLI. It deliberately does not infer turn time bounds: Waybill's t0
can precede the prompt receipt and its settled end can extend beyond the next
prompt. This session-wide superset is discovery only; the exact Waybill join
remains authoritative. Unseen useful candidates lead, with at most three attempted
per pass. A rejected candidate/coverage signature is not retried merely because
time passes; new relevant identities may make it eligible again. No automatic
transient retry is provided. In graph-refresh phase only sessions with potentially
successful/legitimate-skip receipts for all three graphs qualify, and only when
all five other readiness gates pass. A successfully validated graph candidate may
be recaptured when its witness expires. A pruned prompt cannot be recovered by
this prefilter; no gate is relaxed.

Each uses installed `waybill capture --session … --at … --cli … --profile public
--only hookhub,transcript --timeout 5 -o PRIVATE_FILE` (18s whole-process bound).
All `WAYBILL_*` overrides are removed, output suppressed, process group killed on
timeout. Raw capture and failed validation stay private; file/byte/process and
attempt budgets refuse rather than truncate/pass. No `record`, `--deep`, `publish`
or private clock. A valid transcript turn can prove terminal native rows without
being a passing graph witness; the runner keeps acquiring missing provenance
even when a graph witness already exists. Manual import applies identical gates:

```sh
# Parent-only recipe schematic. Select a NEW ignored runtime after review;
# never point init at runtime-20261206, which already holds evidence.
DESK=.candybars/bb37-hook-observation/check.py
RUNTIME=.candybars/bb37-hook-observation/runtime-20261213
PY=/home/delorenj/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3.14
git check-ignore -v --no-index -- "$RUNTIME/config.json"
"$PY" -I "$DESK" --runtime "$RUNTIME" init --hold-actor NATIVE_PM_ACTOR_UUID
"$PY" -I "$DESK" --runtime "$RUNTIME" hold-comment
# PM later places EXACT returned text as latest comment, from EXACT actor, and
# applies its evidence hold. Read back and bind that exact native comment ID:
"$PY" -I "$DESK" --runtime "$RUNTIME" bind-hold --comment-id PM_CREATED_NATIVE_COMMENT_ID
# No provenance assertion is needed. Verify a bounded no-release pass before
# authorized scoped definition reconciliation, readback and resume.
"$PY" -I "$DESK" --runtime "$RUNTIME" run --no-release
"$PY" -I "$DESK" --runtime "$RUNTIME" capture
"$PY" -I "$DESK" --runtime "$RUNTIME" import-waybill /private/0600/capture.waybill.json
"$PY" -I "$DESK" --runtime "$RUNTIME" report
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

## Candidate checks — no live activation

```sh
/usr/bin/python3 -I -B .candybars/bb37-hook-observation/test_check.py -q
/home/delorenj/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3.14 -I -B .candybars/bb37-hook-observation/test_check.py -q
```

The source candidate focused suite has **52 passing tests** under both interpreters.
Actual-entrypoint private fixtures exercise missing Codex/no-repeat, later Claude
notification and Codex Stop acquisition, final graph refresh, candidate rotation,
and pre-capture storage refusal. Existing natural provenance, budget, source-pin,
continuity and owned hold guards remain in the suite. These tests do not establish
live traffic or deployment acceptance.

No live mutation, window initialization, hold binding, Candybar definition update,
restart, notification or generated traffic was used for this candidate. Parent
independent review is required before landing, and later activation must prove a
new exact 24h window; these tests are not natural-traffic acceptance.

## Historical interpreter tests and activation (2026-11-29)

The following records apply to the earlier runner, not this recovery candidate.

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
Before landing, the scoped registration dry-run planned a runner-only update.
After canonical fast-forward, readback already showed that exact runner while
paused; the explicit `register -n bb37-hook-observation --update` reconciliation
was unchanged. Definition sync did not resume the job. Explicit `resume` followed,
then actual `run --wait --timeout 210` completed successfully, retaining immutable
sample 3. See the terminal invocation and interval in `AUDIT.md`.

The registration is now **enabled** with `*/10 * * * *`, UTC, 180s runner timeout
and the absolute pinned interpreter. Runner argv omits `--no-release` so future
invocations may release only the bound hold after every gate passes.
`enabled = false` remains creation metadata, not its current API state.
No new window, pin edit, binding edit or board mutation was needed. Existing
raw captures and samples remain private and append-only. The first scheduled
fire also succeeded (14:00:03–14:00:17 UTC), retaining sample 4 and a fresh graph
witness. Both actual terminal runs prove executor sampling, not daily AC6.

Read-only live handle: `candybar show 01a22776-8cbf-7379-8b7b-9987a30209b1 -n 5 --json`.
Use the exact interpreter above for `report`; ambient/system Python intentionally
refuses this existing window. Required host doctor remains **unknown / exit 2**
with two pre-existing OS timer violations and the earshot external-owner unknown;
no BB-37 duplicate registration or native user timer/crontab competitor was found.
Do not disable unrelated clocks to make that audit green.

Do not park another empty repeating hold: evidence preserves each false gate,
with no board comments or PM wake on false. Human-held tickets stop before
sampling, capture or lease; terminal/state/review/needs-input/assignment changes
also stop. The `run --no-release` example above remains a deliberate safe probe,
not the scheduler argv. Source/fixture proof is not scheduled observation, live
daily acceptance or a live hold-release receipt.
