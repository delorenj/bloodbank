# BB-118 — shared agent attribution

Pillar `belsky-doctrine`: one resolver serves all new agent facts, not just a single harness.

The shared `core.attribution.resolve_attribution` consumes native workspace/named-agent evidence and PJangler's registry, with precedence: workspace project, bound project, workspace domain, registered specialist domain, named agent, canonical directory, service. It requires matching registered workspace locations, respects malformed nearest-manifest boundaries, supports linked worktrees and boardless projects, and never substitutes a daemon's own working directory.

Primary publisher extracts nested Hermes evidence and persists a prepared pinned envelope before transport. Retries reuse the complete prepared fact. Existing pre-rollout replay ledgers do not gain attribution. Hook-hub attribution is additive, resolved off the native response path and pinned before new observation materialization. Historical rows and stored outbox bytes are not rewritten.

## Checks

- Shared resolver/publisher replay/BB-117 contract: 26 passed, 71 subtests.
- Full agent-hook tests excluding `test_asm.py` (known production Redis default): 601 passed, 1 failed, 1,156 subtests. Failure is existing `test_cli_discovery_works_with_user_service_path`: actual `/usr/bin/copilot` wins over the test's fabricated mise path. No discovery logic changed.
- Schema validation: 260 schemas plus eight command-secret guard tests passed.
- Receipt checks: see scoped receipt commit and final ticket evidence.
- Read-only live registry check: client-portal workspace -> client-portal/project; skrillex -> midi/domain; bloodbank-pm -> bb/project; context-free hook-hub -> hook-hub/service. No synthetic production events emitted.

## Activation

Short-lived publisher and bb-emit launchers point to the canonical Bloodbank main checkout and load landed code on next invocation. The running hook-hub is long-lived and requires its ordinary controlled restart to load the receipt changes; source delivery alone does not prove that cutover. Hermes gateway restart must use `hermes-gateway-restart --reason ...`, never raw systemctl. Independent producer deployment status is in the BB-119 inventory. Strict schema presence enforcement and historical backfill are not enabled.
