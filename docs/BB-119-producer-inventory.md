# BB-119 independent agent-event producers

Inventory based on source searches for `bloodbank.agent.*` event constructors and their call paths. This is not an exhaustive live traffic audit.

| Producer | Owner / source | Source status | Runtime status |
|---|---|---|---|
| Generic emitter | Bloodbank `bin/bb-emit` | New agent facts use shared resolver with native payload cwd or service fallback; forwarding bytes unchanged | Live: the installed executable runs from the main checkout |
| Hermes invocation lifecycle and cancel rejection | Bloodbank `services/hermes-gateway/bloodbank_hermes_gateway/contract.py` | Uses shared resolver for target agent, not service cwd; stored lifecycle and final cancel answers replay from journal. Transient cancellation answers use stable service attribution because they are not journaled | Live since 2026-12-31 04:43Z; first invocations read back as `bb`, `33god` and `tolt`. Transient cancellation answers are not journaled |
| n8n Fleet skip | Bloodbank `integrations/n8n-nodes-bloodbank/src/nodes/Fleet/Fleet.node.ts`, `src/agentAttribution.ts` | Uses shared resolver CLI when configured; falls back to `n8n` service; durable create-only pin per event id before publish. Refuses event publication on pin failure. | Live since 2026-12-31 04:05Z. `BLOODBANK_ATTRIBUTION_HOOKS` is set in `delonet-n8n-workflows/host/ecosystem.config.js`; in n8n's own environment `bloodbank-pm`, `skrillex` and `penny` resolve to `bb`, `midi` and `penny`. No natural skip event has been read back yet. The generic Bloodbank node files any other agent event under `n8n`/`service`. Persist `BLOODBANK_ATTRIBUTION_STATE` (default `~/.n8n/bloodbank-attribution`) across restarts and replicas; all replicas must share a filesystem supporting atomic hard links. Pins are not auto-evicted.  |
| Session annotation | 33GOD `33god-platform/enricher/bb_envelope.py` | Copies paired attribution from source; legacy source uses stable `enricher` service fallback | Live since 2026-12-31 04:05Z; natural annotations read back with the source event's pair. Legacy sources cannot recover project attribution without a replay-safe durable resolver/outbox. |

### Conversation events (BB-131)

| Producer | Owner / source | How it gets the pair |
|---|---|---|
| `conversation.turn.started`, `turn.completed` from the agent hooks | Bloodbank `services/agent-hooks/core/publisher.py` | Shared resolver, as for the agent events of the same hook |
| `conversation.turn.*`, `conversation.message.appended` from the Hermes gateway | Bloodbank `services/hermes-gateway/bloodbank_hermes_gateway/contract.py` | Shared resolver for the target agent; recovery copies the journaled pair |
| `conversation.turn.annotated` | Bloodbank `services/turn-enricher/main.py` | Copied from the annotated turn |
| `conversation.signal.detected` | 33GOD `33god-platform/conversation-signals/signals.py` | Copied from the completed turn |

These four are every source of `bloodbank.conversation.*` events Candystore received in the seven days to 2027-01-01. The pair is optional there; no cutoff date is set.

Primary `services/agent-hooks` publication and `services/hook-hub` receipts belong to BB-118. Commands, non-agent events and unchanged serialized forwarding are not new agent-fact producers. The schema requires the pair on every agent event dated 2027-01-01 or later (BB-116, `docs/event-naming.md`). No historical facts or saved outbox bytes were modified.

## Final verification and rollout ownership

- Independent final review found a concurrent-reader directory-sync window in the Fleet pin. Every pin read now synchronizes its directory before returning; state-directory ancestors are synchronized after recursive creation. Fleet tests: 72 passed; TypeScript `--noEmit` passed after schema codegen. No physical power-loss experiment was performed.
- Bloodbank owns gateway activation through `hermes-gateway-restart`; its canonical plugin symlink targets this checkout. n8n package deployment owns building/installing `dist`, optional Python/resolver mount, and durable pin filesystem configuration.
- 33GOD platform owns rebuilding/deploying `enricher:local` from `33god-platform/compose.yaml`; source contract tests passed (18).
- Primary publishers and hook-hub receipt attribution are active under BB-118 and were checked against natural raw Candystore events.
- The resolver keeps a last-good registry snapshot in `~/.cache/bloodbank/attribution-registry.json` (fresh 60 s, usable 7 days). Before it, a slow registry read filed some project events under the agent or directory.
