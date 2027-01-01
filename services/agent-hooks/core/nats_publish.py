"""Stdlib-only NATS text-protocol transports for one-shot agent hooks.

Lifecycle publication subscribes a unique inbox and validates a JetStream
PubAck under one DNS-through-ack deadline. Deckard attention remains a separate,
bounded core-NATS PUB/PING/PONG best-effort path; PONG is not storage proof.

`publish` passes a Bloodbank message through `complete_envelope` first: agents
hand-write envelopes and call it themselves, and Candystore throws away one that
misses a header (BB-46). `publish_stored` only ever gets envelopes our own builder made.
"""
from __future__ import annotations

import json
import math
import os
import uuid
import queue
import socket
import threading
import time
from datetime import datetime, timezone

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4222
MAX_CONTROL_LINE = 16 * 1024

_KINDS = {"evt": "event", "cmd": "command", "rpy": "reply"}
# Candystore stores nothing without these (candystore.db.REQUIRED_ENVELOPE_FIELDS), and the base schema adds the rest.
_REQUIRED = ("specversion", "id", "source", "type", "subject", "time", "correlationid",
             "producer", "service", "domain", "kind", "data")
_HERMES_SOURCE = "hermes://agent/"


def _present(env: dict, field: str) -> bool:
    return env.get(field) not in (None, "")


def complete_envelope(subject: str, body: bytes) -> bytes:
    """Fill the headers a hand-written Bloodbank envelope left out; refuse one that is still incomplete.

    Only what the subject or another header already says is filled in. A complete envelope comes back byte for byte,
    and a message outside `bloodbank.<evt|cmd|rpy>.>` is not an envelope and is not looked at."""
    parts = subject.split(".")
    if parts[0] != "bloodbank" or len(parts) != 5 or parts[1] not in _KINDS:
        return body
    try:
        env = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"{subject}: the message is not a JSON envelope") from exc
    if not isinstance(env, dict):
        raise ValueError(f"{subject}: the message is not a JSON envelope")
    before = dict(env)

    def fill(field: str, value: object) -> None:
        if not _present(env, field) and value:
            env[field] = value

    fill("type", ".".join(["bloodbank", *parts[2:]]))
    if env["type"] != ".".join(["bloodbank", *parts[2:]]):
        raise ValueError(f"{subject}: the envelope's type is {env['type']!r}")
    source, producer = str(env.get("source") or ""), str(env.get("producer") or "")
    actor = env.get("actor") if isinstance(env.get("actor"), dict) else {}
    desk = source.removeprefix(_HERMES_SOURCE) if source.startswith(_HERMES_SOURCE) else ""
    if desk and producer in ("", desk):                   # a desk that left the prefix out resolves to nobody
        env["producer"] = f"hermes-agent:{desk}"
    fill("producer", actor.get("agent_id"))
    producer = str(env.get("producer") or "")
    if producer.startswith("hermes-agent:"):
        fill("source", _HERMES_SOURCE + producer.partition(":")[2])
    fill("specversion", "1.0")
    fill("id", str(uuid.uuid4()))
    fill("subject", subject)
    fill("time", datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
    fill("datacontenttype", "application/json")
    fill("correlationid", env["id"])
    fill("service", producer.partition(":")[0])
    fill("domain", parts[2])
    fill("kind", _KINDS[parts[1]])
    if env["kind"] == "event":
        repo = env["data"].get("repo") if isinstance(env.get("data"), dict) else None
        fill("ordering_key", f"repo:{repo}" if repo else env["id"])
    missing = [f for f in _REQUIRED if not _present(env, f)]
    if missing:
        raise ValueError(f"{subject}: the envelope has no {', '.join(missing)}; nothing was published")
    return body if env == before else json.dumps(env, sort_keys=True).encode("utf-8")


def _parse_endpoint(value: str) -> tuple[str, int]:
    endpoint = value.strip()
    if endpoint.startswith("nats://"):
        endpoint = endpoint[7:]
    if not endpoint:
        return DEFAULT_HOST, DEFAULT_PORT
    if endpoint.startswith("["):
        close = endpoint.find("]")
        if close < 0:
            raise ValueError(f"invalid bracketed NATS endpoint: {value!r}")
        host = endpoint[1:close]
        rest = endpoint[close + 1 :]
        port = DEFAULT_PORT if not rest else int(rest.removeprefix(":"))
    elif endpoint.count(":") == 1:
        host, port_text = endpoint.rsplit(":", 1)
        port = int(port_text) if port_text else DEFAULT_PORT
    else:
        host, port = endpoint, DEFAULT_PORT
    if not host or not 1 <= port <= 65535:
        raise ValueError(f"invalid NATS endpoint: {value!r}")
    return host, port


def _config() -> tuple[str, int, float]:
    explicit_host = os.environ.get("BLOODBANK_NATS_HOST")
    explicit_port = os.environ.get("BLOODBANK_NATS_PORT")
    if explicit_host and explicit_port:
        compat_host, compat_port = DEFAULT_HOST, DEFAULT_PORT
    else:
        compat_host, compat_port = _parse_endpoint(
            os.environ.get("DECKARD_NATS", f"{DEFAULT_HOST}:{DEFAULT_PORT}")
        )
    host = explicit_host or compat_host
    port = int(explicit_port or compat_port)
    if not 1 <= port <= 65535:
        raise ValueError(f"invalid BLOODBANK_NATS_PORT: {port}")
    timeout = float(os.environ.get("BLOODBANK_NATS_TIMEOUT", "3.0"))
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("BLOODBANK_NATS_TIMEOUT must be finite and positive")
    return host, port, timeout


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("NATS publish deadline expired before PONG")
    return remaining


def _resolve(host: str, port: int, deadline: float) -> list[tuple]:
    result: queue.Queue[tuple[bool, object]] = queue.Queue(maxsize=1)

    def resolve() -> None:
        try:
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            result.put((True, addresses))
        except BaseException as exc:  # propagate resolver failures in caller thread
            result.put((False, exc))

    threading.Thread(target=resolve, name="bloodbank-nats-dns", daemon=True).start()
    try:
        ok, value = result.get(timeout=_remaining(deadline))
    except queue.Empty as exc:
        raise TimeoutError("NATS publish deadline expired during DNS") from exc
    if not ok:
        raise value  # type: ignore[misc]
    return value  # type: ignore[return-value]


def _connect(host: str, port: int, deadline: float) -> socket.socket:
    last_error: OSError | None = None
    for family, socktype, proto, _, sockaddr in _resolve(host, port, deadline):
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(_remaining(deadline))
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    if last_error is not None:
        raise last_error
    raise OSError(f"no addresses resolved for NATS host {host!r}")


def _send(sock: socket.socket, data: bytes, deadline: float) -> None:
    sock.settimeout(_remaining(deadline))
    sock.sendall(data)


def _read_line(
    sock: socket.socket, buffered: bytearray, deadline: float
) -> tuple[bytes, bytearray]:
    while True:
        boundary = buffered.find(b"\r\n")
        if boundary >= 0:
            if boundary > MAX_CONTROL_LINE:
                raise RuntimeError("NATS control line exceeds bounded input")
            line = bytes(buffered[:boundary])
            return line, bytearray(buffered[boundary + 2 :])
        if len(buffered) > MAX_CONTROL_LINE:
            raise RuntimeError("NATS control line exceeds bounded input")
        sock.settimeout(_remaining(deadline))
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("NATS connection reached EOF before PONG")
        buffered.extend(chunk)


def publish(
    subject: str,
    body: bytes,
    *,
    client_name: str = "bloodbank-agent-hook",
    timeout: float | None = None,
    msg_id: str | None = None,
) -> None:
    """Publish with one DNS-through-PONG deadline; raise unless PONG arrives.

    `msg_id` (the event id) rides as the `Nats-Msg-Id` header when the server advertises headers, so JetStream
    drops a second publication of the same event (a hook-hub replay). A server without headers gets a plain PUB."""
    body = complete_envelope(subject, body)
    host, port, configured_timeout = _config()
    timeout = configured_timeout if timeout is None else timeout
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("publish timeout must be finite and positive")
    deadline = time.monotonic() + timeout
    with _connect(host, port, deadline) as sock:
        line, buffered = _read_line(sock, bytearray(), deadline)
        if not line.startswith(b"INFO"):
            raise RuntimeError(f"NATS greeting was not INFO: {line!r}")
        try:
            headers_ok = bool(json.loads(line[4:].decode("utf-8", "replace") or "{}").get("headers"))
        except (ValueError, AttributeError):
            headers_ok = False
        use_headers = bool(msg_id) and headers_ok and all(c.isascii() and (c.isalnum() or c in "-_.") for c in str(msg_id))
        connect_opts = {
            "verbose": False,
            "pedantic": False,
            "tls_required": False,
            "name": client_name,
            "lang": "python-stdlib",
            "version": "1.0",
            "protocol": 1,
        }
        if use_headers:
            connect_opts["headers"] = True
        _send(
            sock,
            b"CONNECT " + json.dumps(connect_opts).encode("utf-8") + b"\r\n",
            deadline,
        )
        if use_headers:
            header = b"NATS/1.0\r\nNats-Msg-Id: " + str(msg_id).encode("ascii") + b"\r\n\r\n"
            frame = (b"HPUB " + subject.encode("ascii") + b" " + str(len(header)).encode("ascii") + b" "
                     + str(len(header) + len(body)).encode("ascii") + b"\r\n" + header + body + b"\r\n")
        else:
            frame = (b"PUB " + subject.encode("ascii") + b" "
                     + str(len(body)).encode("ascii") + b"\r\n" + body + b"\r\n")
        _send(sock, frame + b"PING\r\n", deadline)
        while True:
            line, buffered = _read_line(sock, buffered, deadline)
            if line.startswith(b"PONG"):
                return
            if line.startswith(b"PING"):
                _send(sock, b"PONG\r\n", deadline)
            if line.startswith(b"-ERR"):
                raise RuntimeError(f"NATS rejected publish: {line!r}")


class SentUnacked(TimeoutError):
    """The frame was sent but the deadline expired without a storage acknowledgement."""


def publish_stored(subject: str, body: bytes, *, client_name: str = "bloodbank-agent-hook",
                   timeout: float | None = None, msg_id: str | None = None) -> dict:
    """Publish one lifecycle event and accept only its inbox's JetStream PubAck."""
    host, port, configured = _config()
    timeout = configured if timeout is None else timeout
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("publish timeout must be finite and positive")
    deadline = time.monotonic() + timeout
    inbox = f"_INBOX.{uuid.uuid4().hex}"
    with _connect(host, port, deadline) as sock:
        line, buf = _read_line(sock, bytearray(), deadline)
        if not line.startswith(b"INFO "):
            raise RuntimeError("invalid NATS greeting")
        try:
            info = json.loads(line[5:])
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError("invalid NATS INFO") from exc
        headers = isinstance(info, dict) and info.get("headers") is True
        opts = {"verbose": False, "pedantic": False, "tls_required": False,
                "name": client_name, "lang": "python-stdlib", "version": "1.0",
                "protocol": 1, "headers": headers, "no_responders": headers}
        _send(sock, b"CONNECT " + json.dumps(opts).encode() + b"\r\nSUB " + inbox.encode() + b" 1\r\n", deadline)
        if msg_id and headers and all(c.isascii() and (c.isalnum() or c in "-_.") for c in str(msg_id)):
            header = b"NATS/1.0\r\nNats-Msg-Id: " + str(msg_id).encode("ascii") + b"\r\n\r\n"
            frame = (b"HPUB " + subject.encode("ascii") + b" " + inbox.encode() + b" " +
                     str(len(header)).encode() + b" " + str(len(header) + len(body)).encode() +
                     b"\r\n" + header + body + b"\r\n")
        else:
            frame = (b"PUB " + subject.encode("ascii") + b" " + inbox.encode() + b" " +
                     str(len(body)).encode() + b"\r\n" + body + b"\r\n")
        _send(sock, frame + b"PING\r\n", deadline)
        try:
            while True:
                line, buf = _read_line(sock, buf, deadline)
                if line == b"PING":
                    _send(sock, b"PONG\r\n", deadline)
                elif line.startswith(b"-ERR"):
                    raise RuntimeError("NATS rejected publish")
                elif line.startswith((b"MSG ", b"HMSG ")):
                    parts = line.split()
                    is_header = parts[0] == b"HMSG"
                    if len(parts) not in ((5, 6) if is_header else (4, 5)):
                        raise RuntimeError("malformed NATS message control line")
                    try:
                        total = int(parts[-1])
                        header_len = int(parts[-2]) if is_header else 0
                        if total < 0 or total > 65536 or header_len < 0 or header_len > total:
                            raise ValueError()
                    except (ValueError, IndexError):
                        raise RuntimeError("malformed NATS message") from None
                    while len(buf) < total + 2:
                        sock.settimeout(_remaining(deadline))
                        chunk = sock.recv(min(4096, total + 2 - len(buf)))
                        if not chunk:
                            raise RuntimeError("NATS connection reached EOF in message")
                        buf.extend(chunk)
                    payload, trailer = bytes(buf[:total]), bytes(buf[total:total + 2])
                    buf = bytearray(buf[total + 2:])
                    if trailer != b"\r\n":
                        raise RuntimeError("malformed NATS message trailer")
                    if len(parts) < 4 or parts[1] != inbox.encode() or parts[2] != b"1":
                        continue
                    if is_header:
                        header = payload[:header_len]
                        if not header.endswith(b"\r\n\r\n"):
                            raise RuntimeError("malformed NATS header")
                        first = header.split(b"\r\n", 1)[0]
                        if first != b"NATS/1.0":
                            raise RuntimeError("NATS status response or malformed header")
                    try:
                        ack = json.loads(payload[header_len:])
                    except (ValueError, UnicodeDecodeError):
                        raise RuntimeError("malformed PubAck") from None
                    if not isinstance(ack, dict) or "error" in ack:
                        raise RuntimeError("JetStream rejected publish")
                    seq = ack.get("seq")
                    if ack.get("stream") != "BLOODBANK_EVENTS" or type(seq) is not int or seq <= 0:
                        raise RuntimeError("invalid PubAck stream or sequence")
                    return {"stream": ack["stream"], "seq": seq}
        except TimeoutError as exc:
            raise SentUnacked("publish sent but PubAck deadline expired") from exc
