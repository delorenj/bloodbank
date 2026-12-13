# BB-37 observation desk audit

## Independent review correction — source only

Review of `9034a6e` demonstrated that a prompt-receipt-relative time fence
excluded valid Waybill pre-roll and settled overlap, and hourly rejected-candidate
retries could consume the fixed budget indefinitely. The revised discovery filter
uses retained same-session/CLI identities as a superset; only exact Waybill
validation attests a turn. Unchanged rejection signatures no longer retry on
elapsed time; new relevant receipt identities permit a fresh attempt. Successful
graph witnesses can be refreshed after expiry when all other gates are ready.
Transient failures are not automatically retried without new evidence. No
runtime, service, board, scheduler, pin or acceptance gate was changed.

## Capture-progress source candidate — 2026-12-13

The retained 2026-12-06–07 window completed with zero missing-binary receipts,
no Codex target receipt, and no currently fresh graph witness. Captures exhausted
the conservative reservation while the previous runner repeatedly pursued graph
witnesses despite absent all-five provenance. Preserve that window unchanged.

This source-only candidate filters potential captures using retained prompt/handler
identities before Waybill and acquires a fresh graph witness only when all other
readiness gates pass. Bounded transcript verification, six gates, source pins,
immutable evidence and budgets are unchanged. Real-entrypoint fake-only fixtures:
50 tests pass on both manifest Python 3.14.9 and `/usr/bin/python3`; `mise run
hooks:check` passes and `mise run doctor` reports 9/9. No review, landing,
activation, new window, live capture, board or scheduler mutation occurred.
A new desk hash requires a distinct prospective window after independent review;
source results are not AC6 evidence. See README for filter/cooldown limits.

## Historical baseline — first candidate, superseded by corrections below

The following baseline findings are retained rather than rewritten as successes.
The current implementation and focused re-verification are recorded afterward.

Development result: bounded evidence collection/evaluation works; **AC6 is not
proven and autonomous hold release is unavailable**. No schedule registration,
resume, board mutation, restart, synthetic live hook, or acceptance-window init
was performed. Shared main and other workers' paths remain outside this change.

## Verification

- Focused stdlib suite: **23 tests pass**. Disposable SQLite in profile scratch;
  fake executable px requires exact workspace/board and refuses every command
  except `show BB-37 --json`. No live mutation transport in these tests.
- Live read-only smoke exercised the actual receipt database's indexed
  `invocation_recent` timestamp range, primary-key continuity walk, pending
  revisit, source/config status pin and sanitized immutable sample/report in a
  temporary private scratch directory. Last recorded run observed **91 target
  execution rows**, no interval invalidation, zero missing-binary in that short
  smoke, with **AC6 false**. This is an ephemeral development probe, not an
  acceptance window or natural-load certification. Raw identities/output were
  not retained in source.
- Live installed Waybill candidate discovery ran bounded/read-only and returned
  the expected gate: no explicitly attested native candidate. No capture was
  fabricated to bypass it. Automated capture argv, private raw-file handling,
  bounded process timeout and exact graph-span/receipt/time joins were exercised
  with isolated fixtures; no live passing graph witness is claimed.
- Candybar's installed project loader accepted the disabled manifest:
  `register -n bb37-hook-observation --dry-run` returned “would register” and
  reported one planned registration. Dry-run is **not** registration/activation.
- `git diff --check` passed; runtime paths match desk `.gitignore`.

Tests cover exact 24h/nonvacuous gates; unknown-vs-attested provenance; original
fixture exclusions; receipt text cannot forge natural status; mandatory real
Codex Stop; all-origin missing-binary veto; late terminal and late insertion;
overlap dedup; pending prune and unsampled rowid gaps; source pin refusal;
O_EXCL immutable byte preservation and sequence gaps; private raw permissions;
Waybill missing graph status/staleness/source error/foreign identity/mismatched
time; legitimate repository-not-indexed skips; timeouts/nonzero retained rather
than reclassified; unrelated daily graph failures do not add a new AC; human
stop before sampling/capture/lease; hold owner/marker mismatch; concurrent
snapshot change; exact lease-owner release; provider-unsupported zero-write
refusal; real subprocess timeout.

## Deliberate limitations / remaining gates

1. **Pilot atomic label removal is not available.** Installed CLI accepts the
   ordinary one-label delta but no expected revision or human-absence condition.
   Source `src/commands/label.js` and `src/plane.js` show read→PATCH; the existing
   protected-PM adapter is refusal-only. The board lease cannot fence native
   human/API writers. This desk returns an explicit integration refusal even
   when all evidence gates are true. No optimistic fallback or invented flag.
   A separate provider-owned implementation/review is needed to satisfy the
   user's strict concurrent-state-change condition before wiring release.
2. **Natural provenance is not encoded in receipts.** A trusted observation
   owner must attest verified non-test native session/time metadata with the
   executable command in README. Prefix absence and native-looking data cannot
   automatically prove natural origin; unknown remains unknown. This is an
   operator evidence-import action, not a person decision or needs-input hold.
3. **No new live window has started.** Parent review/landing and later explicit
   source-only-to-live decision remain. No current CodeX traffic or full-window
   graph coverage is asserted. Original historical unknowns remain unchanged.
4. **Retention continuity depends on the current ReceiptStore contract** of
   integer rowid insertion and terminal-only prune. It detects unseen-rowid gaps,
   missing pending rows, highwater regression/reuse and recent terminal changes,
   not malicious database rewrites, arbitrary deletes or an independent durable
   archive. Bounded failures cannot certify quiet periods.
5. **Pending unrelated work can conservatively veto coverage.** Without complete
   selection/finalization a target handler may still appear; stuck receipt repair
   is not silently implemented here. No native child-exit reconstruction or
   notification-delivery claim is made. BB-64 source is not assumed deployed.
6. **Source hash pin is a file/config/session observation, not process memory
   attestation.** Runtime status/PID/start and on-disk hashes are recorded; a
   running Python daemon may have loaded older source. No deployment happened.

This branch is reviewable source, not a delivered autonomous unblocker. Keep the
manifest disabled and `--no-release`; do not create another unowned empty hold
under the claim that automatic removal has been installed.

## Corrected candidate — independent findings F1–F5 addressed

The historical candidate and its failures above are preserved. The independent
review's five findings were valid; the former CAS and operator-attestation
requirements were implementation mistakes, not external blockers. This correction
is on the same isolated BB-37 branch; independent re-review is still required.

- **F1:** Implemented the installed, explicitly scoped `px label remove` delta,
  shared-primary advisory lease (unique owner, 120s), two fresh eligible snapshots,
  lease-owner verification, exact state/assignment/label-name+ID readback and
  immutable release intent/verified receipt. False readiness takes no lease or
  write. A lost response can reconcile exact effect; an existing intent never
  authorizes another write. Only the blocked label is removed. Private actual-CLI
  tests exercise supported mutation argv, idempotence, lease contention, exact
  owner release, changed marker, terminal/foreign/assigned/human/review/other hold
  refusal, postwrite human change and lost-response readback. No native writer
  exclusion/CAS is claimed; the ordinary GET/PATCH race remains and is documented.
- **F2:** Narrowly accepts one anchored Hermes Pilot stamp before the entire
  exact config marker; arbitrary prefixes, appended text and double stamps fail.
  Added read-only `bind-hold --comment-id` to retain the exact PM-established
  comment ID, actor and body digest. A copied replacement marker cannot release.
- **F3:** Removed operator assertion/`attest-session`. Installed bounded Waybill
  captures use `hookhub,transcript`, and successful native collector metadata
  must join original prompt invocation/session/CLI/time and terminal handler
  rows. Claude typed-human main-thread and Codex user-rollout/real Stop rules
  stay explicit; unknown/automation/fixtures/unjoined rows cannot count. Private
  raw hashes and exact-turn identity sets do not attest a session or full day.
- **F4:** Capture freshness remains one hour, but the original turn can occur
  anywhere in the pinned day. The actual CLI accepts a freshly captured hour-one
  turn. No final-hour production-traffic prerequisite remains. Already retained
  prompt PKs supplement recent-only list discovery when source retention permits.
- **F5:** At most three capture attempts per invocation, with durable hashed
  attempt history, unseen/oldest-first rotation and bounded missing-handler
  session tie priority. Actual-CLI tests prove an incomplete candidate cannot
  starve later valid Claude/Codex turns across two invocations. Failed captures
  remain private and visible as safe reason codes, never passing evidence.

### Focused re-verification

- Stdlib suite: **34 tests passed twice**, in 34.809s and 32.801s, actual
  `test_check.py -q` executions.
  Disposable DB, private fake px/git/Waybill and private status endpoint; no live
  board write path in release tests. The additional candidate fixture exposed a
  hash-tie-order assumption in the test; it now asserts unseen-candidate progress
  and both CLI proofs rather than an arbitrary CLI order.
- Latest ephemeral live read-only smoke: **860 target rows**, indexed
  `invocation_recent`, `mode_ro_enforced=true`, `invalid=[]`, private permissions
  true. Exactly three capture attempts produced **two typed-human native-turn
  proofs and one valid graph witness**. Safe outcomes: `native_claude_origin_unknown`,
  `validated`, `waybill_graph_coverage_missing`. **AC6 remained false**: no full
  elapsed/complete window, unresolved invocations, and not all five natural
  terminal handlers proved. Zero missing binary in this short probe is not a
  daily acceptance claim. No raw session/prompt/capture output is published here.
- The disabled manifest retains `--no-release`; timeout is 180s. Installed
  Candybar dry-run reported one planned registration only. No API registration,
  resume, live hold/marker binding, board write, persistent acceptance-window
  initialization, restart, forced traffic, or merge was performed.

### Remaining delivery boundary

Source is ready for **independent re-review**, not activation or ticket closure.
Parent must review/land/read back canonical source, establish a new pinned window
and exact owned hold binding, then explicitly authorize registration and release.
No live complete-day all-five proof or live release receipt exists. Continuity,
source-memory and malicious-local-writer limitations in the historical findings
still apply; none is relabeled successful by the correction.

## Live activation — 2026-11-29, sampler proven; AC6 pending

The sections above describe earlier stages and remain historical. Independent
source re-review approved `ad3296f9fb92ea7e9774847e73c3cad06a802f04`; independent
interpreter-delta review approved exact
`6f6f314809164aba183ea91a17860d7638fcf5bb`. The latter landed via an ordinary
reviewed merge on main at `2409e12e66620b2cb36611dd1bf959e9b32db3ef`.
The integration suite passed **35 tests in 30.251s** using the actual manifest
interpreter. Primary fast-forward preserved the exact 16 unrelated WIP paths;
no stash, reset, primary branch switch or unowned source merge.

### Exact live definition and unchanged window

- Candybar name/id: `bb37-hook-observation` /
  `01a22776-8cbf-7379-8b7b-9987a30209b1`.
- Schedule: **`*/10 * * * *`, UTC**. API readback: enabled, not archived;
  one matching registry row, no duplicate.
- Exec argv: standalone
  `/home/delorenj/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3.14`,
  `-I`, `.candybars/bb37-hook-observation/check.py`, `run`; workdir is the
  canonical Bloodbank primary checkout; timeout 180s.
- Python/SQLite: **3.14.9 / 3.53.1**, exactly the existing config's pins.
  Production `check.py` SHA-256 remains
  `899bee71dbcdf5cd110e1145f06845febd2fb63aef6e166503751c4297747d35`.
- Config SHA-256:
  `d8a12168d17219a534c79142ae8aac70edb027b67057036b7d3e52e8085beee3`.
  Window remains **2026-11-29T13:22:49.317Z–2026-11-30T13:22:49.317Z**,
  precisely 24h, UTC, half-open. No reinit, pin edit or window backdate.
- Initial canonical dry-run planned only the runner delta. After primary
  fast-forward, API already showed the corrected runner while paused. Requested
  explicit `register -n bb37-hook-observation --update --dry-run` and then
  `register -n bb37-hook-observation --update` both reported **unchanged**.
  Definition reconciliation did not enable it. Explicit parent-authorized
  `resume` followed, then one bounded actual manual invocation.

The two earlier failed invocation records retain generic exit 1 and empty stderr;
normal exec stdout was discarded. Their exact historical desk error is unknown.
The separately reproduced system-interpreter mismatch remains documented, not
retroactively assigned to those failures. No credential change was needed.

### Actual terminal invocation and intended effect

`candybar run 01a22776-8cbf-7379-8b7b-9987a30209b1 --wait --timeout 210`
returned success. Registry proof:

| Field | Observed value |
| --- | --- |
| Invocation | `76c7fe4c-d808-4738-b49d-aab020f5f95b` |
| Trigger / result / exit | manual / success / 0 |
| Started UTC | `2026-11-29T13:55:09.323841+00:00` |
| Finished UTC | `2026-11-29T13:55:17.350998+00:00` |
| Runtime | 8,027 ms |
| CPU / peak memory | 2.661941 core-seconds / 230,039,552 bytes |
| LLM tokens / USD | 0 / 0.0 |
| Error / stderr tail | null / null |

Before/after private inventory proved all 13 pre-existing runtime files retained
identical bytes, including config, hold binding, samples and raw captures.
Sample count advanced **2 → 3**; new immutable `samples/000003.json` was recorded
at **2026-11-29T13:55:13.571Z**, containing **463 target-handler rows** and using
`invocation_recent`. Settled interval:
**[2026-11-29T13:30:18.143Z, 2026-11-29T13:53:13.571Z)**.
Watermark advanced to that interval end; **invalid=[]**. Pending invocations
remain unresolved and are retained for revisits, not silently accepted.
Read-only report after completion returned:

| Gate | Value |
| --- | --- |
| exact_24h_elapsed | false |
| complete_interval_coverage | false |
| all_in_window_invocations_terminal | false |
| zero_handler_binary_missing | true (count 0) |
| all_five_native_non_test_terminal | false |
| fresh_joined_graph_waybill | false |
| **ac6_ready** | **false** |

Retained machine-joined terminal counts at that snapshot are codegraph-prompt 2,
code-review-graph-update 10, and zero proven for each other named handler.
Raw counts are not natural-load proof: codex-turn-notify has no rows; graph-prompt
also retains two timeout results, not successful skips. The fresh three-handler
Waybill witness is absent. No release intent or released receipt exists.
A fresh project-scoped read confirmed In Progress, unassigned, triaged+blocked,
the same latest exact owned marker/binding and unchanged other labels. No ticket
comment or board write was made; its owned evidence hold remains.

### Clock and host audit

Required exact command from the Candybar owning checkout:
`uv run candybar doctor --repo . --live --json` — **exit 2, status unknown**.
Repo gate passes. Existing machine findings remain visible and unchanged:

- Violations: `systemd:system:update-notifier-download.timer` and
  `systemd:system:update-notifier-motd.timer`.
- Unknown: `hermes:earshot-pm:b0a35860840f` has external execution without an
  enabled Candybar owner.

None was disabled or absorbed into BB-37 work. Targeted fresh user timer
unit/loaded-timer and crontab probes found no BB-37 competitors; registry query
found one enabled BB-37 job. No new timer, cron entry, polling process, duplicate
schedule, service restart or synthetic hook traffic was created.

**Remaining at the manual-run snapshot:** sustained sampling is now scheduled,
but manual terminal proof is not a first scheduled-fire claim or AC6 acceptance.
Preserve the existing window/evidence. At/after **2026-11-30T13:22:49.317Z** measure
full-window gates with the exact manifest interpreter and `report`; only all gates
plus fresh bound live guards permit the supported one-label release. Missing
natural Codex traffic, unresolved invocations or absent graph witness must remain
false, not a new empty hold/reclassified success. No ticket closure is authorized.

### First scheduled fire — retained while activation audit was published

The existing single Candybar clock fired naturally at 14:00 UTC; no additional
manual invocation, polling loop or schedule was created to obtain this evidence.
API readback:

| Field | Observed value |
| --- | --- |
| Invocation | `28a861a0-e23e-5469-a723-0b7a4338b3aa` |
| Trigger / result / exit | scheduled / success / 0 |
| Started UTC | `2026-11-29T14:00:03.097332+00:00` |
| Finished UTC | `2026-11-29T14:00:17.825377+00:00` |
| Runtime | 14,727 ms |
| New immutable sample | `samples/000004.json` |
| Sampled UTC | `2026-11-29T14:00:11.659Z` |
| Settled interval | `[2026-11-29T13:53:13.571Z, 2026-11-29T13:58:11.659Z)` |
| Target-handler rows / pending invocations | 289 / 409 |
| Index / invalidation | `invocation_recent` / `[]` |

Read-only post-fire report: **fresh_joined_graph_waybill=true** and
**zero_handler_binary_missing=true (0)**. The other four gates remain false:
exact elapsed day, full interval coverage, all in-window invocations terminal,
and all five proven natural non-test terminal handlers. Joined counts are now
codegraph-prompt 6, code-review-graph-status 1, code-review-graph-update 52;
claude-notify/codex-turn-notify still have zero proven natural terminal rows.
Codex raw terminal count is also zero. **AC6=false**; no release intent/receipt.
This later valid graph witness does not relabel the earlier absent-witness
snapshot or erase retained graph timeouts.

The canonical doc fast-forward encountered a newly created unrelated
`runtime/bb72-activation/activation-result.json` from concurrent work. The older
whole-status guard consequently reported status/file-set drift. A focused
byte comparison confirmed **all original 16 WIP paths unchanged**, with that one
new unrelated path added. It was not read into source, edited, ignored, staged,
or removed. All activation publication remains scoped to the BB-37 desk.

## Observer recovery candidate — 2026-12-06, not live

### Present diagnosis (not inferred historical stdout)

With the exact registered Python 3.14.9 / SQLite 3.53.1 interpreter, `check.py
report` returned `{"ac6_ready": false, "error": "ledger_budget", "release": "none"}`
and exit 1. Read-only inventory counted **376 samples / 134,271,777 bytes**,
54,049 bytes over the unchanged **134,217,728-byte** limit. Of those samples,
234 had identical `lo` and `hi`; the final three each repeated 421 safe rows
and 1,434 pending invocations at an already-complete watermark. The last retained
sample was `000376.json`, sampled **2026-12-02T05:10:02.802Z**. It retained no
invalidation but still had unresolved work. Current read-only PK lookups for all
1,434 pending identities returned no rows, so terminal coverage cannot now be
reconstructed from the live journal. No release intent or release receipt exists.

Candybar readback at the diagnostic snapshot showed one enabled ten-minute UTC
job, 997 invocations / 624 failures, exact existing runner/workdir, and recent
scheduled exit 1 with no stderr tail. It did **not** retain stdout, so the current
reproduced error is not assigned retroactively to any specific historical fire.
The old 2026-11-29/30 window remains private and unchanged, not a passing AC6.

### Source candidate and invariant boundaries

- Isolated branch `fix/bb37-observer-recovery` from exact origin/main
  `a2cc166731084bf12f259f723e96da667fdeda0b`; shared main/unrelated dirt untouched.
- Canonical safe-row digests suppress unchanged overlap copies. Unknown-reason
  hashes stay part of identity; changed terminal receipts remain retained and
  permanently invalidate the reconstructed view. Canonical rather than Python
  equality also distinguishes JSON `false` from `0`.
- Pending-set replacement is retained only when changed. Omission inherits the
  previous set; every original unresolved invocation still receives an exact PK
  identity revisit even when no target was previously selected. Real late
  terminal selection clears pending; pruning/reuse invalidates rather than
  silently certifying a quiet pass.
- Post-end range/overlap, source-pin, pending and PK continuity checks remain.
  A genuinely unchanged settled pass does not append; new anchors still create
  small continuity checkpoints. Late in-window rows and terminal mutations are
  retained. All six existing readiness gates, native provenance, Waybill
  freshness/three-handler joins and guarded single-label release are unchanged.
- Every immutable write checks projected per-collection file count and exact
  encoded bytes including newline **before O_EXCL creation**. Limits remain
  1,200 files / 128 MiB and 16 MiB per file. A refused append cannot push an
  initially readable ledger over its limit. External Waybill capture keeps its
  existing two-file/32-MiB conservative reservation. No compaction, cap increase,
  data deletion, old config/binding change or automatic reset is implemented.
- Manifest candidate adds explicit `--runtime
  .candybars/bb37-hook-observation/runtime-20261206`; the whole directory is ignored
  by desk-local `.gitignore`. Default historical `runtime/` is unchanged. No such
  new live runtime has been initialized or bound, and no definition was synced.
  Changed source deliberately refuses old config via `desk_version_changed`.

### Verification performed

- Exact pinned interpreter: **47 tests passed in 18.065s** (final source).
- System `/usr/bin/python3`: **47 tests passed in 17.850s** (final source).
- AST comparison against the base confirms only `collection_budget`, `immutable`,
  `load_samples`, `sample_once` and `view` changed; readiness/provenance/Waybill/
  hold-release/run/main implementations are unchanged.
- Candidate `check.py` SHA-256:
  `3da2bf99e5d7b3039696856fb898732b3ef0f17b34e3de9bd7ed14f7ad482daa`.
- Existing suite includes real private subprocess entrypoints for natural-origin
  refusal, joined/fresh Waybill validation, supported one-label release,
  contention, changed hold/actor/state, postwrite human change and lost-response
  readback. No live provider or native traffic was used.
- Twelve additional tests cover unchanged post-end byte preservation (including
  at exact budget capacity), overlap/pending deltas, a real SQLite pending-to-
  terminal transition with newly selected handler, pruned pending after end,
  post-end late insert/continuity gap, unknown-reason terminal mutation,
  canonical equality, byte/file append boundary refusal, unchanged all-six CLI
  readiness/no-release binding, distinct ignored runtime, and old-code refusal.
- Private negative control loaded the original observer directly from base Git
  objects beside the new tests: **all five selected regressions failed as
  expected** (post-end append, repeated overlap/pending, canonical mutation,
  projected byte cap, projected file cap). No repository rollback was used.
- `git diff --check` passed; `git check-ignore -v --no-index` resolves new config
  and nested Waybill probes to desk-local `/runtime-20261206/`.

### Parent handoff — independent review still required

This is an unactivated local source candidate, not delivered sustained observation
or acceptance. Parent reviews the exact candidate commit before ordinary landing;
worker does not push/merge. Before landing changes the live script, parent must
coordinate the existing single clock and retain the old runner locally for
historical readback. Do not edit old pins/evidence to read them with new code.
After review/landing and safe current source/service pins, parent may establish a
new **non-backdated** exact 24h window in the ignored explicit runtime and bind its
own exact hold, then reconcile/read back/resume the same Candybar. Natural traffic
for all five, zero missing-binary, complete terminal coverage and fresh joined
Waybill remain mandatory. Stuck receipt repair belongs to BB-38, not a weakened
observer gate. No init, bind, schedule/board write, service restart, notification,
generated production traffic, push or merge occurred in this candidate task.
