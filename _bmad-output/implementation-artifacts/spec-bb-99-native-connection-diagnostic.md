---
title: 'BB-99 native connection diagnostic'
type: 'feature'
created: '2026-12-20'
status: 'in-progress'
baseline_commit: 'c27dc63daf572208df4dcc8cee007f0d76209351'
route: 'dispatch'
review_loop_iteration: 0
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

## Outstanding Acceptance Gap

Candybar owner agreement on the proposed handoff remains unverified and is required for scheduled-context acceptance and completion. The parent owns coordination; isolated implementation may proceed without it. Record the exact agreement or counterproposal before completion; do not infer agreement.

## Code Map

- `bin/bb-emit:237-263,419-420`: `--ack` uses IPv4 default `127.0.0.1:4222`, CONNECT with `verbose:false`, `pedantic:false`, `headers:true`, `name:bb-emit`, `lang:py-stdlib`; then SUB/PING. Reuse only endpoint and CONNECT identity/options, never call publisher or send SUB.
- `bin/bb:24-26`, `cli/bb.py:313-340,818-820`: launcher imports `bb.main`; `emit` executes in-repo emitter using `sys.executable`. A resolved launcher alone does not prove emitter revision or child context.
- `cli/bb.py:92-129`: doctor checks files, not connections. `NATS_URL` and gateway resolution are not native endpoint policy.
- Prior intake: `agents/hermes/pm/runtime/checkpoints/value-evidence-native-route-20261221/{handback.md,bmad-slice.md}` in primary, read-only historical evidence; do not treat configured PATH as effective PATH.

## Tasks & Acceptance

**Execution:**
- [x] `ops/diagnostics/native_connection.py` — standalone, non-publishing protocol check and stable allowlisted JSON output.
- [x] `ops/diagnostics/test_native_connection.py` — stdlib disposable-fixture protocol/privacy tests and source-policy drift guard.
- [x] `docs/native-connection-diagnostic.md` — command, limits, interpretation, and proposed Candybar handoff.
- [ ] `_bmad-output/implementation-artifacts/spec-bb-99-native-connection-diagnostic.md` — exact-candidate independent review evidence is pending parent-supplied SPEC then QUALITY reviews.

**Acceptance Criteria:**
- Given any controlled fixture, when the diagnostic runs, then captured outbound bytes are exclusively the exact CONNECT, one PING, and at most one PONG per received PING, with no SUB, PUB, HPUB, management request or message body.
- Given a connection result, when output is inspected, then only the defined fields and fixed enums appear; raw peer data, environment, exception text, argv and credential material never appear.
- Given no owner agreement or no effective context projection, when scheduled-route readiness is assessed, then context is unknown and no scheduled-context claim is made.
- Given exact candidate revision and diff, when independently reviewed, then SPEC precedes QUALITY; record findings, remediation and both review identities against that same final candidate, repeating reviews if candidate changes.

## Design Notes

**Interface:** `python3 ops/diagnostics/native_connection.py [--port PORT]`; fixed IPv4 `127.0.0.1`, default port 4222, integer range 1–65535. No hostname, URL, TLS, auth, environment, input-file, stdin or timeout options. Port override exists for isolated fixtures, not an authorization to probe. JSON stdout only: `{"schema":"bloodbank.native_connection.v1","endpoint":{"host":"127.0.0.1","port":4222,"source":"native_default"},"result":"connected_pong"}`; use source `port_override` on override. Other result enums: `tcp_refused`, `server_error`, `eof`, `timeout`, `protocol_error`, `unsupported_tls`, `connection_error`, `invalid_arguments`. Invalid arguments emit endpoint null and fixed result; suppress argparse echoes and tracebacks. Do not print arbitrary socket errors.

**Wire and bounds:** One TCP connection, no retries or DNS; monotonic 3-second total deadline covers connect, every receive and send including partial writes. If the first frame is a valid `-ERR` (space and nonempty text), return `server_error`; otherwise require a complete first `INFO <JSON object>\r\n`, reject `tls_required:true` and any non-boolean `tls_required`; never output INFO or server errors. Send exactly `CONNECT {"verbose":false,"pedantic":false,"headers":true,"name":"bb-emit","lang":"py-stdlib"}\r\nPING\r\n`. Until exact `PONG\r\n`, accept only exact `PING\r\n` (reply exact `PONG\r\n`), `+OK\r\n`, bounded valid `INFO <JSON object>\r\n` updates (reject `tls_required:true`), and `-ERR` followed by space and nonempty text. Anything else is protocol error. EOF at any stage is EOF; timeout is timeout; connection refused maps only actual ECONNREFUSED. Bound each CRLF-delimited frame to 8192 bytes including CRLF, total received to 65536 bytes, and total frames to 64; exceeding any limit fails closed. No partial or suffix matching; strict UTF-8 JSON object, no nonfinite constants. Cap outbound PONGs through frame limit. Always close socket.

**Handoff proposal, not agreement:** Candybar provides an explicit allowlisted projection for the actual scheduled child context: observation timestamp and provenance, effective PATH as ordered entries, bare `bb` resolved executable and realpath, runner cwd, UID/GID and process identity, network namespace identifier, and executable/emitter revision or unknown. Each value has `known` or `unknown` state and source; absent/inaccessible means unknown, never inferred from unit text. The owner defines safe collection, confidentiality and freshness; no `/proc/*/environ` or broad env dump/redact. Bloodbank reports only its own diagnostic endpoint/result, does not collect or echo the projection, and requires independent comparison of child identity/cwd/netns and executable resolution before calling a result representative. Diagnostic process context is not automatically the scheduled child context.

## Implementation Notes

Parent approved isolated implementation and corrected the handoff gate: agreement remains required for completion and scheduled-context acceptance, not local coding. Implementation uses the exact CONNECT literal; duplicate INFO keys fail closed. No owner agreement is asserted. Independent reviews remain pending.

## Spec Change Log

- Independent QUALITY review of `1dc03250bda513bbf4b8c45739bca079bc4881bf` found a late PONG could pass after the absolute deadline when the process was stopped during `recv`. Recheck after socket operations, before consuming buffered frames, and before success; preserve connection-only bytes and privacy. Deterministic-clock and owned subprocess pause regressions cover the boundary. A suspended process cannot terminate until scheduled again. The preceding SPEC pass and QUALITY changes-requested apply only to that prior candidate; both reviews must be repeated on the repaired candidate.

- Independent SPEC re-review of `fdbaaa737899878eec5b183d4136c1045560e7f0` demonstrated a peer reset after the deadline escaped the successful-return checks and was classified `connection_error`. Before mapping `OSError`, give an expired absolute deadline precedence; preserve earlier refusal/error classifications. Deterministic connect/send/recv exception regressions cover early and deadline-crossing cases. Fresh independent SPEC then QUALITY review is required for the revised candidate.

## Review Triage Log

## Verification

- `python3 -m unittest discover -s ops/diagnostics -p 'test_native_connection.py' -v` — isolated fixtures only; assert exact outbound bytes, fragmentation at every boundary, refusals, EOF mid-frame, timeouts despite drip feed, frame/count/byte limits, malformed UTF-8/JSON, TLS and server errors, unknown frames, bounded PING responses and cleanup.
- Fixtures bind `127.0.0.1` ephemeral ports; refusal reserves then closes an ephemeral socket, never port 4222. Include exact output/exit schemas and sentinel secrets in fake INFO, ERR, invalid argv, environment and exceptions: none may appear. Mock timeout/refusal races where needed.
- Read native parser defaults and acknowledged CONNECT literal via AST/static source inspection without importing or executing emitter; fail drift guard if they change. Confirm explicit non-default port provenance and no environment-based endpoint selection.
- Run no other diagnostic or smoke command. Record actual controlled-test output and full candidate identity; no live success or owner agreement may be inferred.
