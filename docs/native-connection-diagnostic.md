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

Output is one JSON object with fixed fields `schema`, `endpoint` and `result`. The endpoint is null for invalid arguments, otherwise has fixed `host`, numeric `port`, and `source` (`native_default` or `port_override`). Exit 0 means `connected_pong`: a PONG was observed after CONNECT/PING. Exit 1 gives one of `tcp_refused`, `server_error`, `eof`, `timeout`, `protocol_error`, `unsupported_tls` or `connection_error`. Exit 2 gives `invalid_arguments`. Server text and socket errors are not printed. A server error is not evidence of the specific reason or publish permission; a PONG is not evidence of publish permission, JetStream PubAck, gateway execution, or a scheduled first fire.

## Proposed Candybar handoff — not agreed

The Candybar owner is responsible for a supported, nonsecret effective-context projection for the actual scheduled child. Proposed fields, each with known/unknown state and provenance, are observation timestamp, effective ordered PATH, bare `bb` resolution and realpath, runner cwd, UID/GID and process identity, network namespace identifier, and executable/emitter revision. Owner agreement, supported collection mechanism, confidentiality, and freshness remain unresolved. Unknown or unavailable facts stay unknown; configured unit text is not proof of effective values. Do not scrape `/proc/*/environ`, dump a full environment, or collect credentials.

The diagnostic does not collect or print this context. Even with a PONG, independent comparison with an agreed, current child context is necessary before describing a separately authorized observation as representative of the scheduled route. A diagnostic process's own context does not prove a later child context. At present, scheduled route readiness remains unproven, not established broken.

## Local verification

```sh
python3 -m unittest discover -s ops/diagnostics -p 'test_native_connection.py' -v
```

Tests use disposable loopback fixtures and mocked sockets, not the default broker endpoint. Policy drift checks read native source statically and never run the emitter.
