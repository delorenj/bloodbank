# Epic 1 Context: Command contract and service skeleton

<!-- Generated from planning artifacts. Regenerate with compile-epic-context if planning docs change. -->

## Goal

Make the command the single door through which an artifact comes to exist. The contract for `bloodbank.project.artifact.create` (command, reply, and the resulting `project.artifact.published` fact) is validated and enforced, a new `services/artifact-service` stores inline page/file/folder artifacts to MinIO `projects` as the only writer, and a real `publish.py` run behind the opt-in `ARTIFACTS_VIA_SERVICE=1` flag goes through it end to end with the same receipt. Built for every producer and destination, not one caller: a new producer learns only the command, a new destination only subscribes to the fact. Rollback: unset the flag, stop the unit, set stream `max_age` back to 1d if it was raised.

## Stories

- Story 1.1: Contract
- Story 1.2: Ledger, outbox and pipeline
- Story 1.3: Bus runtime and retention
- Story 1.4: Inline store to MinIO
- Story 1.5: Policy, hubs and metrics
- Story 1.6: publish.py via service
- Story 1.7: Live proof and finalized skill

## Requirements & Constraints

- One command creates an artifact; every command gets exactly one terminal reply (published, duplicate, superseded, rejected, failed) on the reply subject. The same command or same content never yields a second artifact. A crash at any step must not duplicate an artifact or lose a fact.
- The service is the only writer of MinIO `projects` and the only emitter of the published fact with basis `artifact_service`. Producers on the service path upload nothing to storage and emit no fact themselves.
- Content policy (credential-named files, private-key material) is enforced only in the service, moved out of `publish.py`, never copied. Clients carry no policy code.
- Clients keep their CLIs and receipt shape (`ok`, `entry_url`, URL as last stdout line) and add `state` and `command_id`. Return the deterministic URL immediately, spool before any network call, report `pending` (ok:true, exit 0) on timeout. Exit 1 only on rejected/failed or a local error. Clients are stdlib-only python and must import on macOS system python.
- No secrets, absolute paths, presigned URLs or share URLs in any envelope, log, ledger or metric. Credentials are `op://DeLoSecrets/...` refs resolved at unit start; never call `/usr/bin/op`.
- Epic 1 scope limits: inline-only (serialized command at most 512 KiB); `audience: private` and video/gallery fields are refused by the schema until their later stories; oversize input exits pointing at the legacy path (staging arrives in epic 2). Legacy path with the flag unset must stay byte-for-byte unchanged.
- Soak gates (24h/7d) are checked by the owner or Candybar, not by stories.

## Technical Decisions

- Idempotency key is `uuid5(namespace, "<host>|<slug>|<url_date>|<name>[|<share_token_sha256>]|<manifest_sha256>")`, the same formula as the existing published-id function with a share-token refinement; the validator recomputes it, `bin/bb-emit` derives it. For page/file/folder the key equals the fact id. `command_id` is a uuid4 minted once at spool time, equal to the envelope id and `Nats-Msg-Id`, stable across resends.
- One schema file `artifact.create.json` holds `$defs.command_data` and `$defs.reply_data`, selected by envelope `kind`; the schema-path resolver is not changed. All levels `additionalProperties: false`; each file has exactly one of inline or `ref`. Host is derived, never sent (internal audience means minio-projects, external means minio-share).
- Envelope linkage: command, reply and fact all carry `ordering_key project:<slug>` and `schema_version` 1; reply and fact set `causationid = command_id`. Fact producer/service is `artifact-service`; the validator requires basis `artifact_service` exactly when producer is `artifact-service` and causationid is a uuid. Existing fixtures must still pass.
- Naming contract: `docs/event-naming.md` is the source of truth; allowlist entries in `services/agent-hooks/core/validate.py` are required (`artifact` entity, `create` command action). Check names with `bb contract` / `bb emit --check`.
- Duplicate is judged against the location head (head key plus head meta digest plus not-deleted tombstone), not history: A, B, A again or A after delete is applied and `published`. `failed` is not sticky (a resend re-runs); `published`/`duplicate`/`superseded`/`rejected` rows are final. `superseded` applies only to `Bb-Resend`-marked late sends older than the location watermark; a first attempt is never superseded.
- Pipeline order: validate, ledger, location head, materialize and re-hash, policy, write, verify anonymously over https (sha256), prune stale objects after verify, hubs (best effort, serial per project), one sqlite transaction (ledger plus outbox), reply, ack, then outbox fact. Transient errors nak with backoff; at `max_deliver` 20 reply `failed` plus dead-letter row (ids and error only).
- Concurrency: per-location serial, fast lane concurrency 4, `+WPI` progress acks on both lanes, in-flight redelivery of a `command_id` is dropped. Consumer: durable `bloodbank-artifact-service`, filter `bloodbank.cmd.project.artifact.create` only (workqueue streams reject overlapping filters), pull, explicit ack, `ack_wait` 120s.
- Retention: client spool is the delivery guarantee. Raise `BLOODBANK_COMMANDS.max_age` 1d to 7d only after auditing the 10 existing durables as stale-safe or guarded; otherwise stay 1d and record why. Replies share the workqueue stream and are never acked; measure size.
- State: sqlite at `~/.local/state/artifact-service/state.sqlite3` (0600, WAL) with ledger, location (head key, head meta digest, watermark, tombstone, share token hash only), outbox, dead_letter.
- Storage layout unchanged: `projects/<slug>/<url_date>/<name>/<path>`; Content-Type from `media_type` plus `charset=utf-8` for text, same Cache-Control as `publish.py` today, bytes verbatim, no BOM. Service uses its own MinIO user with write on `projects` only, distinct from the `delo` root alias.
- Metrics: node-exporter textfile every 30s with state/kind/host labels only (never ids); includes stream bytes metric.
- Layout and testing: service code in `services/artifact-service/artifact_service/`, runtime imports (nats-py, boto3) only under `adapters/`; tests run with plain `python3 -m pytest tests -q -p no:cacheprovider` with no nats-py/boto3 installed, using fakes. Client tests in `~/code/skillex/all-skills/artifacts/scripts` are also a `[verify]` command in `.bmad-loop/policy.toml`. Contract changes must pass `mise run smoketest:schemas` and `smoketest:project-artifact-contracts`. Unit file is a template at `ops/systemd/artifact-service/`.
- Services talk only over the bus; producers depend on bus and staging only, sinks on the fact only; the service exposes no query API.

## Cross-Story Dependencies

- 1.1 gates everything (schemas, validator, `bb-emit`, fixtures, skill stub); 1.2 builds the pure pipeline on those contracts; 1.3 wraps it in the live bus runtime with fake storage; 1.4 swaps in real MinIO; 1.5 adds policy, hubs and metrics; 1.6 is the client and needs 1.1 contract plus a working service; 1.7 live-proves the whole chain and finalizes docs.
- Load the `artifact-service` skill (`~/code/skillex/all-skills/artifact-service/SKILL.md`) first; 1.1 creates/extends it, 1.7 updates it to built behavior and sets the Atlas record (`33god-platform/components/artifact-service.yaml`) to `partial`.
- 1.6 and 1.7 touch other repos (skillex, 33GOD, 33god-platform); each commits and pushes its own repo and `git unpushed` must be clean. Live proofs run from the shared checkout `~/code/33GOD/bloodbank` after push and `git pull --rebase --autostash`; stories that mutate shared infrastructure (stream retention, MinIO policy) save the "before" state first.
- 1.7 extends `ops/live/artifact-parity.py` with a `command` leg (terminal ledger rows, published rows have facts in Candystore).
- Later epics depend on this one: epic 2 adds staging refs, share and default-on; epic 3 video/gallery; epic 4 vault sink consuming the fact; epic 5 private host, delete and the storage lock.
