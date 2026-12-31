# Why a startup-context handler failed (BB-64, CANDYS-83)

The `candystore-context` handler runs the CandyStore CLI at the start of every agent session. Its wrapper always
exits 0, so a hook never blocks an agent, and the CLI's own error used to be thrown away. Each execution in
`bloodbank.agent.hook.updated` and in the receipt journal now also carries:

- `child_exit_code`: the CLI's measured exit code, 0 included. Null when it was not measured.
- `child_state`: `exited`, `terminated` (a signal, negative exit code), `wrapper_deadline`, `spawn_failed`,
  `not_started` or `unknown`.
- `failure_category`: `connection`, `timeout`, `server`, `malformed_response`, `validation` or `unknown`. Null when
  the execution succeeded or was skipped.

`exit_code` keeps its meaning: the wrapper's own verdict. A CLI exit of 2 is a failed lookup, never a request to
block the agent.

## Where the category comes from

With `--hook-outcome`, a failing CLI prints exactly this on stdout and exits non-zero:

```json
{"status":"failed","failure_category":"connection"}
```

CandyStore sets the category where it catches the error (`candystore/cli.py`, `ClientError.category`). The hub accepts
only those two keys and only the six values above. Anything else, such as an extra key, text on stderr or a signal,
becomes `unknown`, and a failure that exits 0 is `malformed_response`. No stdout, stderr, message, URL, prompt or
command is stored.

The hub reads at most 1 MiB of strict UTF-8, refuses duplicate keys, nested values and lone surrogates, and injects
context only from a valid success. The limit applies to parsing: `subprocess.run` still buffers all the output first.

## Older receipts

The journal gains three nullable columns (`user_version` 4). Nothing is backfilled and stored envelopes keep their
bytes, so earlier failures stay unexplained, including the five from 2026-11-22.

## Tests

```sh
CANDYSTORE_CLI_SOURCE=~/code/33GOD/candystore python3 -m pytest services/hook-hub/tests/test_child_evidence.py -q --basetemp /tmp/b64
```

Without `CANDYSTORE_CLI_SOURCE` the tests of the real CLI are skipped. Keep `--basetemp` short: a Unix socket path may
not pass 108 bytes.
