# BB-39 independent SPEC re-review — PASS

- Exact candidate: `9a314c66f8b34cd5b7d04975ae12bdb6bc0ded9c`; base: `eab8c66c0b241f0c1ee4bf97bc56958c4b7f1a3f`; previous reviewed candidate: `e4634bd8c7d2f3d6c8ae2fbc863bb7110f2956ee` (ancestor). Repository: `<candidate-worktree>`. HEAD exact and worktree clean before and after.
- No blocking unmet live AC found on bounded source review and disposable tests. No repository edits, commits, pushes, board mutations, or production broker/hooks/consumers. This is acceptance evidence for this exact source SHA, not deployment verification or authority to land.
- Diff from previous review changes only receipt storage/conversion, new receipt boundary tests, and the evidence document. Transport, publisher, and prior real integration source unchanged. Previous independent report: `bb39-spec-review.md` in this scratch directory.

## Resolution of prior blocking AC4 finding

`services/hook-hub/receipts.py:46-57,238-244,478-495` retains in-range values in the legacy SQLite INTEGER column and larger ones in an internal decimal TEXT companion, preventing signed-integer overflow or numeric-affinity floating point loss. `execution_row` reconstructs the integer and hides the companion in detail, history, and the snapshot used for observations (`receipts.py:686-689,772-775,802-805`). Nullable migration preserves legacy integer/NULL values; stored evidence remains protected on subsequent updates.

Independently reran the original real shared publisher -> private fake broker -> report decode -> receipt probe: it returned `stored`, `BLOODBANK_EVENTS`, `seq=9223372036854775808`, then `receipt_success` with the same integer, replacing the prior `OverflowError` (exit 0). The updated real-boundary matrix separately asserts signed-64 maximum, maximum+1, uint64 maximum, and `2**80+13`; close/reopen detail, history, schema-valid observation and later failed-update preservation all retain the exact integer, with text storage and no leaked companion for large values. It also checks legacy stored and NULL migration plus unchanged existing observation-outbox bytes. These large values are synthetic and are not claimed as observed real JetStream output.

## Live acceptance criteria

1. **PASS, bounded:** Only the matching inbox/SID, expected stream, positive integer PubAck reports stored; fragmented valid, PONG/unrelated inbox/wrong SID, malformed/wrong stream/invalid seq/error responses and broker rejection are exercised.
2. **PASS, bounded:** Reports retain stored stream/seq; completed frame with ack timeout is `sent_unacked`; connection/EOF/send/broker errors fail without storage metadata. No claim of message loss from timeout.
3. **PASS, bounded:** One DNS-through-ack deadline; injected resolver/connect and loopback greeting/ack stalls test 100 ms budget + 200 ms tolerance and strict/fail-open behavior; disabled and unsupported skip. Connect and send stalls are injected, not a real network blackhole or saturated kernel buffer.
4. **PASS, bounded:** Prior sequence/SQLite mismatch fixed and independently checked as above. Report, reopened SQLite detail/history and schema-validated observation retain event ID/status/stream/seq; post-publish local error retains storage evidence. Legacy NULL/no-ack and old stored values survive migration. Replay test uses current producer's published step, not an executed historical binary.
5. **PASS, bounded:** Focused fake-broker and receipt regressions executed on final SHA. Deckard separate bounded core-NATS transport and fail-open behavior tested on prior candidate (6 independent passing tests); its source unchanged in the repair, and its success is `sent`, not `stored`.
6. **PASS:** Re-executed canonical publisher on final SHA against a dedicated disposable Docker `nats:2-alpine` instance, random loopback port and memory stream. Event `1c867f46-f45b-41cd-9608-4e1f7e78ba97`, stream `BLOODBANK_EVENTS`, seq 1; 1375 retrieved bytes matched exact pinned envelope; reopened receipt and validated observation agreed. Unmatched subject returned failed with no seq. Container stopped by the test.

## Independent checks — actual outcomes

Commands ran from exact candidate worktree, `TMPDIR=<scratch>`, private HOME and XDG state/config, `BLOODBANK_ASM=false`, `PYTHONDONTWRITEBYTECODE=1`; no production endpoints. pytest invoked through uv isolated Python 3.14 with pytest/jsonschema.

- Initial expanded focused suite with `BB_HOOK_HUB=off` and long `--basetemp=<scratch>/bb39-spec2.../tests`: **exit 1, 117 passed, 3 failed**. Two real client tests fail-open without executing the private hub because client `bb-hook:531-532` explicitly exits early when `BB_HOOK_HUB=off`; restart fixture failed AF_UNIX path too long before testing behavior.
- Rerun with `BB_HOOK_HUB` unset and `--basetemp=<scratch>/b39`: **exit 1, 119 passed, 1 failed**, the restart fixture again hit AF_UNIX path too long. Both previously disabled client cases passed. Test fixture itself turns off publication and points to its private hub/socket; restart fixture uses a private fake broker.
- Controlled rerun with `BB_HOOK_HUB` unset and shorter newly created `--basetemp=<scratch>/b`: **exit 0, 120 passed in 11.93s**. Files: `test_bb39_matrix.py`, `test_bb39_puback.py`, `test_publisher_receipts.py`, `test_receipts.py`, `test_observations.py`, `test_publish_replay_process.py`, `test_puback_bb39.py`. This includes the previously failing client and restart tests. Scratch root is 58 characters; shortened path avoids AF_UNIX limit without using a foreign/system temp directory.
- Original independent seq probe `bb39-spec-seq-probe.py` via the same uv Python/dependencies: **exit 0**, printed exact stored report and receipt success.
- `ops/smoketest/bb39_jetstream_puback.py` via uv Python 3.14/jsonschema: **exit 0**, real disposable JetStream result above.
- Prior independently executed Deckard test on predecessor: **6 passed**; source unchanged since.

## Limits and other gate evidence

CI workflow selects specific agent-hooks unittest files, not the new BB-39 focused matrix or integration script; no assertion of automated future execution. Full hub suite not rerun for this review and must not be described as green. Parent reports the prior full hub `CrankKeysGuard::test_alias_unwrapping` failure reproduced against unchanged base `eab8c66...`, same assertion/line; this is parent-provided baseline attribution, not independently reproduced here. Full schema and agent-hooks gates also not independently rerun in this repair round. No remote fetch was performed; a separate landing review must compare exact source with target at landing. QUALITY is separate.
