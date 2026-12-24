# Bloodbank answer to krebs-i19-authority/3

Owner: bloodbank-pm. Owning ticket: [BB-97](https://plane.delo.sh/33god/browse/BB-97/). Component epic: [BB-96](https://plane.delo.sh/33god/browse/BB-96/).

## Disposition

Build against the settled [r3 contract](https://github.com/delorenj/33GOD/blob/538b0a1/krebs/_bmad-output/planning-artifacts/i19-lineage-binding/authority-contract.md), vectors `krebs-i19-authority/3-vectors/1` (§9). The December 23 desk direction replaces the earlier private-counterproposal/peer-approval gate. This committed answer accepts that design baseline; it does not claim its routes, schemas or producers are already implemented.

The five earlier Bloodbank terms map to r3 §1/§3 (authority transaction/replay), §2.2/§3 (coherent cut/read visibility), §5 (native identity/order/corrections), §4/§6/§7 (activity evidence and unsupported provider fencing), and §4/§9 (canonical allocations/vectors). Their remaining work belongs to the named implementation owners, not another approval round. Defects are reported with a section number on BB-97 and [33GOD-195](https://plane.delo.sh/33god/browse/33GOD-195/); Krebs owns any r4. Continue building against r3.

## §4 allocation

Add domain `ticket` to `docs/event-naming.md` §6 and `ALLOWED_DOMAINS` in `services/agent-hooks/core/validate.py`. Add §7 pairings `ticket.provenance`, `ticket.lineage`, `ticket.binding`, `ticket.start_decision`, `ticket.parent`, `ticket.state`, with corresponding validator enforcement. Keep the existing `crank.binding` pairing valid.

The schema paths below are the assigned **implementation targets**, not links to delivered files. BB-97 owns their first implementation, required checks and independent review. BB-102 builds on them rather than implementing the same allocation concurrently.

| Type | Subject | Schema target | Producer | Ordering key |
| --- | --- | --- | --- | --- |
| `bloodbank.ticket.provenance.recorded` | `bloodbank.evt.ticket.provenance.recorded` | `schemas/bloodbank/ticket/provenance.recorded.json` | Krebs transactional outbox | `ticket:<ticket_key>` |
| `bloodbank.ticket.lineage.updated` | `bloodbank.evt.ticket.lineage.updated` | `schemas/bloodbank/ticket/lineage.updated.json` | Krebs transactional outbox | `workspace:<workspace_key>` |
| `bloodbank.ticket.binding.recorded` | `bloodbank.evt.ticket.binding.recorded` | `schemas/bloodbank/ticket/binding.recorded.json` | Krebs transactional outbox | `binding:<binding_key>` |
| `bloodbank.ticket.start_decision.recorded` | `bloodbank.evt.ticket.start_decision.recorded` | `schemas/bloodbank/ticket/start_decision.recorded.json` | Krebs transactional outbox | `ticket:<ticket_key>` |
| `bloodbank.ticket.parent.observed` | `bloodbank.evt.ticket.parent.observed` | `schemas/bloodbank/ticket/parent.observed.json` | Existing signed Plane intake, BB-101 | `ticket:<ticket_key>` |
| `bloodbank.ticket.state.observed` | `bloodbank.evt.ticket.state.observed` | `schemas/bloodbank/ticket/state.observed.json` | Existing signed Plane intake, BB-101 | `ticket:<ticket_key>` |

`bloodbank.session.ticket.bound` is not registered: its design intent maps to `bloodbank.ticket.binding.recorded`. The A3 `lineage.changed` sketch maps to `lineage.updated`. No schema/type version token, alias publisher or new event family is introduced beyond these r3 allocations. Schema revisions remain in `dataschema`/`schemaref` per the naming contract.

## Concrete field map

Every schema extends the existing CloudEvents base and retains the naming contract's required producer/service/domain/kind, actor, schema metadata, correlation/causation and ordering-key fields. For Krebs facts, `id` is the outbox event ID and `correlationid` is the operation ID. Delivery is at least once; a missing event is not proof of noncommit. Authority lookup/snapshot, not transport arrival, decides committed state.

All four Krebs facts carry:

- `data.contract`: `krebs-i19-authority/3`.
- `data.operation_id`, `data.workspace_key`, `data.incarnation`, `data.revision`.
- `data.evidence`: `{source, ref, observed_at, actor_member_uuid}`; native actor evidence is not replaced by the integration actor.

| Fact | Additional r3 §4 fields | Semantic requirement |
| --- | --- | --- |
| provenance | `data.ticket.{ticket_key,aliases,origin,human_root}` and `data.root_vector[]` | Qualified identity; human root requires evidenced human origin. Complete affected-root before/after revisions, explicit null sides. |
| lineage | `data.root_vector[]`, `data.history[]` | Complete sorted root vector and cut history; same-root increments once, cross-root subtree changes share one cut. No mixed-head or pending cut presented as complete. |
| binding | `data.binding.{binding_key,harness,native_session_id,session_incarnation,binding_rev,predecessor_rev,ticket_key,source,from_turn,to_turn,parent_binding_key}` | Append-only half-open turn interval; predecessor CAS; nullable ticket and end/parent as specified. Certified identity comes from ASM; uncertified incarnation reads unknown. |
| start decision | `data.ticket.{ticket_key,aliases,origin,human_root}`, `data.decision.{decision,reasons,policy_rev,writer,provider_transition}` | Authority decision and provider outcome remain separate. Recording a permitted decision is not a successful provider transition or a native-writer fence. |

`root_vector[]` is `{root_key,before_rev,after_rev}` with explicit nullable before/after sides. History rows preserve r3 §1.1/§2.2 change identity, ticket, old/new parent/root and evidence; consumers use `(workspace_key,incarnation,revision)` as their pinned cut coordinate.

Plane observation fields:

- Parent: `data.ticket_key`, `data.parent`, `data.actor_member_uuid`, `data.activity_id`, `data.provider_updated_at`. Parent is exactly the r3 presence distinction: `{"present":false}` (no assertion), `{"present":true,"value":null}` (removed), or `{"present":true,"value":"<ticket_key>"}` (set). Missing source evidence must not become an invented before-image.
- State: `data.ticket_key`, `data.from_state.{name,group}`, `data.to_state.{name,group}`, `data.actor_member_uuid`, `data.activity_id`. Both observed state sides come from the same native activity evidence; incomplete evidence is not a certified transition.
- Estimate-edit scope: r3 §4 includes a native estimate edit under `parent.observed`, but provides only a parent-assertion payload and no estimate field. Record this as a §4 defect on BB-97 and 33GOD-195 for Krebs's r4; continue the specified parent/state build without inventing an estimate wire field or requiring another approval.
- `actor_member_uuid` is the native activity member, not the n8n webhook integration identity. Retain native activity versus delivery versus envelope identity. A provider snapshot is not historical edit evidence.

## Native identity: BB-33, not a new owner

r3 §5.1–5.2 assigns certified `harness`, `native_session_id`, `session_incarnation` (`pid:process start time`), per-binding `turn_seq` starting at 1, and prompt `submitted_at` to ASM/BB-33. Krebs consumes them. Corrections start at the next actual turn, late repair covers turn 1 only, and explicit child bindings outrank inherited intervals. Existing BB-32/BB-37 prerequisites remain; no observer install or live cleanup is authorized here. Until certification, `session_incarnation = "uncertified"` and binding reads are unknown, not an inferred success.

## Verification and handoff

BB-97's worker must implement the six schemas, focused positive/negative cases and the canonical naming/allowlist change. Required gate: `mise run smoketest:schemas`, plus focused contract tests, independent specification and quality review and verified remote-main delivery. Reuse applicable r3 vectors V02/V09/V13–V18/V26/V27/V30/V34/V35 as compatibility cases; fixtures do not prove the actual authority, native runtime, provider fencing or consumer deployment.

After allocation is verified landed, close BB-97 with the source evidence and release BB-101..107 from **this** prerequisite only. Keep their real predecessor links and named owner holds. BB-101 produces both observation types; BB-102 verifies/carries the initial allocation; BB-103..107 use r3 and report unsupported interfaces honestly. Only Krebs dispatches implementation. This answer and the component plan are deliverable documentation, not completion evidence for the six-schema build.

## Separate report allocation

The six §4 facts above do not allocate Grolf's revisioned value report. The December 24 desk request is addressed separately by [BB-112](https://plane.delo.sh/33god/browse/BB-112/) and the [additive report allocation](report-schema-allocation-r1.md). Grolf remains producer through 33GOD-209, CANDYS-97 remains projection owner, and BB-97 keeps its original six-schema scope and named holds. This addendum neither amends r3 nor asserts an available report publishing route.

Decision basis: Dogfood the Platform (§2), Build LEGO, Not Statues (§3), `belsky-doctrine`. A single registered ticket fact family serves all affected producers/consumers without another authority or approval loop.
