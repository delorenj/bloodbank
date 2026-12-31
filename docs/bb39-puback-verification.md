# BB-39 candidate checkpoint — incomplete

Base: `eab8c66c0b241f0c1ee4bf97bc56958c4b7f1a3f`. This is an unfinished candidate, not an acceptance or release claim.

The shared lifecycle transport uses a unique inbox and requires a positive integer PubAck from `BLOODBANK_EVENTS`; the separate Deckard publisher retains PING/PONG best effort. The hub carries optional stream and sequence through SQLite and observation projection, with nullable legacy fields. A timeout after send is reported as `sent_unacked`, not loss.

## Executed checks

- `uv run --no-project --with pytest --with jsonschema python -m pytest -q services/hook-hub/tests/test_publisher_receipts.py services/hook-hub/tests/test_bb39_puback.py services/agent-hooks/tests/test_puback_bb39.py services/agent-hooks/tests/test_attention_transport.py services/agent-hooks/tests/test_attention_fanout.py services/agent-hooks/tests/test_turn_identity_survives_restart.py`: 58 passed, 8 subtests passed, with `BLOODBANK_ASM=false BB_HOOK_HUB=off` and active-profile scratch TMPDIR.
- `test_observations.py -k 'not offline_observation_worker'`: 25 passed, 1 deselected. The complete run failed because the scratch-root-derived Unix socket exceeded the OS path length.
- Disposable `nats:2-alpine` server on a random loopback port, memory-only stream, stopped after run: direct lifecycle transport event `c81c6b2a-eb3f-4c17-980b-0a5e15b123f3` received `BLOODBANK_EVENTS` seq 1; stream sequence retrieval returned the exact 134 bytes. An unmatched subject raised RuntimeError and had no sequence. This used a minimal synthetic event and the transport function, not the full hook/report/receipt path; it does not complete AC6.
- `mise run smoketest:schemas` failed in project-artifact contracts: two tests initially patched the old publisher seam (subsequently updated) and one assumes `/usr/bin/python3` cannot import nats, contrary to this host. A retry with `PYTHONNOUSERSITE=1` instead could not import nats in the suite itself. Schema validation, naming and earlier component gates passed, but the full chain did not.

## Required before handback as complete

Exercise full real lifecycle publisher/report to stream readback, test all negative reports through persisted receipts, DNS/connect/greeting deadlines including finite configuration edge cases, and post-publish errors. Run comprehensive isolated agent-hooks and hook-hub suites without touching live ASM/data; solve Unix socket path length without writing under `/tmp`. Resolve the schema gate's interpreter isolation and run all gates. Review transport message framing, timeout and replay semantics independently. The current commit is not ready for landing.

Logs: active-profile scratch `bb39-focused-final.log`, `bb39-integration-final.log`, `bb39-observations.log`, `bb39-schemas.log`, `bb39-schemas-rerun.log`. Temporary integration runner is `bb39-integration.py` in the same scratch directory.
