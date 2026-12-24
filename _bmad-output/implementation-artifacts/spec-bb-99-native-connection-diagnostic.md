---
title: 'BB-99 native connection diagnostic'
type: 'feature'
created: '2026-12-20'
status: 'done'
baseline_commit: 'c27dc63daf572208df4dcc8cee007f0d76209351'
route: 'dispatch'
review_loop_iteration: 1
context: []
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Scheduled callers of the native Bloodbank publisher lack a supported connection-only check; the value/evidence crank is the first caller. Its scheduled route is unproven, not established broken.

**Approach:** Add one standalone stdlib diagnostic for the native default endpoint and credential-free acknowledged-publisher connection policy. It is connection evidence only, not an alternate publisher.

## Boundaries & Constraints

**Always:** Source and tests are additive. Independent SPEC then QUALITY review must inspect the exact local candidate; parent supplies reviewers. Candybar owns effective executor-context projection; its agreement is a prerequisite for scheduled-context acceptance and completion, not isolated implementation. Test only disposable controlled endpoints. Future real-context use requires separate explicit authorization.

**Never:** Edit `bin/bb-emit`, `bin/bb`, `cli/bb.py` or `cli/bb.usage.kdl`; publish, subscribe, retrieve messages, create consumers, start gateway, access credentials, scrape environments, execute jobs, deploy, restart, enable, modify schedules, push or merge. No output may claim publish authorization, PubAck, gateway execution or first-fire success.

## I/O & Edge-Case Matrix

| Given | When | Then |
|---|---|---|
| Controlled endpoint sends valid INFO and PONG | Diagnostic performs handshake | `connected_pong`, exit 0; connection evidence only |
| Controlled endpoint refuses TCP or returns `-ERR` | Diagnostic runs | `tcp_refused` or `server_error`, respectively; exit 1; never expose server text |
| Peer closes, stalls, fragments, or sends malformed/oversize frames | Diagnostic reads | Reassemble valid fragments; otherwise `eof`, `timeout`, or `protocol_error`, exit 1 |
| TLS-required INFO | Diagnostic reads INFO | `unsupported_tls`, exit 1; never send plaintext CONNECT |
| Invalid CLI arguments | Diagnostic invoked | `invalid_arguments`, exit 2; no socket and no argument echo |

</frozen-after-approval>

## Owner Agreement and Remaining Acceptance

The [Candybar owner disposition](https://s3.delo.sh/projects/candybar/2026-12-20/bb99-candybar-owner-response/disposition.md) accepts the narrow handoff for `dd2e008e9cb4e2a437c81534a7d65cbcfbdb3432` and the then-proposed documentation. It does not accept the whole ticket, establish a live result, or authorize a production run. Independent SPEC then QUALITY passed on `d11090325b77669c2a148867ce5f9811f4a2b962`; parent will obtain sequential confirmation of the subsequent metadata-only revision. Scheduled-child representativeness remains unproven until supported by actual evidence; missing child identity does not block a separate authorized basic check.

## Code Map

- `bin/bb-emit:237-263,419-420`: `--ack` uses IPv4 default `127.0.0.1:4222`, CONNECT with `verbose:false`, `pedantic:false`, `headers:true`, `name:bb-emit`, `lang:py-stdlib`; then SUB/PING. Reuse only endpoint and CONNECT identity/options, never call publisher or send SUB.
- `bin/bb:24-26`, `cli/bb.py:313-340,818-820`: launcher imports `bb.main`; `emit` executes in-repo emitter using `sys.executable`. A resolved launcher alone does not prove emitter revision or child context.
- `cli/bb.py:92-129`: doctor checks files, not connections. `NATS_URL` and gateway resolution are not native endpoint policy.
- Prior intake: `agents/hermes/pm/runtime/checkpoints/value-evidence-native-route-20261221/{handback.md,bmad-slice.md}` in primary, read-only historical evidence; do not treat configured PATH as effective PATH.

## Tasks & Acceptance

**Execution:**
- [x] `ops/diagnostics/native_connection.py` — standalone, non-publishing protocol check and stable allowlisted JSON output.
- [x] `ops/diagnostics/test_native_connection.py` — stdlib disposable-fixture protocol/privacy tests and source-policy drift guard.
- [x] `docs/native-connection-diagnostic.md` — command, limits, interpretation, and accepted Candybar handoff.
- [x] `_bmad-output/implementation-artifacts/spec-bb-99-native-connection-diagnostic.md` — parent-supplied independent SPEC then QUALITY receipts for reviewed candidate recorded below; sequential confirmation of the metadata-only revision remains with parent.

**Acceptance Criteria:**
- Given any controlled fixture, when the diagnostic runs, then captured outbound bytes are exclusively the exact CONNECT, one PING, and at most one PONG per received PING, with no SUB, PUB, HPUB, management request or message body.
- Given a connection result, when output is inspected, then only the defined fields and fixed enums appear; raw peer data, environment, exception text, argv and credential material never appear.
- Given no owner agreement or no effective context projection, when scheduled-route readiness is assessed, then context is unknown and no scheduled-context claim is made.
- Given exact candidate revision and diff, when independently reviewed, then SPEC precedes QUALITY; record findings, remediation and both review identities against that same final candidate, repeating reviews if candidate changes.

## Design Notes

**Interface:** `python3 ops/diagnostics/native_connection.py [--port PORT]`; fixed IPv4 `127.0.0.1`, default port 4222, integer range 1–65535. No hostname, URL, TLS, auth, environment, input-file, stdin or timeout options. Port override exists for isolated fixtures, not an authorization to probe. JSON stdout only: `{"schema":"bloodbank.native_connection.v1","endpoint":{"host":"127.0.0.1","port":4222,"source":"native_default"},"result":"connected_pong"}`; use source `port_override` on override. Other result enums: `tcp_refused`, `server_error`, `eof`, `timeout`, `protocol_error`, `unsupported_tls`, `connection_error`, `invalid_arguments`. Invalid arguments emit endpoint null and fixed result; suppress argparse echoes and tracebacks. Do not print arbitrary socket errors.

**Wire and bounds:** One TCP connection, no retries or DNS; monotonic 3-second total deadline covers connect, every receive and send including partial writes. Bytes buffered beyond initial INFO are rejected; unobserved kernel-queued bytes prevent proving PONG causality. If the first frame is a valid `-ERR` (space and nonempty UTF-8 text without bare CR/LF), return `server_error`; otherwise require a complete first `INFO <JSON object>\r\n`, reject `tls_required:true` and any non-boolean `tls_required`; never output INFO or server errors. Send exactly `CONNECT {"verbose":false,"pedantic":false,"headers":true,"name":"bb-emit","lang":"py-stdlib"}\r\nPING\r\n`. Until exact `PONG\r\n`, accept only exact `PING\r\n` (reply exact `PONG\r\n`), `+OK\r\n`, bounded valid `INFO <JSON object>\r\n` updates (reject `tls_required:true`), and a valid `-ERR`. Anything else is protocol error. Expired deadline takes precedence for terminal outcomes; otherwise EOF at any stage is EOF, timeout is timeout, and connection refused maps only actual ECONNREFUSED. Bound each CRLF-delimited frame to 8192 bytes including CRLF, total received to 65536 bytes, and total frames to 64; exceeding any limit fails closed. No partial or suffix matching; strict UTF-8 JSON object, no nonfinite constants or overflowing floats. Cap outbound PONGs through frame limit. Always close socket.

**Accepted handoff:** Candybar's disposition accepts existing supported read-only surfaces and established observations, not a new collector. `GET /candybars/{id}/runner` proves registered workdir and allowlisted explicit overrides only; established executor `delorenj`, ordered PATH/native resolution and same-netns observations describe the observed executor and compared process, not a future child. Preserve each original UTC time, source and object/instance; missing time or instance means freshness UNKNOWN. Numeric UID/GID, PID/start identity, netns ID, child PATH/cwd and executable/emitter revision remain UNKNOWN without supported timestamped evidence; configured unit text or repository HEAD cannot establish them. Revalidate affected existing observations only in the separate already-authorized bounded broker-check pass if necessary; this ticket authorizes no production run. The diagnostic collects none of these facts; a child-specific representativeness claim needs actual evidence. Missing child identity does not block the separately authorized basic check. No `/proc/*/environ`, broad env dump, credential collection, or new collector. Grolf / 33god-pm owns the parent check and rollout.

## Implementation Notes

Parent approved isolated implementation and corrected the handoff gate: agreement is required for completion and scheduled-context acceptance, not local coding. The owner has now accepted the bounded handoff as described above. Implementation uses the exact CONNECT literal; duplicate INFO keys fail closed. Independent SPEC and QUALITY passed on the reviewed candidate below; the parent will obtain confirmation for this later metadata-only revision.

## Spec Change Log

- Independent QUALITY review of `1dc03250bda513bbf4b8c45739bca079bc4881bf` found a late PONG could pass after the absolute deadline when the process was stopped during `recv`. Recheck after socket operations, before consuming buffered frames, and before success; preserve connection-only bytes and privacy. Deterministic-clock and owned subprocess pause regressions cover the boundary. A suspended process cannot terminate until scheduled again. The preceding SPEC pass and QUALITY changes-requested apply only to that prior candidate; both reviews must be repeated on the repaired candidate.

- Independent SPEC re-review of `fdbaaa737899878eec5b183d4136c1045560e7f0` demonstrated a peer reset after the deadline escaped the successful-return checks and was classified `connection_error`. Before mapping `OSError`, give an expired absolute deadline precedence; preserve earlier refusal/error classifications. Deterministic connect/send/recv exception regressions cover early and deadline-crossing cases. Fresh independent SPEC then QUALITY review is required for the revised candidate.

## Review Triage Log

Parent supplied verdicts for the review of `265e4d5609a7422a6c299802d95936958da7015d`. Each finding below was patched on `d11090325b77669c2a148867ce5f9811f4a2b962`; duplicate findings retain the same verdict and evidence.

| Finding | Verdict | Evidence and disposition |
|---|---|---|
| B1 — prebuffered PONG | medium | Actual CLI accepted INFO+PONG before handshake. Patched: reject already buffered bytes; real-CLI and mocked regressions plus timely control. Kernel-queued bytes do not prove causality. |
| B2 — malformed ERR | low | Bare CR/LF and invalid UTF-8 were accepted. Patched frame validation with private error output and regressions. |
| B3 — help and invalid arguments | low | Help exited before parsing the remaining arguments. Patched full validation before help, with both orders tested. |
| B4 — late terminal result | medium | Error/TLS/protocol parsing could cross the deadline. Patched terminal deadline precedence with deterministic timely and late controls. |
| B5 — native CONNECT drift guard | medium | Literal presence did not establish the written expression. Patched AST write inspection with changed-write negative control. |
| B6 — missing CI discovery | medium | Diagnostic suite was absent from the gates. Patched CI and loop wiring with a wiring guard; no CI or driver executed. |
| B7 — fixture port 4222 | low | An ephemeral bind could select the default port. Patched bounded allocator to reject 4222 before connecting. |
| B8 — numeric overflow | low | `1e999` decoded to infinity. Patched finite float validation and regression. |
| E1 — prebuffered PONG | medium | Carried duplicate of B1; same evidence and patched disposition. |
| E2 — late terminal result | medium | Carried duplicate of B4; same evidence and patched disposition. |
| E3 — help and invalid arguments | low | Carried duplicate of B3; same evidence and patched disposition. |
| E4 — fixture port 4222 | low | Carried duplicate of B7; same evidence and patched disposition. |
| V1 — missing automation | medium | Carried duplicate of B6; same evidence and patched disposition. |

## Independent Review Evidence

- Independent SPEC PASS: `d11090325b77669c2a148867ce5f9811f4a2b962`; private local receipt `agents/hermes/pm/runtime/workers/BB-99/spec-review-repaired-20261224.md`.
- Separate independent QUALITY PASS after SPEC: same reviewed SHA; private local receipt `agents/hermes/pm/runtime/workers/BB-99/quality-review-20261224.md`.
- These receipts review that exact source candidate, not the subsequent metadata-only commit. Parent will obtain bounded sequential confirmation against the latter. No production probe, push, or merge is implied; scheduled-route readiness remains unproven.

## Verification

- `python3 -m unittest discover -s ops/diagnostics -p 'test_native_connection.py' -v` — isolated fixtures only; assert exact outbound bytes, fragmentation at every boundary, refusals, EOF mid-frame, timeouts despite drip feed, frame/count/byte limits, malformed UTF-8/JSON, TLS and server errors, unknown frames, bounded PING responses and cleanup.
- Fixtures bind `127.0.0.1` ephemeral ports; refusal reserves then closes an ephemeral socket, never port 4222. Include exact output/exit schemas and sentinel secrets in fake INFO, ERR, invalid argv, environment and exceptions: none may appear. Mock timeout/refusal races where needed.
- Read native parser defaults and acknowledged CONNECT literal via AST/static source inspection without importing or executing emitter; fail drift guard if they change. Confirm explicit non-default port provenance and no environment-based endpoint selection.
- Run no other diagnostic or smoke command. Record actual controlled-test output and full candidate identity; no live success or additional owner acceptance may be inferred.
