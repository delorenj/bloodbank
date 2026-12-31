# BB-122 — incomplete writer-check checkpoint

Ticket: https://plane.delo.sh/33god/browse/BB-122/

## Authority and scope

Live ticket read before implementation: In Progress, lifecycle:triaged, no hold or review label, no assignee. Re-read unchanged before checkpoint. Ordinary source delivery and branch preservation authorized by standing owner policy in ~/.agents/AGENTS.md; no local-only restriction. Coding delegated; PM made no application-code edits. Artifact services, deployment, credentials and exception source were not changed. No main landing or PR: independent review remains blocked.

Neighbouring level: detect tracked direct artifact writers regardless of credential names (belsky-doctrine; Build LEGO, Not Statues). Fail closed rather than grant broader storage exceptions.

## Candidate and custody

Worktree: /home/delorenj/code/33GOD/bloodbank/.worktrees/fix-bb122-writer-check
Branch: fix-bb122-writer-check
Implementation commits: d63741602c3557199337f988f03d34dd3d426895 and 898d30b359207c9735a1cfb941fa61e421bd5c1a.
Base: fcb7b3c9b760cb46bd150abbfc6a3ea02a1fd74c.
Latest fetched origin/main at checkpoint: 3066eac3b6eb237e1d6a3d7f50bc8b8cdb4a01ae. Candidate has not been integrated with that later atom-contract change.

Owned source paths only:
- ops/live/artifact-writer-inventory.py
- ops/live/artifact_direct_writers.py
- ops/live/test_artifact_direct_writers.py
- ops/live/test_artifact_writer_inventory.py

This note is the additional PM-owned checkpoint path. Primary checkout contains unrelated dirty work and was not cleaned, switched, stashed or reset. Candidate tracked paths are clean. Retain worktree and branch while blocked; ignored tooling files exist and were not removed.

## What changed

Retained legacy credential inventory; added tracked Git repository discovery across configured roots, canonical worktree identity, authoritative exceptions loading, credential-independent shell and Python direct-write detection, and safe path/operation/bucket diagnostics. Supported forms include mc cp/pipe/mirror, AWS copy/upload/multipart forms, literal Python subprocess commands, boto calls/resource receivers, and curl PUT. Scope is static analysis, not execution or arbitrary-language/runtime evaluation. Exceptions read directly from ~/code/33GOD/artifacts/docs/exceptions.md, not a copied allowlist.

## Actual checks and reviews

Parent ran on exact candidate 898d30b:
- git diff --check fcb7b3c..HEAD: exit 0.
- python3 -m unittest discover -s ops/live -p 'test_artifact*writer*.py': exit 0, 40 tests passed.
- mise run test:live-ops: exit 0, 304 tests passed. Printed negative-fixture errors are intentional suite output; unittest completed OK.
- heavy python3 ops/live/artifact-writer-inventory.py --strict --json (stdout reduced to counts and direct findings by a JSON reader, shell pipefail enabled): exit 1; unclassified credential hits 0; strict passed false, eight direct-scan findings below.

Independent reviewer (not implementer) rejected original candidate for cross-repo scope/identity and missed shell/subprocess/resource/PUT forms. Same implementer repaired those. Independent re-review of 898d30b confirmed earlier planted cases now fail, isolated documented Candybar daily writer passes, missing exceptions fail, and 40 tests pass. Verdict remains BLOCKED: documented ship-board equivalent does not pass; separate-clone identity and unavailable repositories prevent current-code-pass criterion. Parent independently reproduced the fleet findings after review. No required independent acceptance was granted.

## Criteria disposition

1–2: fleet tracked-file discovery and named forms implemented and tested within documented static limits; separate clone identity still incomplete.
3: authoritative source read, no duplicate allowlist; folder-restricted ship-board exception safely denied but not correctly supported yet.
4–5: planted undeclared writes and missing/invalid source fail with safe diagnostics in regression/independent probes.
6: declared ordinary/transitional writer fixtures pass, but folder-restricted ship-board equivalent fails: unmet.
7: focused regressions pass for operations, destinations, fresh alias, unrelated destinations, source errors, cross-repo spoofing and worktree identity; missing folder-prefix and separate-clone positive coverage remains.
8: legacy tests pass, no artifact-service changes; normal current-code-pass criterion is unmet.

## Remaining findings, owners and next actions

1. artifacts hub document owner: Allowed table says ship-board may write projects, one folder, but does not identify its prefix. Actual owning script lines 59–61 names projects/33god/a88a63b1-830a-5600-9475-23877bff0e0c/g33-ship-board/. Make the existing boundary explicit in the authoritative exception document without broadening it. Bloodbank implementer then enforces prefix and tests allowed-prefix plus outside-prefix writes; do not hardcode an extra allowlist or modify the hub under this ticket's authority.
2. Bloodbank implementer: separate bloodbank-loop clone produces four denied proof writes (artifact-lock-proof.py:484; artifact-service-private-proof.py:357,384; artifact-service-share-proof.py:330). Resolve safe source/repository identity with tracked-content checks; do not authorize unrelated repos merely by matching names or trusting origin URL alone.
3. Repository custodians (specific owners not yet established): AutomaticAI.Grigory and ~/docker/agents/hermes/pm/runtime/runtime cannot be inspected as Git repos. Investigate read-only and establish legitimate scan scope; do not delete, repair, or silently skip foreign state to make the gate green.
4. Bloodbank PM: obtain independent acceptance on the repaired exact candidate, then reconcile current origin/main in the isolated lane, rerun affected gates, and land via ordinary delivery. No main landing until those blockers are resolved.

Executable resume (after authoritative prefix clarification and implementation repair):

```sh
cd /home/delorenj/code/33GOD/bloodbank/.worktrees/fix-bb122-writer-check
git fetch origin
git status --short
python3 -m unittest discover -s ops/live -p 'test_artifact*writer*.py'
mise run test:live-ops
heavy python3 ops/live/artifact-writer-inventory.py --strict --json
```

Keep this candidate retrievable on origin/fix-bb122-writer-check. The checkpoint note is `docs/bb122-writer-check-checkpoint.md` (the repository ignores the older `_bmad_output/issue-*-execution.md` layout, so that path was not force-added). Remote branch readback verified after push. `git unpushed` ran and exited 1 for unrelated fleet work; it listed no BB-122 candidate worktree problem. Owned candidate paths are clean; this is not a whole-checkout or whole-fleet cleanliness claim. No deployment, service restart, live go-live probe or storage write is authorized or needed to resume these checks.
