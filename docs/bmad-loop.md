# Running bmad-loop on Bloodbank

Bloodbank owns its BMAD (Director Rule): planning in `_bmad-output/planning-artifacts`,
stories and `sprint-status.yaml` in `_bmad-output/implementation-artifacts`. `bmad-loop`
runs here, never in the 33GOD parent (the parent's submodule baseline SHA mismatch pauses
finished stories with a false "manual rollback required").

## Run from the loop clone, not the shared checkout

`bmad-loop run` and `validate` refuse any dirty tree (untracked files count). The shared
checkout `~/code/33GOD/bloodbank` is never clean: parallel agents edit it all day. So loops
run in a dedicated clone, `~/code/bloodbank-loop`, `scm.isolation = "none"`:

Provision or refresh it with `ops/bmad-loop-clone.sh` (the `_bmad/` install, skills and hooks
are gitignored, so a bare clone lacks them). Then:

```bash
cd ~/code/bloodbank-loop
git pull --rebase origin main            # start from the latest main
bmad-loop validate --project .
bmad-loop run --project . --epic <N>     # sprint mode; gates pause at each epic boundary
git pull --rebase origin main && git push origin HEAD:main   # land what the loop committed
```

Push after every story or gate; the loop commits locally and never pushes. Loop sessions must
never pull/rebase/push bloodbank themselves (a mid-run rebase breaks the recorded baseline and
false-pauses the run; see CLAUDE.md "Inside a bmad-loop session"). A story the
loop commits that sits unpushed is queued for loss.

## Verify gate

`[verify] commands` in `.bmad-loop/policy.toml`: `mise run smoketest:schemas`, the
agent-hooks pytest suite, the artifact-sidecar suite (python3.14), and the artifact-service
suite once `services/artifact-service/tests` exists. `tests/test_hub_migration.py::test_cli_discovery_works_with_user_service_path`
is deselected: it finds `/usr/bin/copilot` on this host and fails on main.

## Policy

`.bmad-loop/policy.toml` is tracked (shared limits, verify, triage = opus). Review runs on claude: codex needs a per-directory hook-trust dialog accepted once in the clone (`codex`, "Trust all and continue"), then uncomment `[adapter.review]`.
`bmad-loop init` re-adds it to `.gitignore`; delete that line again. Runtime dirs
(`.bmad-loop/runs/`, `.bmad-loop/cache/`, `_bmad/render/`) stay ignored.
