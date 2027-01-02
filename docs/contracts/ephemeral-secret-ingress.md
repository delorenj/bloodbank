# Ephemeral secret ingress and one-time handle contract

**Status:** BB-84 specification. BB-85 implements the consumer side in
[services/ephemeral-ingress](../../services/ephemeral-ingress/README.md), and
BB-86 the producer side in `bb-emit --secret-stdin` / `--secret-tty`. MOBI-82
registered the first command on it, `bloodbank.project.device.pair`
([naming contract](../event-naming.md)), and the owner program that serves one;
that one is deployed on big-chungus since 2027-01-01
([the deployment](../../services/ephemeral-ingress/README.md#the-deployment)). The requirements
below are normative for a conforming implementation. The activation gates at the end must hold
before another consumer uses this path.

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

The open Bloodbank broker has no logins, so it cannot carry this namespace.
Submissions use a second NATS server without JetStream, joined to the open one
as a leaf node. It requires TLS and a login, and its leaf link refuses this
namespace in both directions and never sends a caller's private inbox to the
open side. The open broker therefore never carries a submission or its answer,
and a stream, trace or client there can neither see one nor forge a submission.
Commands, their replies and JetStream still cross. JetStream answers have to
enter the private inboxes from the open side, so a client there can disturb a
caller or a consumer with a forged answer; it learns no secret that way, and
redemption still needs the caller's proof.
[`broker_config.py`](../../services/ephemeral-ingress/broker_config.py) writes
that server's whole configuration, permissions included, from the consumers'
own configurations.

NATS normally does **not** expose a trustworthy publisher principal to the
subscriber. A plaintext caller or host field is not authentication. A viable
baseline requires all of the following, provisioned before use:

1. TLS with server authentication on every network hop, including clients to
   NATS and broker-to-broker links carrying the traffic. Broker authentication
   gives each caller its own non-shared credential and NATS authorization grants
   it publish on only its own submit route(s). Such a grant names the consumer
   and the caller literally and has `*` for the instance, and only there: every
   start draws a fresh instance token, so a grant for one exact route would end
   with it. A submission for an instance that is gone reaches nobody. The
   consumer subscribes only to its provisioned routes and maps the received
   subject to the caller and allowed host/operation via trusted local
   configuration. No other principal may publish to that route. Any wider
   publish grant, such as `>` or a wildcard consumer or caller, shared caller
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
   handle are not authenticated by their presence. Before journal claim or
   redemption the adapter MUST validate the entire envelope with the exact
   HMAC proof profile below. The verified key's provisioned principal MUST
   equal the ingress route-mapped caller. An unverified field, shared key,
   random handle or NATS delivery is not identity. If verification or binding
   is unavailable, fail closed.

The transport must enforce payload and request-rate limits and restrict ingress,
commands, replies, process memory and diagnostics to the necessary principals.
This contract requires those protections; it does not authorize changing live
credentials or broker permissions in BB-84.

## Interoperable protocol profile `bb-ephemeral-1`

This profile is a release requirement for BB-85/86/87, not an existing API.
The [non-production vectors](ephemeral-secret-ingress-vectors.json) contain
fixture bytes and a publicly known test key, never usable credentials. The
profile is stdlib-implementable and specifies one encoding, not negotiation.

### Encoding and value rules

Every wire payload is one UTF-8 JSON object without BOM, at most 16384 bytes;
reject malformed UTF-8, duplicate keys at any depth, trailing data, floats,
exponents, non-finite numbers, negative zero, integers outside
`[-9007199254740991,9007199254740991]`, unpaired surrogates and strings or
keys containing non-ASCII code points. All objects are closed except an
operation's explicitly registered `parameters` object and the existing
registered CloudEvent envelope; these too have schema-closed fields. No
unknown or missing fields are accepted in the structures specified here. JSON
booleans and null are allowed only where the applicable schema permits them.
A field described as `token` is 1–64 ASCII characters matching
`[A-Za-z0-9_-]+`. Command IDs are lowercase canonical hyphenated UUIDs.
Binary is unpadded canonical base64url (`A-Z a-z 0-9 _ -`), with no whitespace;
decode then re-encode and compare, rejecting padding and noncanonical bits.

For signatures and digests define `C(x)` as the UTF-8 bytes of the JSON value
serialized without whitespace, recursively sorting object keys by ASCII byte
order, using lowercase `true`, `false`, `null`, ordinary base-10 integer
notation, and JSON strings with `"` and `\` escaped, control bytes escaped as
`\b`, `\t`, `\n`, `\f`, `\r` where applicable or lowercase `\u00xx`
otherwise, and DEL (`0x7f`) escaped as `\u007f`. All other permitted ASCII
characters, including `/`, are literal.
For Python this is `json.dumps(x, sort_keys=True, ensure_ascii=True,
separators=(',', ':'), allow_nan=False).encode('ascii')` after the above
validation. Wire JSON need not itself be canonical; all signed inputs are
parsed strictly, validated and canonicalized before verification. Documented
vectors pin bytes and HMAC calculations across implementations.

### Submit and response

The core NATS submit subject is given above. The request has exactly:

| Field | Type and constraint |
| --- | --- |
| `version` | literal `bb-ephemeral-1` |
| `command_id` | canonical UUID, allocated before submit |
| `consumer`, `instance`, `host` | tokens; consumer/instance must match the protected subject, host must equal a configured identity of the live consumer |
| `scope` | the exact scope object below |
| `secret_b64` | canonical base64url of 1–1024 secret bytes; never written to a file or durable message |

The caller is obtained solely from the protected subject and mapped broker
credential, not from a request field. Authorize the entire `(caller, consumer,
instance, host, scope)` against trusted policy before accepting. A submitted
scope contains exactly `operation` (token), `resource` and `parameters`.
`resource` contains exactly `kind` (token) and `id` (1–128 printable ASCII
characters, excluding space); `parameters` is a schema-closed object whose
fields completely describe all effect-bearing arguments, with no secrets. A
resource-free operation uses exactly `{"kind":"none","id":"none"}`, explicitly
authorized for that operation. Its operation-specific schema defines permitted
parameter names, types and bounds; fields that can change the action cannot
appear elsewhere in command data. Canonical `C(scope)` must be at most 4096
bytes. The store binds the exact canonical scope bytes and all the tuple fields;
the executor compares them byte-for-byte before redemption. Scope must contain
no secret, password, code or low-entropy secret digest.

For MOBI-82 the scope operation is `wireless_pair`; resource kind is
`android_adb_pairing_service`; resource ID is the exact case-sensitive ASCII
mDNS pairing-service instance identifier, 1–128 characters as above, obtained
from the hub's trusted discovery/selection for that particular device.
Parameters are exactly `address` (ASCII DNS hostname or IP literal, 1–253
characters) and `port` (integer 1–65535). No case-folding, whitespace trimming,
DNS rewriting or other implicit normalization is allowed. The hub must authorize
that exact discovered service and endpoint for the trusted host and selected
device before accepting the secret, and re-check the same selection immediately
before use. A caller's claim alone does not prove device identity; an mDNS
service ID identifies a pairing target, not a cryptographically authenticated
hardware serial. If trusted discovery/selection cannot establish the intended
device and endpoint, refuse pairing. Every further effect-bearing pairing option
requires an operation schema revision, and is included in `parameters`.

A success response has exactly `version`, `status` = `ok`, `command_id`,
`instance`, `secret_handle`, and `expires_at`. The handle is exactly 32 CSPRNG
bytes encoded as 43 canonical base64url characters, and must be unique among
live records (regenerate on collision). `expires_at` is a UTC RFC 3339 timestamp
of the form `YYYY-MM-DDTHH:MM:SSZ`, rounded down to a whole second and no later
than the estimated wall-clock deadline. It is informational only: the issuing
instance's monotonic deadline is authoritative. Success is sent only after
memory storage. An error response contains exactly `version`, `status` =
`error`, `code`, `retryable` (JSON boolean), and `command_id` (canonical UUID
when safely parsed, otherwise null). The fixed ingress code is
`ingress_rejected`, `retryable: false`, for invalid or unauthorized requests;
`ingress_unavailable`, `retryable: true`, for known temporary inability to
store. Do not reflect inputs. For missing/unauthorized reply subjects, send
nothing. A local timeout/no response is `submission_unknown`, not a received
response and never evidence that storage failed. None of these responses contains
secret bytes.

### Durable command proof and redemption

A future registered command's `data` is exactly an object containing
`secret_ref` and `scope`; any effect-bearing parameters reside only in `scope`.
`secret_ref` has exactly `version` = `bb-ephemeral-1`, `consumer`, `instance`,
`host`, and `secret_handle`, with the same rules as submit/response. A future
closed command schema must require these fields and the proof extension below;
this document does not change the current schema or register a type.

The top-level `ephemeralproof` object has exactly `version` = `bb-ephemeral-1`,
`key_id` (token), and `mac` (43-character canonical base64url). A producer and
the target verification authority are independently provisioned with a unique
32-byte CSPRNG HMAC key per caller/key ID; keys are never shared between callers
or used for journal fingerprints. Key IDs map through trusted configuration to
one caller and its authorized scope; key rotation preserves validation through
the redelivery horizon or fails closed. HMAC grants forgery capability to every
key holder, including verifiers: protect keys accordingly. Key material is never
part of the command, logs or this repository.

To sign, remove only `ephemeralproof.mac` from the entire parsed envelope,
leaving the proof object and its version/key ID in place. Compute
`HMAC-SHA256(key, b"BB-EPHEMERAL-COMMAND-1\x00" + C(envelope_without_mac))`
and encode its 32 bytes as canonical base64url in `mac`. Verify with a
constant-time comparison after decoding; reject malformed encodings, unknown or
revoked keys and invalid MAC before any journal claim or redemption. The full
registered envelope, including all extensions, `time`, `type`, `subject`,
`source`, `actor`, IDs, delivery, idempotency key, data, schema references and
any future metadata, is covered. Validate schema, actual NATS subject equals
signed `subject`, command `id` equals `command_id`, and staleness before action.
Unknown envelope fields must be rejected by the future closed schema, never
ignored. There is no unsigned extension and no alternate gateway proof in this
profile. No secret or secret-derived low-entropy digest is signed.

The executor resolves `key_id` to the trusted caller and performs internal
`redeem(secret_handle, caller, command_id, consumer, instance, host, C(scope))`.
These arguments must exactly equal the stored ingress tuple; route subject,
instance, command target and host must agree with the local consumer and trusted
configuration. Reject a mismatched resource, endpoint, operation, parameter or
host before taking the secret. The verified command and request scope use the
same canonical object; a proof of a changed scope does not amend the original
submission. A handle is sensitive but not standalone authority: never print it
in logs or diagnostics, copy it to durable events or replies, or store it
outside its intended command field, private submit response and ephemeral memory.
An instance cannot forward or share its store.

The current [device enrollment schema](../../schemas/bloodbank/project/device.enroll.json)
is closed and explicitly rejects pairing codes, pairing handles and secret
references; it remains authorized-device-only. This document does **not** add
an exception or name a new command type. A future pairing command needs its
own reviewed, registered schema and naming-contract-compliant address; do not
reuse or silently broaden `project.device.enroll`.

## Single-owner delivery and fencing

`bb-ephemeral-1` supports **one active ingress-plus-executor process per stable
consumer**, not active-active execution. The two roles and their process-local
store share one owner lifetime. There are no competing queue subscribers, pull
workers in other processes, or overlapping active rolling instances for that
consumer. Concurrent handler tasks inside the sole owner may use the same
process-local store and shared journal. A valid handle issued by the current
owner is therefore delivered on its durable command subscription to that same
owner; JetStream's single-consumer delivery alone does not establish affinity.

A conforming deployment pins each stable consumer to one designated host and
uses an exclusive nonblocking OS advisory `flock` on a single configured,
protected **local-filesystem** lock file keyed by stable consumer. A supervisor
obtains the lock before starting at most one ingress/executor process. It passes
the locked open file description to that process and all action-capable children,
which hold it throughout their lifetimes and must not unlock it; the supervisor
also keeps it and waits for all of them to exit before closing it. Supervisor
loss causes the process tree to stop; a surviving child keeps the lock and blocks
replacement until conclusively stopped. The exclusive lock is never unlinked,
replaced, or reacquired through a different path while
in use; configuration and directory permissions prevent other processes from
replacing it. A second start that cannot acquire the lock refuses activation:
it must not subscribe, accept ingress, claim journal records, redeem, act, or
ack/term a command. A lock on a per-container filesystem, network filesystem,
or another host is not an equivalent single authority. A deployment unable to
prove these assumptions must not activate this profile.

An owner can accept ingress only after it owns the lock and has established the
exclusive executor subscription. It stops accepting ingress before stopping that
subscription. The supervisor and owner fail closed on lost ownership or inability
to establish exclusivity: stop fetching, issuing handles and starting effects;
do not claim, redeem, publish a terminal response, ack or term. Work already
received by a nonowner must remain unacknowledged for redelivery to the owner;
it cannot claim the journal or consume a secret. Permissions and deployment
controls must prevent bypass subscribers; a lock that cooperative processes use
is not itself a broker access control.

For planned replacement, stop ingress and drain in-flight work, then confirm the
old executor and its action-capable children exited and released the lock before
starting the new owner. For a crash or unresponsive owner, conclusively stop its
process tree or fence the designated host and confirm it cannot act before
starting a replacement; a timeout, expired lease, missing heartbeat, or unlocked
file alone is not proof of fencing. If proof is unavailable, remain unavailable.
Do not activate on a second host under this profile without confirmed host fencing
and an independently enforced single-host deployment. The replacement obtains
the lock, starts with a fresh instance ID and empty store, and retains access to
the same durable journal. An already-dispatched external effect can outlive a
killed process; treat its journal intent as `execution_uncertain` and reconcile,
never infer cancellation from fencing.

Only after the previous owner is conclusively fenced or stopped may the new
current owner process a verified command targeting an old instance. It checks
the shared journal first: return a matching recorded result or uncertain state
without rerunning; for a new claim it records and publishes the sanitized
`secret_unavailable` terminal outcome, then ack/term. No old handle is searched,
forwarded or redeemed. This yields a bounded failure on redelivery after
replacement, not an assertion that an unconfirmed owner is dead. An arbitrary
nonowner or a replacement attempted before fencing may neither do this nor
ack/term on behalf of the current owner.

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
not consume a valid entry. The consumer must not hold the store/record redemption
mutex or other short-lived data locks across external pairing or command execution.
The ownership `flock`, by contrast, stays held across external execution and
until all action-capable children exit. Before redemption, atomically claim the verified
command ID in the durable non-secret execution journal specified below. A crash
after claim but before terminal outcome is uncertain unless reconciliation proves
otherwise. Successful redemption means **at most one handoff**, not exactly-once
delivery or exactly-once external effect.

### Cross-instance journal and conflicts

All sequential owners of the same consumer MUST share a single linearizable
transactional uniqueness authority across restarts and replacement. Its namespace
is the stable consumer token, not the process instance. Only the fenced-in current
owner may claim; active-active instances are forbidden. No shared authority means
no execution. In one atomic transaction, claim both
`(consumer, command_id)` and `(consumer, idempotency_key)`, storing immutable
fingerprint, verified caller and intent state. A different command ID with an
already claimed idempotency key, or either key associated with a different
fingerprint, is `command_conflict`: terminal refusal, no redemption and no
prior-result disclosure. Claim and conflict checks happen after proof, schema
and policy validation but before any redemption or action.

The fingerprint is HMAC-SHA256 using a separate 32-byte CSPRNG journal key
shared only by that consumer's journal verifiers, not a caller signing key.
Compute it on the same full canonical envelope used for command proof, including
`ephemeralproof.version` and `key_id`, but excluding only `ephemeralproof.mac`:
`HMAC-SHA256(journal_key, b"BB-EPHEMERAL-JOURNAL-1\x00" + C(envelope_without_mac))`.
Store the 32-byte digest, never the envelope, proof, usable handle, secret, or a
secret digest. This keyed one-way fingerprint detects replacement handles as
well as all metadata and scope mutations without retaining a usable handle.
Verifier-controlled key custody and a 256-bit random handle prevent practical
handle recovery from the fingerprint; do not claim protection if the key leaks
or low-entropy handles are accepted. Keep the same journal key available across
all instances and throughout every retained record's lifetime. For rotation,
retain each record's nonsecret key version and compare using that historical key;
never re-key a digest without the original envelope. Missing key means fail closed.

A duplicate must pass proof and match both uniqueness keys, caller and the
fingerprint before returning any prior sanitized result. Identical in-flight or
uncertain claims never execute again; a terminal claim returns only its stored
safe outcome. Persist intent before redeeming; persist terminal outcome before
ack/term. After crash an intent without terminal outcome is uncertain, even if
no effect is known to have happened; reconcile external state without automatic
re-execution. Retain both uniqueness claims, fingerprint, state and sanitized
result for at least the maximum possible redelivery and replay horizon, starting
at the last possible first delivery; for the current 7-day command stream,
retain at least 14 days from first claim. If any spool, delayed publication,
restoration, or replay permits later delivery, extend the retention accordingly
or reject commands beyond a separately enforced signed-time acceptance horizon.
Record the chosen bound and prove it at activation. Purging while a permitted
redelivery remains possible is forbidden; journal unavailability fails closed.

| Condition | Required safe behavior |
| --- | --- |
| Invalid, expired, already redeemed or disposed | No secret and no action. Externally use `secret_unavailable`, with `retryable: true` meaning a **new submission and new command** may be attempted, not that this handle can be retried. Do not reveal which state existed. |
| Wrong-instance delivery | A nonowner never claims, acks, terms or redeems; leave the message for the current owner. A replacement owner handles an old-instance command only after conclusive fencing as specified above. |
| Unauthorized or scope/proof mismatch | Refuse before redemption and action; return the same non-enumerating `secret_unavailable` to an untrusted caller. Never consume another caller's valid entry. Configuration/authentication failure must fail closed. |
| Concurrent redemptions | One authorized winner at most; all others get `secret_unavailable`; never duplicate the secret. |
| Ingress unavailable, no responders, rejection, or timeout | Do not issue a command with a missing/unconfirmed handle. Report a fixed safe `ingress_unavailable` or `submission_unknown`; no secret or usable handle in the error. A timeout may mean the submission was accepted but its response lost: do not automatically retransmit the secret. Abandon the uncertain entry to expiry; explicitly start a fresh submission with a new command ID if the user/workflow can supply a fresh secret. |
| Command delivery delayed beyond expiry or instance restart | Return `secret_unavailable`, retryable only via fresh secret issuance and a new command. Record/publish a schema-valid terminal failure then ack or term according to the consumer's contract; no endless redelivery of the dead handle. |
| Consumer crash, lost response, or failure after redemption | Handoff or external effect may have happened even if no success was observed. Do not replay or automatically resubmit the secret, reuse the handle, or blindly rerun the action. Mark `execution_uncertain` with a safe message; reconcile the real external state before an explicit new attempt. If success is provably recorded, return the recorded result without re-execution. |
| Duplicate command delivery | The shared journal compares caller, both keys and the keyed full-envelope fingerprint before disclosing a stored result. Mismatches return `command_conflict`; matching terminal claims return their safe result, while in-flight/uncertain claims never rerun. |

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
   temporary files, or ordinary stdout. `bb-emit --secret-stdin` and
   `--secret-tty` (BB-86) do this; its ordinary JSON input via stdin or
   `--data` is **not** a secret ingress interface.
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
  in-process store, authenticated route mapping, HMAC command proof and shared
  journal, expiry, restart invalidation and atomic single redemption. Cross-test
  the exact vectors with the BB-86 producer. Exercise wrong-device and changed
  endpoint/effect scope even when re-signed; alter time, type, subject, source,
  actor, IDs, delivery and idempotency without re-signing and require rejection.
  Prove concurrent start attempts yield exactly one active owner; force a
  wrong-instance-first delivery and show the nonowner neither claims nor
  acks/terms nor redeems and the current owner executes the valid handle.
  Block external work and verify other handle expiry and redemption proceed while
  the ownership lock still excludes a competing owner.
  Exercise duplicate races within the owner, same-ID different handle/scope,
  same-idempotency different ID, and sequential-owner journal continuity. During
  restart prove fencing before replacement, refuse activation when fencing is
  unconfirmed, and deliver an old-instance command after fencing: a new claim
  receives sanitized terminal `secret_unavailable`, while an existing terminal
  or uncertain journal record is honored without re-execution. Verify retained
  records survive the delivery horizon.
  Prove the actual live consumer execution path in isolated tests, including
  unauthorized callers, forged identities, wrong scope/instance, concurrent
  claims, expiry, restart, ingress timeout, crash before/after redemption and
  uncertain external effect. Capture logs/traces/errors and prove neither secret
  nor usable handle appears. A mocked store alone is not live-path acceptance.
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
  consumer seam and trusted device/host selection; reject a different discovered
  device, address, port or any other effect mutation even if re-signed. Verify
  successful pairing, invalid or expired code, expiry/restart, duplicate delivery,
  failure after redemption, and device-state reconciliation after an uncertain
  effect. Then separately enroll the now-authorized device using its existing
  contract.

## Activation decisions and release gates

The wire profile, proof, scope binding and journal rules above are release
requirements, not deferred format choices. Before enabling them:

* Allocate consumer/instance/caller tokens and private inbox layout; prove actual
  NATS account isolation, reply ACLs and stream non-overlap at deployment.
* Provision and rotate the specified caller and journal keys; verify their
  principal mappings, effective access and retention against the redelivery bound.
* Choose stricter operational timeout/rate limits and disposal scheduling; prove
  the prescribed single-owner lock, supervisor and fencing before activation.
  Five minutes is a handle maximum, not the command staleness bound.
* Implement the mandated shared journal and each command's terminal reply mapping
  and external-state reconciliation; establish the effective retention horizon
  and how callers obtain a genuinely fresh secret.
* Review the new pairing command's schema/name and deployment sequence without
  weakening the existing enrollment schema; independently verify all four
  work items. This specification is not evidence of their live acceptance.
