### DW-1: Existing minio-share facts were emitted under the old id formula (no share_token_sha256 term) and now fail assert_contract on replay or re-backfill.
origin: spec-deferred 885eae82c9b2
location: services/agent-hooks/core/validate.py project_artifact_location; skillex artifacts/scripts/backfill_events.py
source_spec: `spec-1-1-contract.md`
severity: medium
reason: maybe-false: test_old_share_id_formula_is_refused pins the refusal, and backfill_events.py now re-derives different ids. Settle by counting bloodbank.project.artifact.published facts with data.artifact.host minio-share in Candystore; if any exist, add a legacy-id replay path or re-derive them once. (declared severity: medium (unverified))
status: open

### DW-2: The artifact_service fact's lineage to its command (correlationid, origin.tool/machine/agent, actor.agent_id) is documented in 11.4 but asserted by no test or validator rule.
origin: spec-deferred e4cb2c7306ce
location: services/agent-hooks/tests/test_project_artifact_published.py; docs/event-naming.md 11.4
source_spec: `spec-1-1-contract.md`
severity: medium
reason: A single envelope cannot see its command; editing the service fact fixture's correlationid, origin.machine or actor.agent_id still passes both gates. Land a cross-fixture test with the story that builds the service emitter (epic 2).
status: open
