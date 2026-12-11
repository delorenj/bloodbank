# Ephemeral secret ingress and one-time handle contract

**Status:** BB-84 specification, not an implemented or deployed capability. The
requirements below are normative for a conforming implementation; they do not
change existing schemas, validators, stream configuration, or the
[Bloodbank event naming contract](../event-naming.md). BB-85, BB-86, BB-87 and
MOBI-82 must deliver and verify their respective parts before this path is used.

## Scope and decision

A Bloodbank command that needs a short-lived secret uses the same adapter seam,
regardless of the secret's application. MOBI-82 wireless pairing is the first
use, not a special transport. The producer submits the secret to the **live
target consumer's** memory-only ingress on core NATS, then puts only an opaque,
bound, single-use handle in a separately registered durable command. The
consumer redeems locally and disposes of the secret. The core request/reply
protocol is not a CloudEvent, a durable command, or a new CloudEvents type.
The durable command must independently satisfy the existing naming, envelope,
schema, staleness, and authorization contracts.

Alternatives: placing the secret in a durable command/reply (rejected: file
retention), or a one-off pairing-only channel (rejected: duplicates a general
command need). This choice uses `dogfood-the-platform`, `build-lego-not-statues`
and `belsky-doctrine`: one level up is any Bloodbank command requiring a
short-lived secret, with a thin application adapter, not a general secret vault.

## Topology and trust boundaries

The proposed request namespace is
`bloodbank.ephemeral.<consumer>.<instance>.<caller>.submit`. Each placeholder
is a single configured, non-wildcard NATS token. It identifies a provisioned
consumer, its running instance and a caller-specific ingress route; it is not
proof of identity by itself. Exact allocation and provisioning are future work.
There is no durable subscriber or JetStream publish on this protocol.

The checked-in [stream manifest](../../compose/nats/streams.json) contains
`gib.evt.>`, `bloodbank.evt.>`, `bloodbank.cmd.>` and `bloodbank.rpy.>`;
none matches this namespace. Both Bloodbank commands and replies are file-stored
for up to seven days. Before enabling ingress, BB-87 must compare the **full
subject languages**, including `*` and `>` and all streams/accounts that can
receive the messages, against this entire namespace and the private reply
namespace. A catch-all such as `bloodbank.>` overlaps: fail closed until removed
or isolated. Repeat on topology changes. Checked-in configuration alone is not
proof of deployed topology; imports, mirrors, sources and account routing also
need review. Core NATS publish is not a persistence guarantee when a stream
matches it. No logs, wire taps, bridges or diagnostic subscribers may capture
these payloads either.

NATS normally does **not** expose a trustworthy publisher principal to the
subscriber. A plaintext caller or host field is not authentication. A viable
baseline requires all of the following, provisioned before use:

1. TLS with server authentication on every network hop, including clients to
   NATS and broker-to-broker links carrying the traffic. Broker authentication
   gives each caller its own non-shared credential and NATS authorization grants
   it publish on only its own exact submit route(s). The consumer subscribes
   only to its provisioned routes and maps the received subject to the caller
   and allowed host/operation via trusted local configuration. No other
   principal may publish to that route. Wildcard publish grants, shared caller
   credentials, untrusted account imports, or a route with an ambiguous mapping
   make it unsafe. Verify effective permissions, not just intended policy.
2. The consumer is authorized for its instance and host. It authorizes the
   trusted caller against the requested target, host, operation and size before
   storing a secret. Claimed caller/host values are inputs to compare, never
   authority. Its ingress and command executor share the same process-local
   store; redemption is an internal call, not an unauthenticated NATS endpoint.
3. Each caller uses a private, unguessable reply inbox outside all stream
   filters. Broker permissions restrict subscription to that caller and restrict
   publishing to the intended consumer; the consumer accepts only reply
   subjects in the configured private namespace for that caller. Dynamic
   response permissions may be used only if they enforce those restrictions;
   an arbitrary caller-supplied reply subject is not acceptable. Prevent other
   callers, broad subscribers and reply publishers from observing or forging
   replies. Reject requests with absent or unauthorized reply subjects without
   sending secret material anywhere.
4. A durable command's `actor`, `requested_by`, host, subject, command ID and
   handle are not authenticated by their presence. A conforming command
   adapter verifies a cryptographic producer signature from a trusted,
   independently provisioned identity key, or an existing trusted gateway's
   equivalent authenticated provenance, **before** redemption. The verified
   principal must equal the route-mapped caller. The proof must bind the exact
   command ID, target consumer and instance, host, operation, handle and all
   effect-bearing payload fields using a deterministic encoding. Compare these
   values against the stored binding. Signature/provenance is not a secret and
   is not inferred from a self-asserted envelope field. If the deployed command
   path cannot provide and validate that proof, fail closed; do not claim
   caller/host binding from NATS delivery or a random handle alone.

The transport must enforce payload and request-rate limits and restrict ingress,
commands, replies, process memory and diagnostics to the necessary principals.
This contract requires those protections; it does not authorize changing live
credentials or broker permissions in BB-84.

## Interfaces and binding

These are required fields and semantics for implementation, not a claim that
current tools accept them. A serializer and version negotiation must be agreed
by BB-85/86 before interoperability; do not publish the illustrative names as
registered event types.

| Boundary | Required interface |
| --- | --- |
| Producer → ingress | Private request with `secret` bytes, preallocated unique `command_id`, target consumer and instance, intended host and operation. The consumer derives caller from its protected route, authorizes all requested scope, and enforces bounded size and lifetime. A payload identity cannot override route identity. |
| Ingress → producer | On success, a private response with `secret_handle`, target instance and expiry; it contains no secret. On failure a fixed safe code only. Submission creates one entry, and success is sent only after it is stored in live memory. |
| Producer → command | Registered schema-defined command data contains `secret_handle` and `secret_ingress_instance`, never the secret. The command also carries a verified proof as described above; the schema must specify its location and the canonical signed fields. Existing command IDs, correlation, delivery and idempotency rules still apply. |
| Executor → local store | Internal `redeem(handle, verified_principal, command_id, consumer, instance, host, operation)` after schema, proof, policy and staleness validation. Check the full stored tuple atomically with availability and expiry. Return secret bytes at most once to the authorized executor, or a safe code. |

The handle is an opaque fixed-length base64url encoding of at least 256 bits
from a cryptographically secure random generator; it contains no secret,
identity, timestamp or recoverable data. Its lookup record binds the route's
authenticated caller, preallocated command ID, target consumer, live instance,
host and operation. A handle is not standalone authority, but is still sensitive:
never log it while usable, never print it in diagnostics or errors, and never
copy it to events or replies. Only its intended command field may carry it in
the durable stream. The command signer must bind every action parameter as
above, not just a handle and an asserted host. If the executor cannot prove
that the fetched command is for the issuing live instance, it must not redeem.
Instances must not forward or share their stores; a command arriving at a
different instance fails safely rather than searching other instances.

The current [device enrollment schema](../../schemas/bloodbank/project/device.enroll.json)
is closed and explicitly rejects pairing codes, pairing handles and secret
references; it remains authorized-device-only. This document does **not** add
an exception or name a new command type. A future pairing command needs its
own reviewed, registered schema and naming-contract-compliant address; do not
reuse or silently broaden `project.device.enroll`.

## Lifetime, state and failure semantics

Ingress keeps secrets and handle records only in the issuing process's memory,
never a database, disk, swap-backed spool, external secret store or durable
queue. Disable core dumps and prevent swapping of secret-bearing memory where
supported; if the deployment cannot meet the memory-only guarantee, do not
enable the path. Limit copies, avoid immutable string copies where feasible,
clear mutable buffers promptly and release references; managed runtimes cannot
promise perfect physical zeroization. Scrub request buffers after processing.
No persistence, crash dump or telemetry is an acceptable recovery mechanism.

Expiry uses a consumer-local monotonic clock: default five minutes from accepted
submission, configurable only downward. The consumer enforces expiry on every
redemption and actively removes expired entries, including idle entries. An
instance restart loses every entry; a fresh unique instance identifier prevents
old handles resolving against new memory. Memory pressure, shutdown and other
disposal invalidate affected handles. Use/disposal must remove the stored
secret immediately; all executor copies are released/cleared in `finally`,
including on failure. A handle is never reactivated after expiry, use or restart.

For a live entry, authorization, expiry test and transition from available to
consumed are one atomic operation. Exactly one concurrent valid redemption can
obtain the secret; losers get no secret. Invalid or unauthorized attempts do
not consume a valid entry. The consumer must not hold a lock across external
pairing or command execution. Before redemption, atomically claim the verified
command ID in a durable, non-secret execution journal; persist an intent state
that prevents a second executor from running after a crash. The journal must not
store secret bytes or usable handles. A crash after this claim but before the
terminal outcome is treated as uncertain unless reconciliation proves otherwise.
Successful redemption means **at most one handoff**, not exactly-once delivery
or exactly-once external effect.

| Condition | Required safe behavior |
| --- | --- |
| Invalid, expired, already redeemed, disposed, wrong instance or restart | No secret and no action. Externally use `secret_unavailable`, with `retryable: true` meaning a **new submission and new command** may be attempted, not that this handle can be retried. Do not reveal which state existed. |
| Unauthorized or scope/proof mismatch | Refuse before redemption and action; return the same non-enumerating `secret_unavailable` to an untrusted caller. Never consume another caller's valid entry. Configuration/authentication failure must fail closed. |
| Concurrent redemptions | One authorized winner at most; all others get `secret_unavailable`; never duplicate the secret. |
| Ingress unavailable, no responders, rejection, or timeout | Do not issue a command with a missing/unconfirmed handle. Report a fixed safe `ingress_unavailable` or `submission_unknown`; no secret or usable handle in the error. A timeout may mean the submission was accepted but its response lost: do not automatically retransmit the secret. Abandon the uncertain entry to expiry; explicitly start a fresh submission with a new command ID if the user/workflow can supply a fresh secret. |
| Command delivery delayed beyond expiry or instance restart | Return `secret_unavailable`, retryable only via fresh secret issuance and a new command. Record/publish a schema-valid terminal failure then ack or term according to the consumer's contract; no endless redelivery of the dead handle. |
| Consumer crash, lost response, or failure after redemption | Handoff or external effect may have happened even if no success was observed. Do not replay or automatically resubmit the secret, reuse the handle, or blindly rerun the action. Mark `execution_uncertain` with a safe message; reconcile the real external state before an explicit new attempt. If success is provably recorded, return the recorded result without re-execution. |
| Duplicate command delivery | Before redemption, use the command's verified ID and effect idempotency contract to prevent parallel executions. A duplicate of a terminally recorded result returns that safe result; an in-flight/uncertain prior attempt is not executed again. A duplicate after lost volatile state is not assumed safe: use a durable **non-secret** execution journal or equivalent reconciliation, never a stored secret or reusable handle. |

`execution_uncertain` is not an assertion that the external action failed; it
must not be advertised as safe for automatic retry. Implementations map these
semantic codes to their registered command reply/failure schema without inventing
a CloudEvents type. Safe errors contain only fixed code, retry classification
and non-sensitive correlation identifiers, never payloads, raw exception text,
input fragments, secret bytes, usable handles or credentials. Do not log wire
bodies, CLI stdin/TTY, command data containing usable handles, traces, core
NATS request/reply payloads, crash dumps or diagnostic captures. Disable
broker protocol tracing on this path. No secret may enter command or reply
streams, events, logs, metrics labels, traces, error reports or diagnostics.

## Producer workflow and MOBI-82

1. The producer obtains a fresh secret via protected stdin or an interactive
   TTY with echo disabled; never argv, environment variables, shell history,
   temporary files, or ordinary stdout. `bb-emit` currently accepts JSON via
   stdin or `--data`; that is **not** a secret ingress interface. BB-86 must
   implement the protected intake and avoid terminal echo, error or subprocess
   leakage. No secret-bearing example command is provided here.
2. It allocates a command ID, selects an authorized target instance/host and
   operation, submits over its protected ingress route and receives a handle on
   its private reply inbox. An unconfirmed submission never causes command send.
3. It constructs and signs the registered command with that same ID, target,
   scope and handle; only the handle is durable. It follows the command's
   established publish/ack and idempotency rules. A lost publish acknowledgement
   is not evidence the command failed: reconcile delivery/status before a fresh
   attempt; never blindly republish with a replacement handle under the old ID.
4. The live consumer validates the schema, staleness and trusted proof; it
   atomically redeems the matching handle, executes the operation once under its
   non-secret execution journal and disposes of the secret. It publishes only
   the schema-valid, sanitized outcome. Staleness is checked both at fetch and
   immediately before action under [command staleness](../command-staleness.md).
5. For MOBI-82, the operator supplies the wireless pairing code through that
   protected input; the mobile-deploy-hub pairing adapter redeems and uses it
   against the intended device/host, then clears it. After an uncertain outcome,
   inspect the real device authorization state before issuing a fresh code and
   new command. Pairing itself and the new registered pairing command are not
   implemented here; the existing authorized-only enrollment flow stays intact.

## Delivery and verification obligations

* **BB-85 — ingress and live consumer:** implement the core request/reply and
  in-process store, authenticated route mapping and signed/trusted command
  binding, expiry, restart invalidation and atomic single redemption. Prove the
  actual live consumer execution path in isolated tests, including unauthorized
  callers, forged identities, wrong scope/instance, concurrent claims, expiry,
  restart, ingress timeout, crash before/after redemption and uncertain external
  effect. Capture logs/traces/errors and prove neither secret nor usable handle
  appears. No mocked store alone establishes live-path acceptance.
* **BB-86 — producer:** deliver protected stdin/TTY acquisition and ingress
  submission, safe command assembly/signing and failure handling. Test echo,
  argv/environment/process inspection, output/error redaction, timeout and
  lost PubAck behavior, no command on unconfirmed ingress, and fresh-secret
  retry. Never test with real secrets or live shared services by accident.
* **BB-87 — independent schema/topology guard:** author and verify the eventual
  registered command's closed schema and validation path, rejecting secret
  fields and inappropriate handle placement. Prove the entire ephemeral and
  private-reply namespaces do not overlap **any** stream's wildcard language,
  including adversarial `*`/`>` cases and changed topology. Verify deployed
  effective routes, account imports and permissions before activation, not only
  the checked-in manifest. Schema guards cannot detect arbitrary secret bytes
  smuggled into otherwise permitted free text: enforce closed fields, input
  discipline and redaction in producers/consumers too.
* **MOBI-82 — application:** prove the real pairing adapter uses the above
  consumer seam and device/host binding; verify successful pairing, invalid or
  expired code, expiry/restart, duplicate delivery, failure after redemption,
  and device-state reconciliation after an uncertain effect. Then separately
  enroll the now-authorized device using its existing contract.

## Decisions required before implementation/activation

The baseline security properties above are mandatory; the following choices are
not settled by this document and require joint implementation/security review:

* Allocate canonical consumer/instance/caller tokens and private inbox layout;
  prove actual NATS account isolation, reply ACLs and non-overlap at deployment.
* Select the existing trusted gateway provenance mechanism or signing format,
  key provisioning/rotation, deterministic signed encoding and schema location;
  prove verified identity survives durable delivery without trusting envelope
  assertions. Until then, command redemption is blocked.
* Choose exact request/response encoding, payload limits, timeout and disposal
  scheduling; agree instance selection and safe behavior during restarts and
  rolling updates. The five-minute maximum is not the command staleness bound.
* Specify each command's execution journal, terminal reply mapping, idempotency
  and external-state reconciliation, including a crash after effect but before
  receipt. Determine how a caller safely obtains a genuinely fresh secret.
* Review the new pairing command's schema/name and deployment sequence without
  weakening the existing enrollment schema; independently verify all four
  work items. This specification is not evidence of their live acceptance.
