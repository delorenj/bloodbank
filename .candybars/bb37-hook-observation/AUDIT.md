# BB-37 observation desk audit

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
