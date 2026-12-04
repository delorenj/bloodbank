# artifact-service

The single writer behind `bloodbank.project.artifact.create` (initiative I-16). A command in,
one terminal reply out, one `project.artifact.published` fact from a transactional outbox.
Design: `_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md`
(AD-10 order, AD-11 crash and replay, AD-12 concurrency). Rules while under construction: the
`artifact-service` skill (`~/code/skillex/all-skills/artifact-service/SKILL.md`).

Status (story 1.4): the stdlib-only core is wrapped in a live NATS runtime and now stores to real
MinIO. It consumes the durable `bloodbank-artifact-service` on `BLOODBANK_COMMANDS`, runs fast and
heavy lanes with `+WPI` progress acks, drains the outbox and writes a metrics textfile. `run`
writes inline artifacts to the `projects` bucket through an S3 adapter, verifies each object with
an anonymous https GET (sha256), prunes stale keys after verify, and answers the command. The
in-memory fake stays behind `--fake-storage`. There is no policy or hubs (1.5) yet: `AllowAllPolicy`
still allows everything, and share is refused (`host_unavailable`) until 2.3.

## Layout

| Path | Role |
| --- | --- |
| `artifact_service/contract.py` | validate a command via `core.validate`; build the reply and the `artifact_service` fact |
| `artifact_service/ledger.py` | sqlite (WAL, 0600): `ledger`, `location`, `outbox`, `dead_letter`; one transaction per commit |
| `artifact_service/pipeline.py` | AD-10 order over injected ports; per-location serial, in-flight drop, backoff |
| `artifact_service/runtime.py` | stdlib: canonical durable config, `/jsz` overlap preflight, consumer plan, lane classification, `Lanes`, `ProgressThrottle` |
| `artifact_service/adapters/nats_bus.py` | the only nats-py module: `JsDelivery`, `JsBus`, `ensure_consumer`, `Runtime.run()` |
| `artifact_service/adapters/s3_store.py` | boto3 `Store` (lazy import): host -> bucket map (`minio-projects` -> `projects`), `Content-Type` + `Cache-Control`, paged listing, `make_client(env)` |
| `artifact_service/adapters/https_verify.py` | stdlib `Verifier`: anonymous https GET of `<public_base>/<bucket>/<key>`, sha256 of the body |
| `artifact_service/fake_storage.py` | `MemoryStore`, `MemoryVerifier` (behind `--fake-storage`), `AllowAllPolicy` (until 1.5) |
| `artifact_service/metrics.py` | node-exporter textfile, label-free gauges, atomic 0644 write |
| `artifact_service/__main__.py` | `run`, `--status`, `--dead-letters` |
| `tests/` | fakes for every port; crash, replay, duplicate, supersede, dead-letter, concurrency, runtime, lanes, CLI |

State lives at `~/.local/state/artifact-service/state.sqlite3`. With fake storage the runtime uses
`fake-storage.sqlite3` next to it, so the real ledger never holds a `published` row for bytes
nobody stored.

## Run

```bash
# --no-masking: the access key id is the service's readable name and the runtime never logs env or secrets (AD-19)
op run --no-masking --env-file ops/systemd/artifact-service/artifact-service.env.op -- python3 -m artifact_service run   # real MinIO
python3 -m artifact_service run --fake-storage   # or ARTIFACT_SERVICE_FAKE_STORAGE=1: in-memory fake, own sqlite
python3 -m artifact_service --status [--fake-storage]        # counts by state, outbox, dead letters (JSON, read-only)
python3 -m artifact_service --dead-letters [--fake-storage]  # dead-letter rows (JSON, read-only)
```

Settings come from env: `ARTIFACT_SERVICE_NATS_URL`, `ARTIFACT_SERVICE_NATS_MONITOR_URL`,
`ARTIFACT_SERVICE_STATE`, `ARTIFACT_SERVICE_FAKE_STORAGE`, `ARTIFACT_SERVICE_TEXTFILE`,
`ARTIFACT_SERVICE_PUBLIC_BASE`, `ARTIFACT_SERVICE_S3_ENDPOINT` (default `https://s3.delo.sh`), `LOG_LEVEL`.
The credentials are `ARTIFACT_SERVICE_S3_ACCESS_KEY` and `ARTIFACT_SERVICE_S3_SECRET_KEY`, resolved by
`op run` from `op://DeLoSecrets/<item-uuid>/{username,credential}` (item "MinIO projects writer
(artifact-service)"; MinIO user `artifact-service`, policy `artifact-service-projects-rw`: write on
`projects` only, source in the `~/docker` repo `stacks/persistence/minio/policies/`). They are never
stored in `Settings`, logs or files. At start the runtime reads `/jsz` and refuses to run
when another durable on `BLOODBANK_COMMANDS` has a filter overlapping `bloodbank.cmd.project.artifact.create`
(it exits 1 naming that durable and creates no consumer). With `/jsz` down it binds an existing
durable but refuses to create a missing one. A durable whose config drifted is updated to the
canonical one (`ack_wait` 120 s, `max_deliver` 20, explicit ack, deliver policy `all`).

Exit codes of `run`: 0 clean stop; 1 transient failure (systemd restarts it); 2 storage not
configured (S3 credentials missing; nothing is created, no NATS connect); 3 another durable's filter
overlaps ours. 2 and 3 are permanent, and the unit
sets `RestartPreventExitStatus=2 3`. `run` cannot be combined with `--status` / `--dead-letters`.
A clean stop removes the metrics textfile.

The unit is a template, never installed or enabled by the repo:
`ops/systemd/artifact-service/bloodbank-artifact-service.service` (real storage by default; the header
shows the optional fake-storage drop-in). Live store proof (runtime up under `op run`):
`op run --no-masking --env-file ops/systemd/artifact-service/artifact-service.env.op -- python3 ops/live/artifact-service-store-proof.py`
(A, A2 with fewer files, late resend B; anonymous GET checks; fact in Candystore; scope: a put to
`share` is denied). Bus-only probe: `python3 ops/live/artifact-service-command-probe.py`;
stream size: `python3 ops/live/command-stream-report.py`. Both need nats-py (the mise python has it).
Evidence: `ops/live/evidence/artifact-service-1-3/` and `artifact-service-1-4/` (before/after MinIO state, proof transcript).

A verify mismatch, a 404, a 5xx or a network error is transient: the pipeline naks with backoff and
delivery 20 answers `failed` with a dead letter. A host with no bucket entry is `rejected`
(`host_unavailable`). The S3 client drops `Expect: 100-continue`, because behind Cloudflare a
denied put otherwise hangs until the read timeout.

## Ports

`Delivery` (one message: payload, `num_delivered`, headers, `ack`/`nak`/`progress`), `Store`
(`put`/`list_keys`/`delete`), `Verifier` (`sha256`), `Bus` (`publish_reply`/`publish_fact`),
`Policy` (`check` returns a `Refusal` or None), `Hubs` (optional), `Staging` (optional,
`fetch`), and a clock. An adapter plugs into one port; the pipeline never changes.

## Tests

```bash
cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider
```

Needs `jsonschema` (the validator) and nothing else: no nats-py, no boto3. Runtime imports live
only under `artifact_service/adapters/` (`nats_bus.py`, `s3_store.py`; boto3 is imported lazily inside `make_client`).
