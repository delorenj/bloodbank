# BB-37 observation desk audit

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
