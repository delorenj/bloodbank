# Native connection-only diagnostic

The local candidate is invoked from the repository root as:

```sh
python3 ops/diagnostics/native_connection.py
python3 ops/diagnostics/native_connection.py --port 12345
python3 ops/diagnostics/native_connection.py --help
```

Do not execute against a real endpoint without separate explicit authorization. `--port` is provided for disposable fixtures; it is not authorization. `--help` does not open a socket. The fixed IPv4 address is `127.0.0.1`, with port 4222 unless `--port` is specified. This mirrors the default `--host`/`--port` of the native `bin/bb-emit` source, not `NATS_URL`, a gateway resolver, or proof of the executable selected by a scheduled job. There is no DNS, auth, TLS, environment, or configuration-file input.

On a valid server INFO, this standalone stdlib tool sends only the native acknowledged-publisher's credential-free CONNECT and a PING:

```text
CONNECT {"verbose":false,"pedantic":false,"headers":true,"name":"bb-emit","lang":"py-stdlib"}\r\n
PING\r\n
```

It may send `PONG\r\n` in response to server PING. It does not send SUB, PUB, HPUB, management requests, or application messages. It never retrieves messages or creates consumers. If initial INFO requires TLS, it does not send plaintext CONNECT. A single connection has an absolute 3-second deadline, at most 64 received frames and 65,536 received bytes; each CRLF frame is at most 8,192 bytes including CRLF. Late results are rejected after the process resumes; a suspended process cannot terminate until scheduled again. Invalid, unexpected, or oversized protocol is rejected. No retry is performed.

Output is one JSON object with fixed fields `schema`, `endpoint` and `result`. The endpoint is null for invalid arguments, otherwise has fixed `host`, numeric `port`, and `source` (`native_default` or `port_override`). Exit 0 means `connected_pong`: a PONG was observed after CONNECT/PING was sent. Bytes already buffered with initial INFO are rejected; bytes already queued in the kernel cannot be distinguished, so this is not proof that the PONG was caused by the PING. Exit 1 gives one of `tcp_refused`, `server_error`, `eof`, `timeout`, `protocol_error`, `unsupported_tls` or `connection_error`. Exit 2 gives `invalid_arguments`. Server text and socket errors are not printed. A server error is not evidence of the specific reason or publish permission; a PONG is not evidence of publish permission, JetStream PubAck, gateway execution, or a scheduled first fire.

## Accepted Candybar handoff

The [Candybar owner disposition](https://s3.delo.sh/projects/candybar/2026-12-20/bb99-candybar-owner-response/disposition.md) accepts the narrow nonsecret handoff proposed for candidate `dd2e008e9cb4e2a437c81534a7d65cbcfbdb3432`. This is agreement on evidence boundaries, not a production probe, whole-ticket acceptance, or permission to run this diagnostic. Use existing supported surfaces and observations; no new collector or environment scrape is authorized.

- The supported `GET /candybars/{id}/runner` readback establishes registered workdir and explicit runner environment overrides only. Retain only allowlisted nonsecret fields, not the whole environment. Configuration does not establish effective child cwd or inherited environment.
- Previously established executor account `delorenj`, ordered PATH/native `bb` resolution, and executor/compared-process same-network-namespace observations are scoped to those observed contexts, not a future scheduled child. A realpath is known only if observed. Numeric UID/GID, PID and start identity, namespace identifier, child PATH/cwd and executable/emitter revision remain UNKNOWN unless supported by already recorded timestamped evidence. Repository HEAD does not prove the installed executable revision.
- For each fact retain the original observation UTC time, source and object or process instance. Missing original time or instance binding means freshness UNKNOWN; the disposition timestamp cannot refresh earlier observations. Restart, runner edit, PATH change or resolved-file/revision change invalidates affected comparisons. Revalidate affected observations only in the separate already-authorized bounded broker-check pass if necessary; this ticket authorizes no production run or new collector.

The diagnostic neither collects nor prints this context. Missing child identity does not block the basic separately authorized connection check in its honestly named observed context. A PONG does not prove that result represents a scheduled child: a specific comparison requires actual supporting evidence. Scheduled-route readiness remains UNPROVEN, not established broken. Grolf / 33god-pm owns the parent broker check and root rollout; no duplicate dispatch or callback is needed. Do not scrape `/proc/*/environ`, dump a full environment, or collect credentials.

## Local verification

```sh
python3 -m unittest discover -s ops/diagnostics -p 'test_native_connection.py' -v
```

Tests use disposable loopback fixtures and mocked sockets, not the default broker endpoint. Policy drift checks read native source statically and never run the emitter.
