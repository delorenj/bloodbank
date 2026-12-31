"""The producer side of bb-ephemeral-1: take a secret, submit it, send the command.

``bb-emit --secret-stdin`` and ``--secret-tty`` are the callers. Order matters:

1. ``prepare`` builds and validates the whole command with a placeholder handle,
   so a command that could never be sent never asks for a secret.
2. The secret is read into a mutable buffer from stdin or an unechoed terminal.
3. It goes to the live consumer over TLS. Only a well-formed acceptance for this
   command yields a handle; anything else ends here with nothing published.
4. The command, carrying only the handle, is signed and published once.

Nothing is retried. No exception text, broker text or input reaches an error:
``SecretCommandError`` only ever carries the fixed strings in this file.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import datetime as dt
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import ssl
import termios
import time

import wire
from store import wipe

MAX_SECRET = 1024
TIMEOUT = 10.0
KEY_VARIABLE = "BB_EPHEMERAL_SIGNING_KEY"
PASSWORD_VARIABLE = "BB_EPHEMERAL_NATS_PASSWORD"
_ROUTE_FIELDS = {"consumer", "instance", "host", "caller", "key_id", "inbox", "user", "ca_file"}
_LITERAL_SUBJECT = re.compile(r"[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*\Z", re.ASCII)
_UNKNOWN = ("submission_unknown", "the consumer may or may not hold the secret; no command was published. "
            "Do not resend it: get a fresh secret and start a new command")


class SecretCommandError(Exception):
    """A fixed code and message, with the exit status that goes with them.

    1: no command was published. 3: a command may have been.
    """

    def __init__(self, code: str, message: str, exit_code: int = 1) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.exit_code = code, exit_code


class Interrupted(BaseException):
    def __init__(self, number: int) -> None:
        super().__init__()
        self.number = number


class NotDelivered(Exception):
    """The broker did not pass the message on to anyone."""


class Unanswered(Exception):
    """The message may have been delivered; no usable answer came back."""


# -- where the command goes --------------------------------------------------

@dataclass(frozen=True)
class Route:
    """One provisioned caller-to-consumer route. The two credentials never print."""
    consumer: str
    instance: str
    host: str
    caller: str
    key_id: str
    inbox: str
    user: str
    ca_file: str | None
    signing_key: bytes = field(repr=False)
    password: str = field(repr=False)

    @property
    def submit_subject(self) -> str:
        return f"bloodbank.ephemeral.{self.consumer}.{self.instance}.{self.caller}.submit"

    @classmethod
    def load(cls, path: str, environ=os.environ) -> "Route":
        try:
            with open(path, "rb") as source:
                values = wire.parse_wire(source.read(wire.MAX_WIRE_BYTES + 1))
        except (OSError, wire.WireError):
            raise SecretCommandError("invalid_route", "the route file is missing or is not one strict JSON object") from None
        ca_file, user, inbox = values.get("ca_file"), values.get("user"), values.get("inbox")
        if (set(values) != _ROUTE_FIELDS
                or not all(wire.token(values[name]) for name in ("consumer", "instance", "host", "caller", "key_id"))
                or type(inbox) is not str or len(inbox) > 128 or not _LITERAL_SUBJECT.match(inbox)
                or type(user) is not str or not user or not user.isprintable()
                or not (ca_file is None or type(ca_file) is str and os.path.isabs(ca_file))):
            raise SecretCommandError("invalid_route", "the route file needs exactly these fields, all valid: " + ", ".join(sorted(_ROUTE_FIELDS)))
        try:
            key = wire.b64decode(environ.get(KEY_VARIABLE), length=32)
        except wire.WireError:
            raise SecretCommandError("invalid_route", f"{KEY_VARIABLE} must hold the caller's 32-byte key as unpadded base64url") from None
        password = environ.get(PASSWORD_VARIABLE)
        if not password:
            raise SecretCommandError("invalid_route", f"{PASSWORD_VARIABLE} is not set")
        return cls(**values, signing_key=key, password=password)


def require_registered(schema_id: str, operation, schemas: Path, streams: Path, inbox: str):
    """The consumer's own check of this command, and an inbox no stream stores."""
    import contract

    def never(*_args):
        raise AssertionError("a producer performs nothing")
    try:
        registered = contract.Contract([contract.Operation(operation, schema_id, never, never)], schemas=schemas)
    except contract.ContractError:
        raise SecretCommandError("invalid_command", "the command's type is not registered for ephemeral secrets with this operation") from None
    try:
        contract.guard.topology(json.loads(streams.read_text()), [inbox])
    except (contract.guard.GuardError, OSError, ValueError):
        raise SecretCommandError("invalid_route", "a stream would store the private inbox or the submit subject") from None
    return registered.valid_command


# -- taking the secret -------------------------------------------------------

class Signals:
    """Turn a signal into one ``Interrupted``, with the terminal put back first.

    Suspending also interrupts at a terminal: the shell may turn echo back on
    before the read resumes.
    """

    def __init__(self, terminal: bool) -> None:
        self.numbers = [signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT]
        if terminal:
            self.numbers += [signal.SIGTSTP, signal.SIGCONT]
        self.restore, self.fired, self.previous = None, False, {}

    def __enter__(self) -> "Signals":
        for number in self.numbers:
            if signal.getsignal(number) != signal.SIG_IGN:
                self.previous[number] = signal.signal(number, self._handle)
        return self

    def __exit__(self, *_exc) -> None:
        for number, handler in self.previous.items():
            signal.signal(number, handler)

    def _handle(self, number, _frame) -> None:
        if self.fired:
            return
        self.fired = True
        if self.restore is not None:
            self.restore()
        raise Interrupted(number)


def _read(descriptor: int, *, line: bool) -> bytearray:
    buffer, used = bytearray(MAX_SECRET + 3), 0
    view = memoryview(buffer)
    try:
        while used < len(buffer):
            count = os.readv(descriptor, [view[used:]])
            used += count
            if not count or line and buffer[used - 1] == 10:
                break
        # One line ending belongs to the tool or the Enter key, not the secret.
        if used and buffer[used - 1] == 10:
            used -= 2 if used > 1 and buffer[used - 2] == 13 else 1
        if not used:
            raise SecretCommandError("invalid_secret", "no secret was given; nothing was sent")
        if used > MAX_SECRET:
            raise SecretCommandError("invalid_secret", f"the secret is longer than {MAX_SECRET} bytes; nothing was sent")
        return bytearray(view[:used])
    except OSError:
        raise SecretCommandError("invalid_secret", "the secret could not be read; nothing was sent") from None
    finally:
        view.release()
        wipe(buffer)


def read_stdin(_signals: Signals) -> bytearray:
    if os.isatty(0):
        raise SecretCommandError("invalid_secret", "stdin is a terminal and would echo the secret; use --secret-tty")
    return _read(0, line=False)


def read_terminal(signals: Signals, path: str = "/dev/tty") -> bytearray:
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
    except OSError:
        raise SecretCommandError("invalid_secret", "there is no terminal to ask on; use --secret-stdin") from None
    try:
        saved = termios.tcgetattr(descriptor)

        def restore() -> None:
            try:
                # FLUSH also drops unread input, so the tail of an over-long or
                # interrupted paste cannot reach the shell.
                termios.tcsetattr(descriptor, termios.TCSAFLUSH, saved)
            except (OSError, termios.error):
                pass  # the terminal is gone
        silent = list(saved)
        silent[0] |= termios.ICRNL
        silent[3] = silent[3] & ~(termios.ECHO | termios.ECHONL) | termios.ICANON | termios.ISIG
        signals.restore = restore
        try:
            termios.tcsetattr(descriptor, termios.TCSAFLUSH, silent)
            if termios.tcgetattr(descriptor)[3] & (termios.ECHO | termios.ECHONL):
                raise SecretCommandError("invalid_secret", "the terminal would echo the secret; nothing was sent")
            os.write(descriptor, b"Secret (not shown): ")
            return _read(descriptor, line=True)
        finally:
            restore()
            signals.restore = None
            os.write(descriptor, b"\n")
    except (OSError, termios.error):
        raise SecretCommandError("invalid_secret", "the terminal could not be used; nothing was sent") from None
    finally:
        os.close(descriptor)


# -- the broker --------------------------------------------------------------

class Connection:
    """One authenticated TLS connection with a private, unguessable inbox."""

    def __init__(self, route: Route, address: str, port: int, timeout: float = TIMEOUT) -> None:
        self.timeout, self.buffer, self.requests = timeout, bytearray(), 0
        self.inbox = f"{route.inbox}.{secrets.token_hex(16)}"
        self.socket = None
        deadline = time.monotonic() + timeout
        try:
            self.socket = socket.create_connection((address, port), timeout=timeout)
            context = ssl.create_default_context(cafile=route.ca_file)
            info = json.loads(self._line(deadline).removeprefix(b"INFO "))
            # Bytes sent ahead of the handshake would be unauthenticated.
            if self.buffer or info.get("headers") is not True:
                raise ValueError
            self.socket = context.wrap_socket(self.socket, server_hostname=address)
            hello = {"verbose": False, "pedantic": False, "tls_required": True, "headers": True, "no_responders": True,
                     "protocol": 1, "lang": "py-stdlib", "name": "bb-emit", "user": route.user, "pass": route.password}
            self.socket.sendall(b"CONNECT " + json.dumps(hello).encode() + b"\r\nSUB " + self.inbox.encode() + b".* 1\r\nPING\r\n")
            while self._frame(deadline) is not None:
                pass
        except (OSError, ValueError, AttributeError, NotDelivered):
            self.close()
            raise NotDelivered from None
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self.socket is not None:
            self.socket.close()

    def _receive(self, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.socket.settimeout(remaining)
        data = self.socket.recv(65536)
        if not data:
            raise ConnectionError
        self.buffer += data

    def _take(self, size: int, deadline: float) -> bytes:
        while len(self.buffer) < size:
            self._receive(deadline)
        taken = bytes(self.buffer[:size])
        del self.buffer[:size]
        return taken

    def _line(self, deadline: float) -> bytes:
        while (end := self.buffer.find(b"\r\n")) < 0:
            if len(self.buffer) > 65536:
                raise ValueError
            self._receive(deadline)
        return self._take(end + 2, deadline)[:-2]

    def _frame(self, deadline: float) -> tuple[bytes, bytes, bytes] | None:
        """The next message as (subject, headers, payload), or None for a PONG."""
        while True:
            line = self._line(deadline)
            verb, *words = line.split()
            if verb == b"PING":
                self.socket.sendall(b"PONG\r\n")
            elif verb == b"PONG":
                return None
            elif verb == b"-ERR":
                if b"permissions violation for publish" in line.lower():
                    raise NotDelivered
                raise ConnectionError
            elif verb in (b"MSG", b"HMSG"):
                total = int(words[-1])
                split = int(words[-2]) if verb == b"HMSG" else 0
                if not 0 <= split <= total <= wire.MAX_WIRE_BYTES:
                    raise ValueError
                body = self._take(total + 2, deadline)
                return words[0], body[:split], body[split:total]
            elif verb not in (b"INFO", b"+OK"):
                raise ValueError

    def request(self, subject: str, payload, message_id: str | None = None) -> bytes:
        """Send once and return the one answer to it."""
        self.requests += 1
        reply = f"{self.inbox}.{self.requests}"
        headers = f"NATS/1.0\r\nNats-Msg-Id: {message_id}\r\n\r\n".encode() if message_id else b""
        verb, sizes = ("HPUB", f"{len(headers)} {len(headers) + len(payload)}") if headers else ("PUB", str(len(payload)))
        deadline = time.monotonic() + self.timeout
        try:
            self.socket.settimeout(self.timeout)
            self.socket.sendall(f"{verb} {subject} {reply} {sizes}\r\n".encode() + headers)
            self.socket.sendall(payload)
            self.socket.sendall(b"\r\n")
            while True:
                frame = self._frame(deadline)
                if frame is not None and frame[0] == reply.encode():
                    break
        except (OSError, ValueError, IndexError):
            raise Unanswered from None
        if frame[1].split(b"\r\n")[0].split()[1:2] == [b"503"]:
            raise NotDelivered  # nobody is listening
        return frame[2]


# -- the two messages --------------------------------------------------------

def assemble(envelope: dict, route: Route, handle: str) -> dict:
    """The signed command. Everything but the handle, time and MAC is already fixed."""
    return wire.sign_command({
        **envelope,
        "time": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data": {**envelope["data"], "secret_ref": {
            "version": wire.VERSION, "consumer": route.consumer, "instance": route.instance, "host": route.host, "secret_handle": handle}},
    }, route.key_id, route.signing_key)


def prepare(envelope: dict, route: Route) -> dict:
    """The command with a placeholder handle, to validate before asking for a secret."""
    try:
        if set(envelope["data"]) != {"scope"}:
            raise SecretCommandError("invalid_command", 'the command data must be exactly {"scope": {...}}; the secret reference is added here')
        wire.scope_bytes(envelope["data"]["scope"])
        if not wire.uuid_ok(envelope["command_id"]):
            raise SecretCommandError("invalid_command", "the command id must be a lowercase hyphenated UUID")
        command = assemble(envelope, route, wire.b64encode(bytes(32)))
        if len(wire.canonical(command)) > wire.MAX_WIRE_BYTES:
            raise wire.WireError()
        return command
    except wire.WireError:
        raise SecretCommandError("invalid_command", "the command breaks the bb-ephemeral-1 rules: ASCII strings, no floats, "
                                 "a scope of exactly operation, resource and parameters, and the size limits") from None


def _timestamp(value) -> bool:
    """A real UTC time in the one form the consumer writes."""
    form = "%Y-%m-%dT%H:%M:%SZ"
    try:
        return dt.datetime.strptime(value, form).strftime(form) == value
    except (TypeError, ValueError):
        return False


def _handle(answer: bytes, command_id: str, instance: str) -> str:
    try:
        response = wire.parse_wire(answer)
        same = response.get("version") == wire.VERSION
        if same and response.get("status") == "ok" and set(response) == {"version", "status", "command_id", "instance", "secret_handle", "expires_at"}:
            if (response["command_id"], response["instance"]) == (command_id, instance) and _timestamp(response["expires_at"]):
                wire.b64decode(response["secret_handle"], length=32)
                return response["secret_handle"]
        if same and response.get("status") == "error" and set(response) == {"version", "status", "code", "retryable", "command_id"} and response["command_id"] in (command_id, None):
            if response["code"] == "ingress_rejected" and response["retryable"] is False:
                raise SecretCommandError("ingress_rejected", "the consumer refused this secret or its scope; no command was published")
            if response["code"] == "ingress_unavailable" and response["retryable"] is True:
                raise SecretCommandError("ingress_unavailable", "the consumer cannot take a secret right now; no command was published")
    except wire.WireError:
        pass
    raise SecretCommandError(*_UNKNOWN)


def submit(connection, route: Route, command_id: str, scope: dict, secret: bytearray) -> str:
    """Give the secret to the live consumer and return its one-time handle."""
    body = wire.canonical({"version": wire.VERSION, "command_id": command_id, "consumer": route.consumer,
                           "instance": route.instance, "host": route.host, "scope": scope})
    payload = bytearray().join((body[:-1], b',"secret_b64":"', base64.urlsafe_b64encode(secret).rstrip(b"="), b'"}'))
    wipe(secret)
    try:
        answer = connection.request(route.submit_subject, payload)
    except NotDelivered:
        raise SecretCommandError("ingress_unavailable", "no consumer is listening on this route; no command was published") from None
    except Unanswered:
        raise SecretCommandError(*_UNKNOWN) from None
    finally:
        wipe(payload)
    return _handle(answer, command_id, route.instance)


def _unconfirmed(command_id: str, exit_code: int = 3) -> SecretCommandError:
    return SecretCommandError("publish_unconfirmed", f"command {command_id} may have been published; check its outcome before trying again, "
                              "and then use a fresh secret and a new command", exit_code)


def publish(connection, command: dict, stream: str) -> dict:
    """Publish once and return the receipt of the stream that stored it."""
    try:
        ack = json.loads(connection.request(command["subject"], wire.canonical(command), command["command_id"]))
    except NotDelivered:
        ack = {"error": None}
    except (Unanswered, ValueError):
        raise _unconfirmed(command["command_id"]) from None
    if type(ack) is dict and "error" in ack:
        raise SecretCommandError("publish_refused", "no stream stored the command; the secret will expire unused")
    if type(ack) is not dict or ack.get("stream") != stream or type(ack.get("seq")) is not int or ack["seq"] < 1:
        raise _unconfirmed(command["command_id"])
    if ack.get("duplicate") is True:
        raise SecretCommandError("command_id_reused", "a command with this id was already published, so this one was dropped; use a new id")
    return {"stream": stream, "seq": ack["seq"], "duplicate": False}


def send(envelope: dict, route: Route, *, read, valid_command, connect, stream: str, terminal: bool = False) -> dict:
    """Read, submit, publish. ``envelope`` has already passed ``prepare``."""
    secret, connection, command = None, None, None
    try:
        with Signals(terminal) as signals:
            try:
                secret = read(signals)
                try:
                    connection = connect(route)
                except NotDelivered:
                    raise SecretCommandError("ingress_unavailable", "the broker could not be reached over TLS with this route's login; nothing was sent") from None
                handle = submit(connection, route, envelope["command_id"], envelope["data"]["scope"], secret)
                signed = assemble(envelope, route, handle)
                if not valid_command(signed, signed["subject"]):
                    raise SecretCommandError("invalid_command", "the finished command failed its schema; it was not published")
                command = signed
                return publish(connection, command, stream)
            finally:
                if secret is not None:
                    wipe(secret)
                if connection is not None:
                    connection.close()
    except Interrupted as interrupt:
        if command is not None:
            raise _unconfirmed(envelope["command_id"], 128 + interrupt.number) from None
        raise SecretCommandError("interrupted", "stopped before the command was published; a secret already sent will expire unused",
                                 128 + interrupt.number) from None
