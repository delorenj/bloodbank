from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.nats_publish import publish_stored, SentUnacked


def broker(response):
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    def serve():
        try:
            conn, _ = listener.accept()
            with conn:
                conn.sendall(b'INFO {"headers":true}\r\n')
                data = b''
                while b'PING\r\n' not in data:
                    chunk = conn.recv(8192)
                    if not chunk:
                        return
                    data += chunk
                inbox = data.split(b'SUB ', 1)[1].split(b' ', 1)[0]
                response(conn, inbox)
        finally:
            listener.close()
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return port, thread


def send(payload, *, fragment=False, subject=None):
    def reply(conn, inbox):
        target = subject or inbox
        frame = b'MSG ' + target + b' 1 ' + str(len(payload)).encode() + b'\r\n' + payload + b'\r\n'
        if fragment:
            for b in frame:
                conn.sendall(bytes([b]))
        else:
            conn.sendall(frame)
    return reply


def execute(response, timeout=.12):
    port, thread = broker(response)
    with patch.dict(os.environ, {'BLOODBANK_NATS_HOST': '127.0.0.1', 'BLOODBANK_NATS_PORT': str(port)}):
        try:
            return publish_stored('bloodbank.evt.agent.session.started', b'{}', timeout=timeout)
        finally:
            thread.join(timeout=1)


def test_fragmented_ack():
    assert execute(send(b'{"stream":"BLOODBANK_EVENTS","seq":9}', fragment=True)) == {'stream': 'BLOODBANK_EVENTS', 'seq': 9}


@pytest.mark.parametrize('payload', [b'{}', b'not-json', b'{"stream":"OTHER","seq":1}', b'{"stream":"BLOODBANK_EVENTS","seq":true}', b'{"error":{"code":500}}'])
def test_invalid_ack(payload):
    with pytest.raises(RuntimeError):
        execute(send(payload))


def test_pong_only_times_out():
    def respond(conn, inbox):
        conn.sendall(b'PONG\r\n')
        time.sleep(.2)
    start = time.monotonic()
    with pytest.raises(SentUnacked):
        execute(respond, .05)
    assert time.monotonic() - start < .5


def test_eof():
    with pytest.raises(RuntimeError):
        execute(lambda conn, inbox: None)
