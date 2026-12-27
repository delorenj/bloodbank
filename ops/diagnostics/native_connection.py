#!/usr/bin/env python3
"""Bounded connection-only check for the native bb-emit NATS endpoint."""

import argparse
import errno
import json
import math
import socket
import sys
import time

HOST = "127.0.0.1"
DEFAULT_PORT = 4222
DEADLINE_SECONDS = 3.0
MAX_FRAME = 8192
MAX_BYTES = 65536
MAX_FRAMES = 64
CONNECT = b'CONNECT {"verbose":false,"pedantic":false,"headers":true,"name":"bb-emit","lang":"py-stdlib"}\r\n'
PING = b"PING\r\n"
PONG = b"PONG\r\n"


class ProtocolError(Exception):
    pass


class UnsupportedTLS(Exception):
    pass


class EndOfStream(Exception):
    pass


class InvalidArguments(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise InvalidArguments


def _port(value):
    if not value.isascii() or not value.isdecimal():
        raise argparse.ArgumentTypeError("invalid port")
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("invalid port") from None
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("invalid port")
    return number


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _send(sock, data, deadline):
    while data:
        sock.settimeout(_remaining(deadline))
        count = sock.send(data)
        _remaining(deadline)
        if count <= 0:
            raise EndOfStream
        data = data[count:]


class Reader:
    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        self.buffer = b""
        self.received = 0
        self.frames = 0

    def line(self):
        while True:
            _remaining(self.deadline)
            end = self.buffer.find(b"\r\n")
            if end >= 0:
                size = end + 2
                if size > MAX_FRAME or self.frames >= MAX_FRAMES:
                    raise ProtocolError
                line, self.buffer = self.buffer[:size], self.buffer[size:]
                self.frames += 1
                return line
            if len(self.buffer) >= MAX_FRAME or self.received >= MAX_BYTES:
                raise ProtocolError
            self.sock.settimeout(_remaining(self.deadline))
            data = self.sock.recv(min(4096, MAX_BYTES - self.received))
            _remaining(self.deadline)
            if not data:
                raise EndOfStream
            self.received += len(data)
            self.buffer += data


def _reject_constant(_value):
    raise ValueError


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _info(line):
    if not line.startswith(b"INFO "):
        raise ProtocolError
    try:
        info = json.loads(line[5:-2].decode("utf-8"), parse_constant=_reject_constant,
                          parse_float=_finite_float, object_pairs_hook=_object)
    except (UnicodeError, ValueError, RecursionError):
        raise ProtocolError from None
    if not isinstance(info, dict):
        raise ProtocolError
    tls = info.get("tls_required", False)
    if type(tls) is not bool:
        raise ProtocolError
    if tls:
        raise UnsupportedTLS


def _server_error(line):
    if not line.startswith(b"-ERR "):
        return False
    message = line[5:-2]
    if not line.endswith(b"\r\n") or not message or b"\r" in message or b"\n" in message:
        raise ProtocolError
    try:
        message.decode("utf-8")
    except UnicodeError:
        raise ProtocolError from None
    return True


def _terminal(deadline, result):
    return "timeout" if time.monotonic() >= deadline else result


def check(port):
    """Return a fixed result enum; never expose server or exception content."""
    deadline = time.monotonic() + DEADLINE_SECONDS
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(_remaining(deadline))
            sock.connect((HOST, port))
            _remaining(deadline)
            reader = Reader(sock, deadline)
            first = reader.line()
            if _server_error(first):
                return _terminal(deadline, "server_error")
            _info(first)
            if reader.buffer:
                raise ProtocolError
            _send(sock, CONNECT + PING, deadline)
            while True:
                line = reader.line()
                if line == PONG:
                    _remaining(deadline)
                    return "connected_pong"
                if line == PING:
                    _send(sock, PONG, deadline)
                elif line == b"+OK\r\n":
                    continue
                elif line.startswith(b"INFO "):
                    _info(line)
                elif _server_error(line):
                    return _terminal(deadline, "server_error")
                else:
                    raise ProtocolError
    except UnsupportedTLS:
        return _terminal(deadline, "unsupported_tls")
    except ProtocolError:
        return _terminal(deadline, "protocol_error")
    except EndOfStream:
        return _terminal(deadline, "eof")
    except (TimeoutError, socket.timeout):
        return "timeout"
    except OSError as exc:
        if time.monotonic() >= deadline:
            return "timeout"
        return "tcp_refused" if exc.errno == errno.ECONNREFUSED else "connection_error"


def main(argv=None):
    parser = Parser(description="Connection-only native bb-emit endpoint diagnostic.", allow_abbrev=False, add_help=False)
    parser.add_argument("-h", "--help", action="store_true", help="show this help message and exit")
    parser.add_argument("--port", type=_port, default=None, help="loopback port (default: 4222)")
    try:
        args = parser.parse_args(argv)
    except InvalidArguments:
        result, endpoint = "invalid_arguments", None
    else:
        if args.help:
            parser.print_help()
            return 0
        port = DEFAULT_PORT if args.port is None else args.port
        endpoint = {"host": HOST, "port": port,
                    "source": "native_default" if args.port is None else "port_override"}
        result = check(port)
    print(json.dumps({"schema": "bloodbank.native_connection.v1", "endpoint": endpoint,
                      "result": result}, separators=(",", ":")))
    return 0 if result == "connected_pong" else 2 if result == "invalid_arguments" else 1


if __name__ == "__main__":
    sys.exit(main())
