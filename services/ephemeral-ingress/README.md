# Ephemeral secret ingress (BB-85, BB-86)

Both sides of `bb-ephemeral-1`
([contract](../../docs/contracts/ephemeral-secret-ingress.md)): a caller submits
a short-lived secret over core NATS, gets an opaque one-time handle, and puts
only the handle in a durable command. The consumer redeems it in memory.

The consumer is a library plus a process supervisor; the producer is `bb-emit`. **Nothing is deployed, no operation is
registered, and no real secret may be sent** until the deployment gates below hold.

| File | Owns |
| --- | --- |
| `wire.py` | Strict JSON, canonical bytes, command proof, journal fingerprint |
| `contract.py` | The closed boundary: registered command schemas and their operations |
| `store.py` | Secrets in memory: binding, expiry, one redemption, wiping |
| `journal.py` | Durable non-secret record: one claim per command, one current owner |
| `ownership.py` | The `flock`, and the leases every owned step runs under |
| `containment.py` | Proof from systemd and cgroup v2 that an earlier owner is gone |
| `supervisor.py` | The service's main process: lock, one owner, proven end |
| `core.py` | Submit and execute |
| `secret_producer.py` | The producer: read the secret, submit it, publish the command |
| `nats_ingress.py`, `command_delivery.py`, `runtime.py` | NATS adapters, activation order, draining |

## How the guarantees hold

- **One owner.** The service is `bloodbank-ephemeral-<consumer>.service` in the
  user's systemd. Every descendant stays in its cgroup, even one that
  double-forks and closes its descriptors. When the main process ends, systemd
  kills the cgroup before it starts a replacement. `Core` needs a
  `containment.Fence`, which can only be built inside that service, under that
  kill mode, with no survivor beside it.
- **Handover.** Revoking stops new work at once, but ownership ends only when
  the lock is dropped, after every running step has ended. Each activation also takes the next
  epoch in the journal, so a superseded owner can neither claim nor finish.
- **Closed operations.** An operation exists only if its command schema is in the
  schema tree, passes the BB-87 guard and closes its parameters. That one schema
  checks both the submitted scope and the command.
- **Repeats.** A recorded command is answered from the journal first, even if it
  is now stale or its target is gone, so work that ran is never called unavailable.
- **Stop.** Refuse new submissions, finish the accepted ones, stop fetching,
  finish accepted commands through their acknowledgement, wipe, drop the lock. A
  command that outlasts `TimeoutStopSec` is killed and stays uncertain.

A process that asks another daemon to act (`adb pair` talks to the adb server) can
have an effect that outlives it. No process fence covers that. It is recorded as
`execution_uncertain`, and the application reconciles the real state.

## Using it for an operation

1. Register the command schema on `ephemeral-profile-guard.v1.json`.
2. Build `contract.Contract([Operation(name, schema_id, authorize, perform)])`.
   `authorize` reads trusted local state and runs again just before `perform`.
   Start child processes with `core.owner.spawn`, wait for them in `perform`, and
   take their argv from code, never from the command.
3. In the owner program: `lock, fence = supervisor.adopt(consumer)`, build `Core`
   with both and a fresh instance ID, then `await Runtime(...).serve()`.
4. Run it as the service, with `KillMode=mixed`, a finite `TimeoutStopSec` longer
   than the operation, and enough `LimitMEMLOCK`:
   `ExecStart=python3 supervisor.py <consumer> <lock directory> -- <owner program>`

## Sending a command with a secret

```sh
get-code | bb-emit --secret-stdin --secret-route route.json --kind command \
  --type bloodbank.<domain>.<entity>.<action> --data '{"scope": {...}}'
bb-emit --secret-tty ...   # asks on the terminal, without showing it
```

`--data` holds the scope only; `bb-emit` adds the secret reference and the proof. Add
`--check` to validate everything without being asked for a secret. The route file
holds no credentials:

```json
{"consumer": "...", "instance": "...", "host": "...", "caller": "...", "key_id": "...",
 "inbox": "_INBOX.<private prefix>", "user": "<broker login>", "ca_file": null}
```

The caller's two provisioned credentials come from the environment, normally through
`op run`: `BB_EPHEMERAL_SIGNING_KEY` (32 bytes, unpadded base64url) and
`BB_EPHEMERAL_NATS_PASSWORD`. They are not the secret being sent. `--host` and
`--port` name the broker, which must speak TLS.

One line ending is stripped from the end of the secret, which may be 1 to 1024 bytes.
Nothing is retried. Exit 1: no command was published. Exit 3: one may have been, so
check its outcome before starting again with a fresh secret. With `--print-ids`, 3 also
means the command was published but nothing could read its ids. 128+n: stopped by signal n.

Type the secret only after the `Secret (not shown): ` prompt. As with any program,
the terminal echoes what is typed before it, and the prompt discards that input.

## Before activation

Broker TLS, per-caller credentials and routes, private reply inboxes, stream
non-overlap, key custody, a local-filesystem lock directory on the one designated
host, and the staleness entry in `streams.json` are deployment facts. This code
cannot prove them; pass the checks in as `activation_checks`.

## Tests

```sh
mise run test:ephemeral-ingress
```

The containment tests start real transient user services. The NATS tests start a
private server from `BB_NATS_SERVER`, `PATH`, or the local `nats:2.10-alpine`
image. Each group skips when the machine has neither.
