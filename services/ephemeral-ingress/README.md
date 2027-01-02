# Ephemeral secret ingress (BB-85, BB-86, MOBI-82)

Both sides of `bb-ephemeral-1`
([contract](../../docs/contracts/ephemeral-secret-ingress.md)): a caller submits
a short-lived secret over core NATS, gets an opaque one-time handle, and puts
only the handle in a durable command. The consumer redeems it in memory.

The consumer is one owner program under a process supervisor, plus the application's own
adapter, a program in any language; the producer is `bb-emit`. One command is registered,
`bloodbank.project.device.pair`, whose adapter is mobile-deploy-hub's. **It has run on
big-chungus since 2027-01-01** ([The deployment](#the-deployment)), proved with made-up
secrets; no real phone has been paired through it yet (MOBI-82).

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
| `program.py` | The adapter seam: what an adapter program is given and what counts as its answer |
| `service.py` | The owner program for any consumer: configuration, broker login, checks at start, replies, route files |
| `broker_config.py` | The broker's configuration, from the consumers' own |
| `provision.py` | The credentials, the broker's certificate and the `op run` files a deployment still misses |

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
  A refusal is recorded too: a command called unavailable never runs later.
- **Stop.** Refuse new submissions, finish the accepted ones, stop fetching,
  finish accepted commands through their acknowledgement, wipe, drop the lock. A
  command that outlasts `TimeoutStopSec` is killed and stays uncertain.

A process that asks another daemon to act (`adb pair` talks to the adb server) can
have an effect that outlives it. No process fence covers that. It is recorded as
`execution_uncertain`, and the application reconciles the real state.

The adapter holds the secret too, while it runs. No swap and a one-byte core limit cover
it (a limit of 0 would still let a crash handler such as apport take a dump). Unlike the
owner, it can be read by another process of the same user, so that user must be trusted.

## Using it for an operation

1. Register the command schema on `ephemeral-profile-guard.v1.json`, and beside it
   `<entity>.<action>.reply.json` on `ephemeral-reply.v1.json`. Declare the consumer's
   staleness bound in `compose/nats/streams.json`.
2. Write the adapter, a program in any language. It runs once per question or effect,
   with one more argument, and answers with its exit code only:

   | Argument | Standard input | Exit code |
   | --- | --- | --- |
   | `authorize` | one JSON line: `operation`, `caller`, `scope`, `settings` | 0 allowed, 1 not allowed, within 5 seconds |
   | `perform` | one JSON line: `operation`, `scope`, `settings`; then the secret's bytes to the end | 0 done; anything else is `execution_uncertain`, and so is taking longer than `operation_seconds` |

   `authorize` reads trusted local state, and runs again just before `perform`. Its
   output is discarded, because it could quote the secret. Keep the secret out of files, arguments and
   environment variables, and wait for every process you start. Take their arguments
   from code or a checked scope.
3. Try it behind the real ingress, on a private broker: `try_program.py <program>` (its
   docstring has the input).
4. Write the configuration. It holds no credentials, only the names of the environment
   variables that do:

   ```json
   {"consumer": "...", "host": "...", "state": "/absolute/private/directory",
    "operations": {"<name>": "<command schema id>"}, "operation_seconds": 60, "settings": {},
    "broker": {"url": "tls://...", "user": "...", "password_env": "...", "inbox": "_INBOX.<private prefix>", "ca_file": null},
    "journal": {"active": "1", "keys": {"1": "<variable>"}},
    "callers": [{"caller": "...", "key_id": "...", "key_env": "<variable>", "inbox": "_INBOX.<its own prefix>", "user": "..."}]}
   ```

   `settings` goes to the adapter. A retired journal key stays listed for as long as
   records made with it do.
5. Run it as the service, with `KillMode=mixed`, a finite `TimeoutStopSec` longer
   than the operation, `MemorySwapMax=0`, enough `LimitMEMLOCK`, and no `LimitCORE=0`:
   `ExecStart=python3 supervisor.py <consumer> <lock directory> -- python3 service.py <config> <program>`

It starts only on an encrypted connection to a broker whose live streams store none of
the private subjects. Then it writes `<state>/routes/<caller>.json`, the route file that
caller gives `bb-emit`, and removes it when it stops. It also stops, within seconds, when
JetStream is out of reach or a stream starts to store those subjects. It does not reconnect: a lost
broker ends the process (exit 1), and systemd starts a new owner. Exit 75 means it
refused to start.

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

## The broker

The open broker has no logins, so submissions go through a second, small one: TLS, a login
per caller and consumer, no JetStream, joined to the open broker as a leaf. Submissions and
their answers stay on it; commands, replies and JetStream cross. One command writes its
configuration for all consumers, from the same files `service.py` reads:

```sh
python3 broker_config.py CONFIG... > ephemeral.conf        # never holds a password
python3 broker_config.py --logins CONFIG... > logins       # the variables that do, one per line
```

`33god-platform/compose.yaml` has the server as `bloodbank-nats-ephemeral`, behind the
profile `ephemeral`. It reads `ephemeral.conf`, `logins` and `broker.crt` from
`BLOODBANK_EPHEMERAL_DIR` (default `~/.config/bloodbank/ephemeral`), and the passwords and the
TLS key from the environment `docker compose` runs in. The key becomes a file only in the
container's own memory. A password is 32 or more letters and digits, a letter first. The server does not start while one
is missing or different; plain `nats-server` would accept an empty one.

## The deployment

`ops/systemd/ephemeral-ingress/` holds what runs on big-chungus: one configuration and one unit
per consumer, references to the credentials in DeLoSecrets, and the broker's public certificate.
To add a consumer or a caller, edit or add the configuration, then, from this directory:

```sh
D=~/code/33GOD/bloodbank/ops/systemd/ephemeral-ingress B=~/.config/bloodbank/ephemeral
python3 provision.py $D          # makes only what is missing; commit the references it writes
python3 broker_config.py $D/*.json > $B/ephemeral.conf
python3 broker_config.py --logins $D/*.json > $B/logins
cp $D/broker.crt $B/
cd ~/code/33GOD/33god-platform && op run --env-file=$D/broker.env.op -- \
  docker compose --profile ephemeral up -d --no-deps bloodbank-nats-ephemeral
ln -sf $D/bloodbank-ephemeral-<consumer>.service ~/.config/systemd/user/ && systemctl --user daemon-reload
systemctl --user enable bloodbank-ephemeral-<consumer> && systemctl --user restart bloodbank-ephemeral-<consumer>
```

Recreating the broker ends every consumer, and systemd starts each one again. On this host the
broker is `127.0.0.1:4223`; in a container on `bloodbank-network` it is `bloodbank-nats-ephemeral:4222`.
A caller sends with the credentials in its own file:

```sh
op run --env-file=$D/<consumer>.caller-<caller>.env.op -- bb-emit --secret-tty --host 127.0.0.1 --port 4223 \
  --secret-route ~/.local/state/bloodbank/ephemeral/<consumer>/routes/<caller>.json \
  --kind command --type bloodbank.<domain>.<entity>.<action> --data '{"scope": {...}}'
```

## Before another consumer goes live

`service.py` checks what it can see from its own connection: encryption, the streams'
subjects, the staleness entry, and that no two callers share a name, login, inbox or
key. Per-caller broker permissions, account imports, key custody and a local-filesystem
lock directory on the one designated host are deployment facts it cannot prove
([release gates](../../docs/contracts/ephemeral-secret-ingress.md#activation-decisions-and-release-gates)).
Prove them live with made-up secrets first, as was done for the pairing service on 2027-01-01:

- no login, a wrong one and an empty password are refused; a caller's login can neither
  publish nor subscribe outside its own subjects;
- a service nobody serves is refused before any command is published;
- the secret is in no stream message, journal, log or Candystore row, and a command holds
  only its `scope` and the one-time reference;
- stopping the unit or the broker ends with one new owner that answers again.

## Tests

```sh
mise run test:ephemeral-ingress
```

`test_broker_config.py` runs every service test a second time on a generated broker beside
an open one.

The containment tests start real transient user services. The NATS tests start a
private server from `BB_NATS_SERVER`, `PATH`, or the local `nats:2.10-alpine`
image. Each group skips when the machine has neither.
