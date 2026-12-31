# BB-39 candidate verification — incomplete

Base `eab8c66c0b241f0c1ee4bf97bc56958c4b7f1a3f`; initial checkpoint `08fefd0f2d0c8f9d4aba838f53149eec9df35cdd`. This is not a landing or complete acceptance claim.

The shared lifecycle publisher uses a unique inbox and requires a positive integer PubAck from `BLOODBANK_EVENTS`; Deckard attention retains bounded core-NATS best effort. SQLite receipt migration and observation projection carry nullable stream and sequence; `sent_unacked` does not claim loss. A later local error must not erase confirmed storage.

## Executed evidence

All disposable data used active-profile scratch; no production broker or hooks were invoked. Logs are `bb39-*` under `/home/delorenj/.hermes/profiles/bloodbank-pm/cache/scratch`.

- `TMPDIR=$SCRATCH BLOODBANK_ASM=false BB_HOOK_HUB=off mise run smoketest:schemas` exited 0 (`bb39-schemas-final2.log`). This follows an earlier failed run caused by host-installed nats; the interpreter-negative test now uses an isolated stdlib venv.
- Isolated full `services/agent-hooks/tests`: exit 0, 718 passed and 1293 subtests passed (`bb39-agent-full7.log`). Used scratch HOME/XDG/TMPDIR, ASM false, hub off, loopback port 1 and `SKILLEX_ALL_SKILLS=/home/delorenj/code/skillex/all-skills`.
- Isolated relevant hook-hub tests (`test_bb39_puback.py test_publisher_receipts.py test_receipts.py test_observations.py test_publish_replay_process.py test_socket_activation.py`): exit 0, 72 passed (`bb39-hub-relevant.log`). Python 3.14 was used for socket activation; HOME/XDG/TMPDIR were scratch and broker default loopback port 1.
- Full hook-hub suite: exit 1, 614 passed, 23 skipped, 212 subtests passed; one unrelated existing `test_crank_keys_guard.py::CrankKeysGuard::test_alias_unwrapping` failed (`bb39-hub-full8.log`). No guard code was changed.
- `TMPDIR=$SCRATCH python3 ops/smoketest/bb39_jetstream_puback.py`: exit 0 (`bb39-canonical-integration-final.log`). Disposable `nats:2-alpine` container, random loopback port, memory-only stream, stopped on exit. Canonical `publish.py --client claude --hook PostToolUse --report` emitted event `c61ca50f-80b8-485a-96bb-6da9c11fe444`, acknowledged `BLOODBANK_EVENTS` seq 1; the retrieved 1375 bytes matched the pinned generated envelope exactly. Parsed report, reopened SQLite receipt, and schema-validated observation projection retained the same ID/status/stream/seq. An unmatched lifecycle subject reported failed, with no sequence, also persisted and projected.
- Initial transport-only proof event `c81c6b2a-eb3f-4c17-980b-0a5e15b123f3`: 134 exact bytes at seq 1; unmatched subject rejected. This historical result is superseded by the canonical publisher proof above.

## Remaining gaps

The full negative matrix has not been exercised end-to-end through reports and persisted receipts: unrelated/malformed/fragmented broker responses, DNS/connect/greeting/ack deadlines, explicit errors, disabled/unsupported skips, and post-publish local failure need comprehensive correlated tests. Existing transport and focused receipt tests cover subsets only. Full hub suite retains the unrelated guard failure above. Independent SPEC and QUALITY reviews are still required. Do not treat this checkpoint as review-ready completion.
