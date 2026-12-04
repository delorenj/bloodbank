# artifact-service

The single writer behind `bloodbank.project.artifact.create` (initiative I-16). A command in,
one terminal reply out, one `project.artifact.published` fact from a transactional outbox.
Design: `_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md`
(AD-10 order, AD-11 crash and replay, AD-12 concurrency). Rules while under construction: the
`artifact-service` skill (`~/code/skillex/all-skills/artifact-service/SKILL.md`).

Status (story 1.2): the stdlib-only core exists and is proven against fake ports. There is no
bus runtime (1.3), real storage (1.4), policy or hubs (1.5) yet.

## Layout

| Path | Role |
| --- | --- |
| `artifact_service/contract.py` | validate a command via `core.validate`; build the reply and the `artifact_service` fact |
| `artifact_service/ledger.py` | sqlite (WAL, 0600): `ledger`, `location`, `outbox`, `dead_letter`; one transaction per commit |
| `artifact_service/pipeline.py` | AD-10 order over injected ports; per-location serial, in-flight drop, backoff |
| `tests/` | fakes for every port; crash, replay, duplicate, supersede, dead-letter, concurrency |

State lives at `~/.local/state/artifact-service/state.sqlite3`.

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
only under `artifact_service/adapters/` (stories 1.3 / 1.4).
