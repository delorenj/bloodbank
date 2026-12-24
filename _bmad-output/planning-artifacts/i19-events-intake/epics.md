# Bloodbank I-19 / I-20 component plan

Owner: bloodbank-pm. Epic: [BB-96](https://plane.delo.sh/33god/browse/BB-96/).

Build ticket-bound intake once for the existing native-hook path, not a second publisher or binding authority.

## Governing settlement

The December 23 desk direction supersedes this plan's earlier private-contract and peer-approval gate. Build against [krebs-i19-authority/3](https://github.com/delorenj/33GOD/blob/538b0a1/krebs/_bmad-output/planning-artifacts/i19-lineage-binding/authority-contract.md), vectors `krebs-i19-authority/3-vectors/1` (§9). The [Bloodbank contract answer](contract-answer-r3.md) pins the six allocations and division of work. No re-approval round is required. Defects are comments on the owning ticket and 33GOD-195, citing the contract section; Krebs owns a subsequent contract revision.

Root outcomes: [33GOD-193](https://plane.delo.sh/33god/browse/33GOD-193/) (I-19) and [33GOD-194](https://plane.delo.sh/33god/browse/33GOD-194/) (I-20). The board owns current state; this file defines scope, not a status ledger. Earlier local-only evidence and BB-98's fixture packet are not published or copied here.

## Responsibilities and boundaries

- Bloodbank owns canonical naming, validation, schemas and faithful signed ingress. A registered schema is not a running producer.
- Krebs owns durable lineage, coherent cuts, bindings and start decisions. Plane and the authority never share a transaction.
- Pilot owns provider effects and native activity evidence. A webhook integration actor is not the editor, and a matching end state is not an operation receipt.
- BB-33 / ASM owns certified harness, native session identity, process incarnation, per-session `turn_seq` and prompt `submitted_at` under r3 §5.1–5.2.
- PJangler owns declared project/board context; gateway and Candystore own request-to-attempt identity, attribution and accounting. Holocene renders explicit complete/pending/unknown results.
- Preserve BB-44, PX-30, PX-36, CANDYS-76 and all named owner holds. BB-33 retains BB-32/BB-37 prerequisites. No live deployment, restart, paid calls, new recurring clock, production cleanup or live fixture publication is authorized by this plan.
- PM accepts/orders; Krebs alone starts implementation. Workers use isolated lanes, independent specification and quality review, and ordinary authorized source delivery without asking again whether they may commit or push.

## Stories and acceptance

Estimates are own-work Fibonacci points; existing XS/S/M/L/XL compatibility estimates are not a delivered numeric-estimate migration. The original eleven scopes total 47 points; the separate report allocation below adds 3 points, for 50. Existing work is reused, not re-created.

### 1.1 — BB-97: Allocate the settled ticket event contract (5 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-97/)

1. Add `ticket` to event-naming §6 and `ALLOWED_DOMAINS`; add §7 pairings `provenance`, `lineage`, `binding`, `start_decision`, `parent`, `state` and matching validator enforcement. Preserve `crank.binding` compatibility.
2. Deliver the six §4 schemas listed in the contract answer, extending the existing CloudEvents base. Pin fields, type/subject, revision metadata and ordering keys; do not build another authority store or publisher.
3. Exercise positive/negative fixtures, missing/null/value parent assertions, qualified identity, coherent cut vectors and binding intervals. Run focused tests and `mise run smoketest:schemas`, then independent specification/quality review and verified source landing.
4. Close only with delivered mapping evidence; release downstream work from this contract prerequisite only. Allocation implementation is moved here from BB-102 by the settlement; do not create a competing schema worker.

### 1.2 — BB-98: Characterize existing evidence offline (3 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-98/)

Retain the existing source-pinned offline handback, independent findings and explicit capture gaps. Its local-only/no-publication restriction remains. No duplicate historical audit, fixture rerun or runtime claim is implied by adopting the work.

### 1.3 — BB-33: Certify native ASM identity and turn order (5 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-33/)

1. Preserve true forwarded/direct caller identity with PID/start-time reuse protection; never substitute the hub PID.
2. Preserve native session/correlation metadata through hooks and sweeps. A true session end goes gone; a turn-only Stop preserves a live interactive agent. Shared gateway/router liveness is not per-profile execution evidence.
3. Supply r3 §5.1–5.2's certified harness, `native_session_id`, `session_incarnation` (`pid:process start time`), monotonic per-binding `turn_seq` and prompt `submitted_at`. Missing certification is explicitly unknown, not a synthetic identity.
4. Preserve the existing BB-32/BB-37 sequencing and isolated Redis requirements. Any separately authorized live cleanup is exact-key, independently verified and not widened by I-19.

### 1.4 — BB-100: Bound intake attempts and recover uncertainty (5 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-100/)

Persist verified opaque operation intent before an injected effect; serialize concurrent identical attempts; reconcile lost responses with the same operation identity before retry. Missing identity skips rather than using cwd or text as a key. Callback failure/startup failure/timeout returns a bounded fail-open result. Pending orchestration is not a second binding store. Tests make no provider, lifecycle, model or bus effects. Reuse the existing delivered helper rather than reimplement it.

### 1.5 — BB-101: Produce native parent and state observations (3 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-101/)

1. Produce both `bloodbank.ticket.parent.observed` and `bloodbank.ticket.state.observed` through the existing signed Plane ingress after BB-97 allocation.
2. Preserve parent absent/null/value distinctions, qualified ticket identity, native activity/editor, provider update evidence and observed from/to state name/group. `actor_member_uuid` comes from the activity record, not the webhook integration identity. Include native estimate-edit observations requested by r3 §4; its estimate payload field is unspecified, so report that section defect without inventing a wire field or reopening approval.
3. Keep activity/occurrence/delivery/envelope identities distinct on duplicate, late and incomplete inputs. Do not invent a historical before-image from the latest issue snapshot or authorize a revert from missing evidence.
4. Krebs alone reconciles lineage and native starts. BB-44's separate lifecycle/original-command scope and shared-normalizer predecessor stay intact; no second emitter or live activation.

### 1.6 — BB-102: Verify and carry the allocated authority facts (5 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-102/)

Build on BB-97's landed allocation, not a second naming/schema implementation. Cover provenance/lineage/binding/start facts with exact source paths, incarnation/operation/revision, complete old/new root vectors and native binding interval/predecessor evidence. Keep request identity separate from delivery. Exercise duplicate/conflict/missing-source compatibility vectors and privacy boundaries. Fixtures prove compatibility, not implemented Krebs authority or native certification. No second publisher/history store.

### 1.7 — BB-103: Resolve session context and warn once (3 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-103/)

Use the accepted read-only PJangler context and BB-100 helper. Resolve qualified project/provider/workspace/board identity without enroll/reindex/repair. Distinguish no project, no board, Trello, out-of-workspace, stale, conflict and unavailable, warning once and continuing. Explicit refs/prior bindings survive lack of a default board. Same-cwd sessions remain distinct; missing native identity is unsupported rather than fabricated.

### 1.8 — BB-104: Link, create a child or ask on first prompt (5 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-104/)

Apply explicit ref, verified held dispatch/claim, then bounded board-first/workspace Jev candidates including none. Link any open ticket for attribution; create a child only under an eligible parent; otherwise ask one root question with verifiable directive evidence. A Crank tag anywhere in the raw prompt never authorizes a human root. Repeated callbacks/uncertain creation reconcile the same native operation before another effect. Show one concise outcome, fail open and never transition lifecycle state. Tests are injected, not paid/live calibration.

### 1.9 — BB-105: Preserve effective thread bindings (5 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-105/)

Use Krebs lookup through resume/continue/compaction/restart and ticket closure without rerunning matching. Mentions do not rebind; stale headers do not override verified intent. Corrections use predecessor CAS and next native turn; prior turns/as-of revisions remain reproducible. Late verified child edges inherit eligible intervals without overriding explicit child bindings. Missing native order stays unknown. Candystore owns provisional recomputation and direct explicit requests do not silently move.

### 1.10 — BB-106: Report per-harness readiness (5 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-106/)

Run an isolated matrix for Claude Code, Codex, OpenCode, Kimi, Gemini and Hermes, distinguishing unsupported capabilities from passing cases. Cover first prompt, repeated callback, resume/compaction, same-cwd concurrency, late child binding, explicit override, missing identity, correction and fail-open. Compare real accepted identity/consumer interfaces where available; fakes prove only bounded semantics. Route repairs to existing BB-50/56/57/64 owners. Report SM-6 denominators, SM-7 corrections, warm latency and calibration as unmeasured until authorized observations exist. No fleet/live-cutover claim from fixtures.

### 1.11 — BB-107: Add Pi through canonical hooks (3 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-107/)

Inspect the real Pi extension hooks before mapping native start/prompt/session/child/order fields. Update the canonical master/adapter only, regenerate with `hooks:sync`, and pass `hooks:check`. Reuse the readiness matrix; no hand edits of generated projections or second recorder. Pi is not fully supported until its required native/gateway joins are proven. No install or paid calls are implied.

### 1.12 — BB-112: Allocate the revisioned Grolf report fact (3 points)

[Ticket](https://plane.delo.sh/33god/browse/BB-112/) · [Bounded contract answer](report-schema-allocation-r1.md)

1. Add one provider-neutral value-report fact/schema and its naming/pairing tests, separately from the six settled r3 facts. Grolf/33GOD-209 remains producer; CANDYS-97 remains projection owner. Company-report lifecycle and legacy effort annotations are not substitutes.
2. Preserve supported grade versus missing versus abstention, separate honesty/evidence/cross-project findings, original completion occurrence/time and fixed 24-hour deadline, stable report/event identity, append-only root-wide source revision/current ordering and reopen history.
3. Pin duplicate-equality/conflict handling before archive dedup and uncertain publication reconciliation using the same retained envelope. Late/out-of-order/ambiguous inputs never reset the deadline or fabricate a current/operator grade. Record exact producer/consumer compatibility dispositions without another global contract or duplicate implementation.
4. Cover the allocation's offline vectors, focused tests, `mise run smoketest:schemas`, independent specification/quality reviews and verified remote-main source delivery. No live reports, model spend, deployment, registry upload or new clock. Source-contract proof does not replace actual producer/projection acceptance.
5. Follow BB-97 on shared naming/validator paths; do not lift its build-launcher hold or named downstream holds. The new allocation blocks 33GOD-209 and relates to the I-19 root and CANDYS-97; it does not wait on those consumers' full implementation or introduce a reverse dependency.

## Sequencing and delivery

Existing directional relations remain authoritative: BB-97 precedes BB-101..107; BB-44 precedes BB-101; BB-100 precedes BB-103; BB-103 precedes BB-104; BB-33/102/104 precede BB-105; BB-101/102/105 precede BB-106; BB-106 precedes BB-107. Do not turn those technical dependencies into a renewed peer-approval requirement. Once those predecessor and owner holds permit dispatch, implementation uses r3, with isolated substitutes where appropriate. Substitutes never bypass the BB-97 allocation gate or other existing holds; actual integration proof remains explicit.

Every created story has its I-19 root relation and BB-96 membership; I-20 stories also relate to 33GOD-194. Reuse these relations instead of duplicate tickets. A CLI epic-endpoint refusal is not permission to mutate a provider directly.

Delivered means required checks and independent review passed and owned commits are verifiably on the owning repository's remote target. A plan, candidate or queue transition is not schema delivery or runtime activation. Preserve unrelated shared-checkout edits and local-only artifacts throughout.

Decision basis: Dogfood the Platform (§2), Build LEGO, Not Statues (§3), and `belsky-doctrine`: one registered fact family serves all I-19 producers/consumers without adding another authority.
