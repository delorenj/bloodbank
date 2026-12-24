# I-19 revisioned value-report allocation — r1

Allocate the report seam once for every eligible human-root completion; Grolf is the first and only report producer, not a new reporting service.

Owner: bloodbank-pm. Allocation story: [BB-112](https://plane.delo.sh/33god/browse/BB-112/). Producer: [33GOD-209](https://plane.delo.sh/33god/browse/33GOD-209/). Projection: [CANDYS-97](https://plane.delo.sh/33god/browse/CANDYS-97/). Component epic: [BB-96](https://plane.delo.sh/33god/browse/BB-96/).

## 1. Disposition and evidence boundary

Bloodbank accepts this **bounded design allocation and its source-delivery work**, not a claim that a schema, publisher, projection or live report exists. `bb-i19-value-report/1` is this additive report contract identifier. It does not revise or reopen `krebs-i19-authority/3`; [the settled six-fact mapping](contract-answer-r3.md) remains unchanged.

The December 24 intake checked all 111 then-listed Bloodbank tickets, the plausible BB-53/BB-97 scopes, remote-main schema inventory and `bb contract --json`. No accepted revisioned value-report mapping was found within those checked sources. `reporting.report.completed` is a company-report composition/archive/delivery fact; `llm.task.annotated` is legacy effort annotation. Neither represents the required report semantics, and neither is widened or aliased here. r3 §4 allocates only provenance, lineage, binding, start decision, parent and state facts.

Normative report behavior comes from the [landed 33GOD-201 rubric](https://github.com/delorenj/33GOD/blob/a61bc242c29fe15c93fa9aa1d1aa902d6413deb0/krebs/_bmad-output/planning-artifacts/i19-lineage-binding/value-report-rubric.md), especially “Evidence sheet,” “Apply the grade” and “Completion, missing and revisions.” This allocation preserves abstention, not just successful grades.

BB-112 is separate from BB-97's six-schema implementation. Its naming/validator edits follow BB-97 to avoid file collisions, not to reopen approval. Grolf and Candystore retain their existing stories; their exact producer/projection compatibility dispositions must refer to this committed revision, not an unreadable checkpoint. Neither peer acceptance nor execution of the vectors below is asserted by this document. A bounded incompatibility is returned on BB-112 with a section number; it is not another global agreement round.

## 2. Allocated address and ownership

These are **implementation targets**, not an available publishing route:

| Item | Allocation |
| --- | --- |
| Fact | Grolf recorded an immutable revision of its assessment or an explicit missing/abstention disposition |
| CloudEvents type | `bloodbank.ticket.value_report.recorded` |
| NATS subject | `bloodbank.evt.ticket.value_report.recorded` |
| Schema file | `schemas/bloodbank/ticket/value_report.recorded.json` |
| Schema identity | `https://33god.dev/schemas/bloodbank/ticket/value_report.recorded.json` |
| First schema revision | `schemaref = bloodbank.ticket.value_report.recorded.v1`; `dataschema = apicurio://holyfields/bloodbank.ticket.value_report.recorded/versions/1` |
| Ordering bucket | `value_report:<root_key>` |
| Producer | Grolf's existing workflow under `krebs/value-report`, owned by 33GOD-209 |
| Consumer | Candystore report projection owned by CANDYS-97; Holocene owns the queue/presentation |

BB-97 first adds domain `ticket`. BB-112 adds only the `ticket` / `value_report` pairing, this schema and focused tests/documentation. `recorded` already exists in the event action allowlist. Do not put Grolf, repo identifiers or contract/schema versions in address tokens. Extend the existing CloudEvents base; retain required producer/service/domain/kind, actual producer actor, correlation/causation, schema metadata and ordering key. Preserve the canonical builder's subject convention. Envelope `source` identifies Grolf's existing publishing boundary, and its exact value must be pinned by 33GOD-209 before producer compatibility is claimed; do not substitute Bloodbank PM's decision-event identity.

## 3. Required data mapping

Unless stated nullable, fields are required and non-null. Opaque identities are nonempty strings; native UUID-bearing keys must validate against r3's qualified identity format. Revision counters are positive integers. UTC instants use RFC 3339 with a single normalized representation in the producer's retained event. The implementation must enforce cross-field invariants in contract tests where JSON Schema alone cannot express them.

| Data path | Type / meaning |
| --- | --- |
| `contract` | Constant `bb-i19-value-report/1` |
| `root_key` | Immutable `plane:<workspace_uuid>:<issue_uuid>`; a display alias is never identity |
| `report_id` | Grolf-assigned stable UUID for this root and original completion occurrence; persisted before generation/publication |
| `completion` | Object described below; retained unchanged across retries and revisions of that occurrence |
| `source_order` | `{incarnation, revision, predecessor_event_id}`; Grolf-owned root-wide order, not the lineage revision |
| `supersedes_event_id` | Previous disposition for this same report occurrence, or null for its first revision |
| `rubric_ref` | Immutable rubric revision/reference; the initial mapping uses the landed rubric linked above |
| `lineage` | `{workspace_key, incarnation, revision, root_rev, snapshot_ref, status}`; `status` is `complete`, `pending` or `unknown`; unresolved revision/ref values are explicit null, never substituted head |
| `eligibility` | `{status, evidence_refs, reason}`; `eligible`, `pending` or `unknown`; reason null only when eligible; only qualified human-root and completion evidence establishes eligibility |
| `status` | `graded`, `missing` or `abstained` |
| `grade` | Integer 1–5 only for `graded`; null for `missing` and `abstained` |
| `assessment` | Structured findings below, required for graded/abstained and null only when no assessment could be made |
| `gap` | Null only for graded; otherwise `{reason_code, reason, accountable_owner, next_step, next_check_at}`; next_check_at may be explicitly null when unknown, with the reason explained |
| `attempt` | `{attempt_id, attempted_at}` or null when none; an attempt does not change completion identity/deadline or count as a new report |
| `as_of` | Source observation bound for the assessment, not publication time or an ordering authority |
| `recorded_at` | Grolf's immutable revision recording time, not a current-selection key |
| `correction_reason` | Null only for the first disposition of an occurrence; later changes retain an explicit reason, including late evidence, missing-to-report recovery or corrected cut |

`completion` contains `occurrence_ref`, `completed_at`, `due_at`, `evidence_refs`, `predecessor_occurrence_ref`. Each occurrence coordinate is `{source: "plane", workspace_key, root_key, activity_id}`: workspace and root use r3 qualified keys, and `activity_id` is the opaque native move-activity identifier without an invented delimiter. The source-planned [PX-59 overlay](https://github.com/delorenj/pilot/blob/c95dc29842b596f50f294687ece5beeab1bcf17f/_bmad-output/planning-artifacts/i19-provider-lineage/epics.md) specifies a verified human root, completed-group state, move activity id and native actor, not a delivered callable/result shape. This object is the Bloodbank carrier mapping, not a claim that PX-59 currently returns it or that matching strings prove a genuine completion. The native actor and claim limits remain in qualified completion evidence. Both occurrence coordinates must bind the envelope root/workspace and cannot identify the same activity. `completed_at` is the original occurrence's time; `due_at` is exactly that time plus 24 hours. Report timestamps use UTC `Z` with zero to six fractional digits, so no precision is silently discarded. `predecessor_occurrence_ref` is null for the first occurrence and identifies the previous completion after an evidenced reopen otherwise. Completion evidence references carry source, stable coordinate, source revision when available, and what it proves. An uncertain occurrence is not permission to mint another report ID or deadline; preserve the prior record and surface the ambiguity for Grolf reconciliation.

`source_order.incarnation` identifies Grolf's existing durable report-order authority, not the Krebs lineage incarnation. Within a root and incarnation, `revision` increases by one per immutable disposition, across completion occurrences, with allocation and predecessor capture serialized in the existing producer state. `predecessor_event_id` is null only at revision 1. A restore or lost order cannot restart revision 1 under the old incarnation. A changed incarnation remains unknown for head selection until Grolf supplies an explicit retained continuity/recovery disposition accepted by the projection owner; this allocation does not invent that recovery implementation or let timestamps bridge epochs.

`assessment` retains these **separate** dimensions:

- `outcome`: supported positives, negatives, limitations, selected anchor and adjacent-anchor explanation; null anchor when abstaining.
- `estimate_honesty`: finding `supported`, `concern` or `unknown`, with pre-spend/current/revised estimate evidence and coverage. It is not the value grade and never infers intent from spend/point ratios alone.
- `spend`: coherent window/cut/attribution and usage revision references, explicit/inferred known subtotals and unattributed/unknown coverage, without allocating unjoinable cost or treating missing USD as zero.
- `reverts`, `defects`, `use`: each has an explicit observed/supported-inference/unknown finding, citations, selection window and coverage; absent searches are not zero.
- `cross_project_effects`: separately cited affected projects, contrary evidence and unknowns; registry presence is scope, not adoption or benefit.
- `evidence_refs`: stable source-qualified coordinates, versions and claim limits; snapshot representation/digest only when actually retained, with redaction/truncation/retention gaps explicit. Do not include secrets, private raw commands or filesystem paths as substitutes for retrievable citations.

The implemented nested definitions are in `schemas/bloodbank/ticket/value_report.recorded.json`. `rubric_ref` is pinned to the exact landed initial rubric commit linked above, not an unversioned alias. Spend carries separate `explicit` and `inferred` `{state, usd, coverage, evidence_refs}` subtotals; known USD is a nonnegative decimal string and requires citations, unknown USD is null, never zero by default. Window, cut, attribution, usage revisions and remaining unknown coverage stay distinct. Observed/inferred findings and supported/concern estimate findings require citations. Shape and citations do not prove the claims are true. These definitions do not introduce a scoring algorithm.

## 4. Missing, abstention, due time and reopening

- `graded` requires eligible completion/root evidence, complete pinned lineage for claims relying on it, a supported integer grade and matching outcome anchor. Other named evidence dimensions can remain explicitly unknown. No operator grade or derived hindsight value is authored by this fact.
- `missing` means no supported report is available, with reason/owner/next step and grade null. Reasons distinguish unavailable eligibility/cut/source evidence, model or production failure and unavailable publication/projection evidence. Before the due boundary this may be pending recovery; at and after it missing remains visible and late, not successful or silently omitted.
- `abstained` means Grolf assessed available evidence but cannot distinguish a supported grade. Preserve the assessment, uncertainty and precise evidence needed; grade null is not 1 and not a successful graded report. It satisfies disclosure of the missing-grade reason, never claims a graded outcome.
- Deadline is fixed by the original source completion, not first ingest, model start, retry, report revision, delivery or projection time. A late supported report can replace the current missing disposition while retaining the original missed-boundary history. Candystore derives late/on-time from retained original due time and actual evidence of exposure; a producer timestamp alone does not prove timely user-visible delivery.
- A missing event is not proof no report was committed. If a publisher cannot reach Bloodbank, it retains its uncertain attempt; Candystore may show “publication/projection unknown” from the known eligible completion, but must not impersonate a Grolf-authored missing fact. CANDYS-97 owns that read-side distinction with Holocene, not a second publisher.
- Reopen retains every prior report/operator grade/attempt/missing entry. An evidenced later completion gets its own occurrence/report ID and original deadline, linked to its predecessor, under the same root-wide source order. Duplicate or ambiguous completion notifications never create a new occurrence or move the clock. A report does not close, reopen, grade or dismiss a ticket/queue item.

## 5. Current selection, duplicates and uncertain publication

1. Grolf persists report identity, source revision, complete serialized envelope and event ID atomically with its existing report publication intent, before sending. This is a requirement for 33GOD-209, not a second history store in Bloodbank. Same attempt replay uses the **same exact retained envelope and ID**, including original time/correlation/causation. Generation must not rerun just because an acknowledgment was lost.
2. A semantic revision receives a new source revision/event ID; all earlier revisions stay immutable. Delivery attempts, broker sequence numbers, wall-clock time, grade magnitude and schema revision do not order reports. A correction never edits bytes under an old event ID.
3. CANDYS-97 retains deduplication and source-order coordinates separately. An identical `(source,id)` replay and identical logical `(root_key,incarnation,revision)` content are no-ops. Equality/conflict checks use the retained original event bytes, not JSON reserialization; a delivery wrapper is transport metadata, not report content.
4. Different content under the same event identity or logical revision is a conflict, never last-write-wins or an extra report. CANDYS-97 must compare/retain or explicitly surface conflict **before any archive path that drops duplicate IDs**; archive `ON CONFLICT DO NOTHING` is not evidence that divergent duplicates were detected. If that capability is absent, report source compatibility stays unproved with its actual owner; do not infer acceptance from a silent drop.
5. The one current root report is the highest contiguous, verified Grolf source revision in the accepted incarnation and predecessor chain, including a missing/abstained disposition when that is newest. An older arriving revision is history only. A revision gap, two competing predecessor children, incarnation ambiguity, uncertain completion identity or conflicting bytes makes head/current **pending or unknown**; retain the last verified report as historical, not an asserted fresh head. A delayed prior-completion report cannot displace a later completion by timestamp; occurrence succession and the source chain must agree. “One current” is a projection, never a mutable boolean on competing events.
6. A successful strict publication PubAck proves broker acceptance only. A lost answer leaves publication unknown; reconcile the exact saved event through source-qualified committed Candystore readback and retained publication receipt before another attempt, or replay the same envelope idempotently. Empty/failed readback never proves noncommit and never permits a new report/revision/model call. Projection/current visibility requires its own readback; a broker ack alone cannot satisfy 33GOD-209's live acceptance.
7. No new polling/schedule owner: bounded retries run within the existing invocation; existing authorized execution owns future recovery. This allocation installs no clock and authorizes no live report, backfill, paid call or deployment.

## 6. CANDYS-97 projection contract

This is Bloodbank's allocated input contract for the existing consumer story, **not a Candystore-authored acceptance or implemented endpoint**.

| Input | CANDYS-97 responsibility |
| --- | --- |
| root + completion coordinates | Join only accepted human-root/completion overlay; retain original occurrence, completed_at, due_at and reopen succession |
| report_id + source_order + supersession | Append immutable history, deduplicate, detect conflicts before dropping duplicates, expose at most one verified current head with pending/unknown distinction |
| status/grade/assessment/gap/attempt | Preserve report, missing, abstention and lateness separately; expose reason, owner, next action and original attempt/deadline history |
| evidence, cut and rubric references | Preserve reproducibility/coverage limits; unavailable facts stay unknown rather than mixed-head success |
| separate operator grade facts | Never read Grolf actor/grade as operator authentication. Report-only is provisional with no hindsight value; operator-only equals that grade; both use 2/3 operator plus 1/3 supported Grolf and flag absolute grade differences of at least two. Missing/abstained reports contribute no fabricated grade. Keep both grades visible. |
| root lifecycle / Holocene queue | Value never changes or gates lifecycle; reporting does not dismiss or expire the queue. Holocene remains queue/UI owner. |

Candystore PM must record a clause-specific compatible mapping or concrete counterexample to §§3–6 on CANDYS-97, linked to its committed answer in its own repository. Grolf must pin source identity/order persistence/reconciliation against §§2–5 on 33GOD-209. These are bounded implementation compatibility handoffs, not new operator permissions or r3 re-approval. BB-112 does not wait for CANDYS-97's entire implementation; source allocation and later live integration remain different gates. No reverse dependency from BB-112 to 33GOD-209 or CANDYS-97 is introduced.

## 7. Required offline contract vectors

These are acceptance specifications, **not executed test results**:

| Vector | Expected result |
| --- | --- |
| VR01 supported report | Qualified eligible root/completion, pinned cut, grade 1–5 and separate findings pass; wrong type/kind/subject or malformed identity fail |
| VR02 missing / abstention | Both require null grade and gap with owner/next step; abstention retains evidence/assessment; null, 0, 6, fraction or boolean is never a graded 1–5 value |
| VR03 original deadline | Duplicate notification, retry, late ingest and corrected evidence keep the exact occurrence/completed_at/due_at; invalid 24-hour calculation fails |
| VR04 replay and equality | Ack-lost replay uses the saved original event ID/bytes; no second model/report/revision, no extra grade or cost from delivery duplicates |
| VR05 conflicting identity | Same `(source,id)` or logical revision with different bytes is surfaced as conflict before archive dedup; cannot silently overwrite current |
| VR06 source order | r2 before r1 is pending until its chain is complete; r1 arriving after verified r2 cannot replace it; equal timestamps do not order; predecessor fork or epoch uncertainty makes current unknown |
| VR07 reopen | Earlier occurrence and operator grade remain retained; new evidenced completion has a new occurrence/deadline under root-wide order; ambiguous occurrence creates neither |
| VR08 missing then late graded | New supported revision preserves the original missed-deadline history; producer recorded_at is not proof of on-time projection |
| VR09 projection boundaries | Report-only provisional/no value; operator-only 4 stays 4; operator 4 + Grolf 2 yields 10/3 with discrepancy flagged; missing/abstained never supplies an operator grade or dismisses the queue |
| VR10 unavailable evidence | Pending/unknown cut, completion or order cannot yield a verified current graded report; unavailable readback is not noncommit or a successful live report |

BB-112's completion gate is focused contract/vector tests, `mise run smoketest:schemas`, independent specification and quality reviews and verified reviewed source on `origin/main`. 33GOD-209 and CANDYS-97 own actual producer/projection proof; source fixtures do not satisfy their live acceptance. Existing BB-44/PX-30/PX-36/CANDYS-76 and BB-33 owner holds stay intact. BB-97's build-launcher blocker stays with its existing owner; this turn neither repairs it nor claims it resolved.

## 8. BB-112 bounded peer dispositions

Grolf's [producer disposition at 07fd853](https://github.com/delorenj/33GOD/blob/07fd853de1988949e5c7c383d2ae5bcb4770776f/krebs/_bmad-output/planning-artifacts/i19-lineage-binding/value-report-producer-disposition-r1.md) accepts §§2–5 as design, pins `source=hermes://agent/33god-pm`, `producer=hermes-agent:33god-pm`, `actor.agent_id=33god-pm`, and identifies 33GOD-209's absent durable ordering and retained-envelope publisher as implementation gaps, not a reverse blocker. No live compatibility is asserted.

Candystore's [CANDYS-97 disposition at a4605e8](https://github.com/delorenj/candystore/blob/a4605e8d8c88dedc1b6845c86d61d9d0f60d76f5/_bmad-output/planning-artifacts/i19-spend-evidence-contract/report-allocation-response-r1.md) accepts the bounded mapping but identifies C97-RP1/RP2. **RP1:** a verified newest missing/abstained disposition is the head; older grades are history only. With a valid operator grade, current value is operator-only; if head is unresolved, current value is unknown. An attempted retry alone is not a new missing disposition or an invalidation of a supported report. **RP2:** exactly one original serialized UTF-8 event envelope, source and ID are retained per logical revision; changed bytes, including different JSON serialization, are conflict even if decoded values agree. A delivery wrapper is excluded. No canonicalization or JSONB reconstruction establishes original bytes. The current archive's conflict/byte retention and producer's outbox remain unproved; these clarifications do not implement them or lift any hold.

Decision basis: Dogfood the Platform (§2), Build LEGO, Not Statues (§3), and `belsky-doctrine`: add one report seam to the existing pipeline, not a competing publisher, authority or global contract.
