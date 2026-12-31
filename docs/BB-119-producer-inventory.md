# BB-119 independent agent-event producers

Inventory based on source searches for `bloodbank.agent.*` event constructors and their call paths. This is not an exhaustive live traffic audit.

| Producer | Owner / source | Source status | Runtime status |
|---|---|---|---|
| Generic emitter | Bloodbank `bin/bb-emit` | New agent facts use shared resolver with native payload cwd or service fallback; forwarding bytes unchanged | Installed executable points to main checkout; no live verification |
| Hermes invocation lifecycle and cancel rejection | Bloodbank `services/hermes-gateway/bloodbank_hermes_gateway/contract.py` | Uses shared resolver for target agent, not service cwd; stored lifecycle and final cancel answers replay from journal. Transient cancellation answers use stable service attribution because they are not journaled | Gateway install/restart and live projection not verified; transient cancellation answers are not journaled |
| n8n Fleet skip | Bloodbank `integrations/n8n-nodes-bloodbank/src/nodes/Fleet/Fleet.node.ts`, `src/agentAttribution.ts` | Uses shared resolver CLI when configured; falls back to `n8n` service; durable create-only pin per event id before publish. Refuses event publication on pin failure. | Requires Python and `BLOODBANK_ATTRIBUTION_HOOKS` pointing at the mounted canonical `services/agent-hooks` directory. Persist `BLOODBANK_ATTRIBUTION_STATE` (default `~/.n8n/bloodbank-attribution`) across restarts and replicas; all replicas must share a filesystem supporting atomic hard links. Pins are not auto-evicted. Mount, configuration and runtime activation not verified. |
| Session annotation | 33GOD `33god-platform/enricher/bb_envelope.py` | Copies paired attribution from source; legacy source uses stable `enricher` service fallback | Enricher image build/deploy and runtime read-back not verified. Legacy sources cannot recover project attribution without a replay-safe durable resolver/outbox. |

Primary `services/agent-hooks` publication and `services/hook-hub` receipts belong to BB-118. Commands, non-agent events and unchanged serialized forwarding are not new agent-fact producers. Strict schema presence enforcement remains disabled pending migration and live rollout. No historical facts or saved outbox bytes were modified.

## Final verification and rollout ownership

- Independent final review found a concurrent-reader directory-sync window in the Fleet pin. Every pin read now synchronizes its directory before returning; state-directory ancestors are synchronized after recursive creation. Fleet tests: 72 passed; TypeScript `--noEmit` passed after schema codegen. No physical power-loss experiment was performed.
- Bloodbank owns gateway activation through `hermes-gateway-restart`; its canonical plugin symlink targets this checkout. n8n package deployment owns building/installing `dist`, optional Python/resolver mount, and durable pin filesystem configuration. These long-running runtime cutovers remain unverified, not implicitly completed by source landing.
- 33GOD platform owns rebuilding/deploying `enricher:local` from `33god-platform/compose.yaml`; source contract tests passed (18). No enricher deployment or synthetic inference was performed.
- Primary publishers and hook-hub receipt attribution are active under BB-118 and were checked against natural raw Candystore events. Do not infer independent-producer activation or universal live coverage from that result.
