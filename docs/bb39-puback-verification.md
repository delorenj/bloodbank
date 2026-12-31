# BB-39 candidate verification

Base `eab8c66c0b241f0c1ee4bf97bc56958c4b7f1a3f`; initial checkpoint `08fefd0f2d0c8f9d4aba838f53149eec9df35cdd`; canonical integration checkpoint `a4b7c07b42a3bad2f79710f101e38d2120018ced`. The parent verified the reviewed source `9a314c66f8b34cd5b7d04975ae12bdb6bc0ded9c` at `origin/main` after an explicit push, with all four ticket commits as ancestors. This records source delivery, not deployment.

The shared lifecycle publisher uses a unique inbox and requires a positive integer PubAck from `BLOODBANK_EVENTS`; Deckard attention retains bounded core-NATS best effort. SQLite receipt migration and observation projection carry nullable stream and sequence; `sent_unacked` does not claim loss. A later local error must not erase confirmed storage.

## Executed evidence

All disposable data used active-profile scratch; no production broker or hooks were invoked. Logs are `bb39-*` under `/home/delorenj/.hermes/profiles/bloodbank-pm/cache/scratch`.

- `TMPDIR=$SCRATCH BLOODBANK_ASM=false BB_HOOK_HUB=off mise run smoketest:schemas` exited 0 (`bb39-schemas-final2.log`). This follows an earlier failed run caused by host-installed nats; the interpreter-negative test now uses an isolated stdlib venv.
- Isolated full `services/agent-hooks/tests`: exit 0, 718 passed and 1293 subtests passed (`bb39-agent-full7.log`). Used scratch HOME/XDG/TMPDIR, ASM false, hub off, loopback port 1 and `SKILLEX_ALL_SKILLS=/home/delorenj/code/skillex/all-skills`.
- Isolated relevant hook-hub tests (`test_bb39_puback.py test_publisher_receipts.py test_receipts.py test_observations.py test_publish_replay_process.py test_socket_activation.py`): exit 0, 72 passed (`bb39-hub-relevant.log`). Python 3.14 was used for socket activation; HOME/XDG/TMPDIR were scratch and broker default loopback port 1.
- Full hook-hub suite: exit 1, 614 passed, 23 skipped, 212 subtests passed; one unrelated existing `test_crank_keys_guard.py::CrankKeysGuard::test_alias_unwrapping` failed (`bb39-hub-full8.log`). No guard code was changed.
- `TMPDIR=$SCRATCH python3 ops/smoketest/bb39_jetstream_puback.py`: exit 0 (`bb39-canonical-integration-final.log`). Disposable `nats:2-alpine` container, random loopback port, memory-only stream, stopped on exit. Canonical `publish.py --client claude --hook PostToolUse --report` emitted event `c61ca50f-80b8-485a-96bb-6da9c11fe444`, acknowledged `BLOODBANK_EVENTS` seq 1; the retrieved 1375 bytes matched the pinned generated envelope exactly. Parsed report, reopened SQLite receipt, and schema-validated observation projection retained the same ID/status/stream/seq. An unmatched lifecycle subject reported failed, with no sequence, also persisted and projected.
- Initial transport-only proof event `c81c6b2a-eb3f-4c17-980b-0a5e15b123f3`: 134 exact bytes at seq 1; unmatched subject rejected. This historical result is superseded by the canonical publisher proof above.

## Focused acceptance matrix

Command, exit 0, **56 passed in 3.85s** (`bb39-matrix-final.log`):

```sh
D=/home/delorenj/.hermes/profiles/bloodbank-pm/cache/scratch
env TMPDIR="$D" HOME="$D/bb39-hubhome" XDG_STATE_HOME="$D/bb39-hubhome/state" \
  XDG_CONFIG_HOME="$D/bb39-hubhome/config" BB_HOOK_HUB=off BLOODBANK_ASM=false \
  /home/delorenj/.local/share/mise/installs/uv/latest/.mise-bins/uv run \
  --python /home/delorenj/.local/share/mise/installs/python/3.14/bin/python3 \
  --no-project --with pytest --with jsonschema python -m pytest -q --basetemp="$D/b39" \
  services/hook-hub/tests/test_bb39_matrix.py services/hook-hub/tests/test_bb39_puback.py \
  services/hook-hub/tests/test_publisher_receipts.py
```

- AC1/2/5: real shared `run` and transport against an owned loopback fake broker, then `decode_result`, SQLite close/reopen/detail and schema-validated observation for each response. Fragmented valid ack proves pinned ID/stream/seq; PONG, wrong inbox or SID stall to `sent_unacked`; malformed/wrong stream/zero/bool/error ack, `-ERR`, 503, EOF, connect refusal and injected frame-send timeout fail without storage metadata.
- AC3: injected resolver/connect and actual greeting/ack stalls, plus combined DNS/greeting consumption, use a single 100 ms transport budget and a declared 200 ms tolerance. Both fail-open and strict modes and invalid nan/inf/zero/negative timeouts are tested; disabled and unsupported paths remain skips. Connect timeout injection honors the timeout supplied to the socket; it is not a real network blackhole.
- AC4: actual PubAck followed by injected post-publish error goes through `publish.py` main in both strict and default mode, then receipt and projection retaining stored metadata. An actual pre-column legacy SQLite database is migrated and reopened with null ack fields; replay with only a published step reports unknown, not a fabricated ack. The replay control first published under the current producer, not a historical binary.
- AC6: the disposable real JetStream integration above proves canonical publisher bytes/sequence and negative unmatched subject. Deckard best-effort coverage is included in the earlier full agent-hooks suite.

## SPEC repair: lossless large sequence receipts

The independent SPEC review at `e4634bd8c7d2f3d6c8ae2fbc863bb7110f2956ee` found that SQLite's signed INTEGER rejected a valid correlated positive sequence. Receipt storage now retains existing signed-range integers and nullable legacy rows, and stores larger values in a nullable decimal TEXT companion, avoiding SQLite numeric-affinity conversion to float. Detail, history, and observation projections convert the exact decimal back to a Python integer and hide the internal column. No sequence cap was added. Existing confirmed storage remains preserved across later failed updates.

Focused command, exit 0, **75 passed in 4.13s** (`bb39-seq-regression-final.log`):

```sh
D=/home/delorenj/.hermes/profiles/bloodbank-pm/cache/scratch
 env TMPDIR="$D" HOME="$D/bb39-hubhome" XDG_STATE_HOME="$D/bb39-hubhome/state" \
 XDG_CONFIG_HOME="$D/bb39-hubhome/config" BB_HOOK_HUB=off BLOODBANK_ASM=false PYTHONDONTWRITEBYTECODE=1 \
 /home/delorenj/.local/share/mise/installs/uv/latest/.mise-bins/uv run \
 --python /home/delorenj/.local/share/mise/installs/python/3.14/bin/python3 --no-project \
 --with pytest --with jsonschema python -m pytest -q -p no:cacheprovider --basetemp="$D/bb39-seq-tests" \
 services/hook-hub/tests/test_bb39_matrix.py services/hook-hub/tests/test_bb39_puback.py \
 services/hook-hub/tests/test_publisher_receipts.py services/agent-hooks/tests/test_puback_bb39.py
```

The actual publisher/fake-broker/report/decode/SQLite-close-reopen/detail/history/JSON-Schema observation path passed with `2**63-1`, `2**63`, `2**64-1` and `2**80+13`; raw SQLite type assertions confirm no floating-point conversion. Migration tests retain an existing signed-max stored row, a NULL legacy row and historical outbox bytes. The independent reviewer probe `bb39-spec-seq-probe.py`, rerun with the same isolated uv dependencies, exited 0 and printed `receipt_success` for event `a7f8d01a-49c8-4b08-8973-9c550ee65b26`, stream `BLOODBANK_EVENTS`, seq `9223372036854775808` (`bb39-spec-seq-probe-after.log`). This is a fake-broker boundary test, not a high-volume live JetStream observation.

## Final independent review and parent integration

Independent [SPEC re-review](bb39-spec-review.md) and [QUALITY review](bb39-quality-review.md) both passed against exact source `9a314c66f8b34cd5b7d04975ae12bdb6bc0ded9c`; their bounded checks and limitations are preserved in those reports.

The parent reran the integrated gates at that source: full agent-hooks exited 0 with 718 passed and 1293 subtests passed; the schema gate exited 0. Full hook-hub exited nonzero with 653 passed, 23 skipped, 212 subtests passed and one `CrankKeysGuard.test_alias_unwrapping` failure. The parent reproduced the same failure on unchanged base `eab8c66c0b241f0c1ee4bf97bc56958c4b7f1a3f`; full hub is **not green**.

The parent also reran the disposable canonical JetStream integration: exit 0; event `0cf6b8fb-32fd-4807-98e3-74a9d710b918`, `BLOODBANK_EVENTS` seq 1, 1375 exact bytes, with report, reopened receipt and validated observation agreeing. The unmatched subject failed with no seq. No production broker, hooks or consumers were used. The initial isolated-HOME uv invocation failed mise trust; the parent used the absolute mise-resolved uv binary without changing trust settings. CI discovery of these focused tests remains a nonblocking follow-up.
