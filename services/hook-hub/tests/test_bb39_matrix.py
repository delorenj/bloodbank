"""BB-39: actual publisher -> report -> durable receipt/projection matrix."""
import importlib.util
import json
import socket
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from test_publisher_receipts import Adapter
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hub
from receipts import ReceiptStore, now_iso
from core import publisher, nats_publish
from core.validate import validate_envelope

ROOT = Path(__file__).resolve().parents[2] / 'agent-hooks'


class Broker:
    def __init__(self, mode, greeting_delay=0, seq=17):
        self.mode = mode
        self.seq = seq
        self.greeting_delay = greeting_delay
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(1)
        self.sock.settimeout(2)
        self.port = self.sock.getsockname()[1]
        self.frames = []
        self.error = None
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        try:
            conn, _ = self.sock.accept()
            with conn:
                conn.settimeout(2)
                if self.greeting_delay:
                    time.sleep(self.greeting_delay)
                conn.sendall(b'INFO {"headers":true}\r\n')
                frame = b''
                while b'PING\r\n' not in frame:
                    part = conn.recv(65536)
                    if not part:
                        return
                    frame += part
                self.frames.append(frame)
                inbox = frame.split(b'SUB ', 1)[1].split(b' ', 1)[0]
                payloads = {
                    'valid': json.dumps({'stream': 'BLOODBANK_EVENTS', 'seq': self.seq}).encode(),
                    'malformed': b'not-json', 'wrong_stream': b'{"stream":"OTHER","seq":1}',
                    'zero': b'{"stream":"BLOODBANK_EVENTS","seq":0}',
                    'bool': b'{"stream":"BLOODBANK_EVENTS","seq":true}',
                    'error': b'{"error":{"code":500}}',
                }
                if self.mode in ('pong', 'unrelated', 'wrong_sid'):
                    if self.mode == 'pong':
                        conn.sendall(b'PONG\r\n')
                    else:
                        target = b'_INBOX.other' if self.mode == 'unrelated' else inbox
                        sid = b'2' if self.mode == 'wrong_sid' else b'1'
                        body = payloads['valid']
                        conn.sendall(b'MSG ' + target + b' ' + sid + b' ' + str(len(body)).encode() + b'\r\n' + body + b'\r\n')
                    time.sleep(.25)
                elif self.mode == 'eof':
                    return
                elif self.mode == 'err':
                    conn.sendall(b'-ERR permission violation\r\n')
                elif self.mode == 'hmsg503':
                    header = b'NATS/1.0 503 No Responders\r\n\r\n'
                    conn.sendall(b'HMSG ' + inbox + b' 1 ' + str(len(header)).encode() + b' ' + str(len(header)).encode() + b'\r\n' + header + b'\r\n')
                else:
                    body = payloads[self.mode]
                    wire = b'MSG ' + inbox + b' 1 ' + str(len(body)).encode() + b'\r\n' + body + b'\r\n'
                    if self.mode == 'valid':
                        for offset in range(0, len(wire), 3):
                            conn.sendall(wire[offset:offset + 3])
                    else:
                        conn.sendall(wire)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self.error = exc
        finally:
            self.sock.close()

    def close(self):
        self.thread.join(3)
        assert not self.thread.is_alive()
        assert self.error is None, repr(self.error)


def setup_env(monkeypatch, tmp_path, *, port=1, strict='0', timeout='.12'):
    for key, value in {'HOME': str(tmp_path), 'XDG_STATE_HOME': str(tmp_path / 'state'),
                       'BB_HOOK_HUB': 'off', 'BLOODBANK_ASM': 'false',
                       'BLOODBANK_ENABLED': 'true', 'BLOODBANK_HOOK_STRICT': strict,
                       'BLOODBANK_NATS_HOST': '127.0.0.1', 'BLOODBANK_NATS_PORT': str(port),
                       'BLOODBANK_NATS_TIMEOUT': timeout}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv('BB_HOOK_EVENT_ID', raising=False)
    monkeypatch.delenv('BB_HOOK_OBSERVED_AT', raising=False)


def persist(tmp_path, report, code, expected_id=None):
    parsed = hub.decode_result(json.dumps(report).encode(), b'', code, publisher=True)
    db = tmp_path / 'receipts.db'
    store = ReceiptStore(db)
    iid = str(uuid.uuid4())
    store.claim(dict(invocation_id=iid, cli='claude', native='PostToolUse', role=None,
                     event_type=None, session_id='s', identity_kind='provided', received_at=now_iso()))
    store.select(iid, 'bloodbank-publisher', 'async')
    store.update(iid, 'bloodbank-publisher', parsed.status, **parsed.receipt())
    store.close()
    store = ReceiptStore(db)
    row = store.detail(iid)['executions'][0]
    fact = json.loads(store.pending_observations()[0]['envelope'])
    validate_envelope(fact)
    projection = fact['data']['invocation']['executions'][0]
    for key in ('event_id', 'publish_status', 'stream', 'seq'):
        assert row[key] == projection[key] == report.get(key), (key, row, report)
    if expected_id:
        assert row['event_id'] == expected_id
    store.close()
    return row


@pytest.mark.parametrize('mode,want', [
    ('valid', 'stored'), ('pong', 'sent_unacked'), ('unrelated', 'sent_unacked'),
    ('wrong_sid', 'sent_unacked'), ('malformed', 'failed'), ('wrong_stream', 'failed'),
    ('zero', 'failed'), ('bool', 'failed'), ('error', 'failed'), ('err', 'failed'),
    ('hmsg503', 'failed'), ('eof', 'failed'),
])
def test_real_transport_report_receipt_projection(tmp_path, monkeypatch, mode, want):
    broker = Broker(mode)
    setup_env(monkeypatch, tmp_path, port=broker.port)
    event_id = str(uuid.uuid4())
    monkeypatch.setenv('BB_HOOK_EVENT_ID', event_id)
    report = {}
    try:
        assert publisher.run(Adapter(tmp_path), ['publish.py', 'AfterTool'], report=report) == 0
        assert report['publish_status'] == want
        assert report['event_id'] == event_id
        if want == 'stored':
            assert (report['stream'], report['seq']) == ('BLOODBANK_EVENTS', 17)
        else:
            assert 'stream' not in report and 'seq' not in report
        persist(tmp_path, report, 0, event_id)
        assert len(broker.frames) == 1
        assert event_id.encode() in broker.frames[0]
    finally:
        broker.close()


@pytest.mark.parametrize('seq', [2**63 - 1, 2**63, 2**64 - 1, 2**80 + 13])
def test_large_ack_survives_real_report_storage_and_projection(tmp_path, monkeypatch, seq):
    broker = Broker('valid', seq=seq)
    setup_env(monkeypatch, tmp_path, port=broker.port, timeout='1')
    event_id = str(uuid.uuid4())
    monkeypatch.setenv('BB_HOOK_EVENT_ID', event_id)
    report = {}
    try:
        assert publisher.run(Adapter(tmp_path), ['publish.py', 'AfterTool'], report=report) == 0
        assert (report['event_id'], report['publish_status'], report['stream'], report['seq']) == (
            event_id, 'stored', 'BLOODBANK_EVENTS', seq)
        assert type(report['seq']) is int
        row = persist(tmp_path, report, 0, event_id)
        assert type(row['seq']) is int and row['seq'] == seq
        with sqlite3.connect(tmp_path / 'receipts.db') as db:
            integer, decimal, kind = db.execute('SELECT seq, seq_decimal, typeof(seq_decimal) FROM executions').fetchone()
            if seq > 2**63 - 1:
                assert integer is None and decimal == str(seq) and kind == 'text'
            else:
                assert integer == seq and decimal is None and kind == 'null'
        store = ReceiptStore(tmp_path / 'receipts.db')
        history_row = store.history()['items'][0]['executions'][0]
        assert type(history_row['seq']) is int and history_row['seq'] == seq
        assert 'seq_decimal' not in history_row
        iid = store.history()['items'][0]['invocation_id']
        store.update(iid, 'bloodbank-publisher', 'failed', publish_status='failed')
        preserved = store.detail(iid)['executions'][0]
        assert (preserved['publish_status'], preserved['stream'], preserved['seq']) == (
            'stored', 'BLOODBANK_EVENTS', seq)
        fact = json.loads(store.pending_observations()[0]['envelope'])
        validate_envelope(fact)
        assert fact['data']['invocation']['executions'][0]['seq'] == seq
        store.close()
    finally:
        broker.close()


def test_connect_refused_report(tmp_path, monkeypatch):
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    setup_env(monkeypatch, tmp_path, port=port)
    report = {}
    assert publisher.run(Adapter(tmp_path), ['publish.py', 'AfterTool'], report=report) == 0
    assert report['publish_status'] == 'failed'
    persist(tmp_path, report, 0)


@pytest.mark.parametrize('phase', ['dns', 'connect', 'greeting', 'ack', 'combined'])
@pytest.mark.parametrize('strict', ['0', '1'])
def test_deadline_through_report_and_receipt(tmp_path, monkeypatch, phase, strict):
    delay = .18 if phase == 'greeting' else .07 if phase == 'combined' else 0
    broker = Broker('pong', greeting_delay=delay) if phase in ('greeting', 'ack', 'combined') else None
    setup_env(monkeypatch, tmp_path, port=broker.port if broker else 1, strict=strict, timeout='.10')
    original_resolve = socket.getaddrinfo
    if phase in ('dns', 'combined'):
        def delayed(*args, **kwargs):
            time.sleep(.18 if phase == 'dns' else .06)
            return original_resolve(*args, **kwargs)
        monkeypatch.setattr(socket, 'getaddrinfo', delayed)
    if phase == 'connect':
        real_socket = socket.socket
        class DelayedSocket:
            def __init__(self, *args):
                self.inner = real_socket(*args)
                self.timeout = None
            def settimeout(self, timeout):
                self.timeout = timeout
                self.inner.settimeout(timeout)
            def connect(self, address):
                time.sleep(self.timeout)
                raise TimeoutError('injected connect timeout')
            def close(self):
                self.inner.close()
        monkeypatch.setattr(nats_publish.socket, 'socket', DelayedSocket)
    report = {}
    try:
        started = time.monotonic()
        code = publisher.run(Adapter(tmp_path), ['publish.py', 'AfterTool'], report=report)
        elapsed = time.monotonic() - started
        assert elapsed < .30, (phase, elapsed)
        assert code == int(strict)
        assert report['publish_status'] == ('sent_unacked' if phase == 'ack' else 'failed')
        assert 'stream' not in report and 'seq' not in report
        persist(tmp_path, report, code)
    finally:
        if broker:
            broker.close()


@pytest.mark.parametrize('timeout', ['nan', 'inf', '0', '-1'])
def test_bad_timeout_is_finite_failed(tmp_path, monkeypatch, timeout):
    setup_env(monkeypatch, tmp_path, timeout=timeout)
    report = {}
    started = time.monotonic()
    assert publisher.run(Adapter(tmp_path), ['publish.py', 'AfterTool'], report=report) == 0
    assert time.monotonic() - started < .2
    assert report['publish_status'] == 'failed'
    persist(tmp_path, report, 0)


@pytest.mark.parametrize('hook,enabled,reason', [('AfterTool', 'false', 'publisher_disabled'),
                                               ('unsupported', 'true', 'unsupported_hook')])
def test_skips_persist(tmp_path, monkeypatch, hook, enabled, reason):
    setup_env(monkeypatch, tmp_path)
    monkeypatch.setenv('BLOODBANK_ENABLED', enabled)
    report = {}
    assert publisher.run(Adapter(tmp_path), ['publish.py', hook], report=report) == 0
    assert (report['status'], report['reason']) == ('skipped', reason)
    persist(tmp_path, report, 0)


def test_send_frame_timeout_reports_failed_not_sent(tmp_path, monkeypatch):
    broker = Broker('valid')
    setup_env(monkeypatch, tmp_path, port=broker.port)
    original = nats_publish._send
    calls = []
    def fail_frame(sock, data, deadline):
        calls.append(data)
        if len(calls) == 2:
            raise TimeoutError('injected partial frame send')
        return original(sock, data, deadline)
    monkeypatch.setattr(nats_publish, '_send', fail_frame)
    report = {}
    try:
        assert publisher.run(Adapter(tmp_path), ['publish.py', 'AfterTool'], report=report) == 0
        assert report['publish_status'] == 'failed'
        assert 'stream' not in report and 'seq' not in report
        persist(tmp_path, report, 0)
    finally:
        broker.close()


def test_replay_legacy_published_step_does_not_invent_ack(tmp_path, monkeypatch):
    broker = Broker('valid')
    setup_env(monkeypatch, tmp_path, port=broker.port)
    event_id = str(uuid.uuid4())
    monkeypatch.setenv('BB_HOOK_EVENT_ID', event_id)
    first = {}
    try:
        assert publisher.run(Adapter(tmp_path), ['publish.py', 'AfterTool'], report=first) == 0
        assert first['publish_status'] == 'stored'
    finally:
        broker.close()
    monkeypatch.setenv('BB_HOOK_EVENT_ID', event_id)
    replay = {}
    assert publisher.run(Adapter(tmp_path), ['publish.py', 'AfterTool'], report=replay) == 0
    assert replay['publish_status'] == 'unknown'
    assert 'stream' not in replay and 'seq' not in replay
    persist(tmp_path, replay, 0, event_id)


@pytest.mark.parametrize('strict', ['0', '1'])
def test_post_publish_failure_preserves_confirmed_storage(tmp_path, monkeypatch, capsys, strict):
    broker = Broker('valid')
    setup_env(monkeypatch, tmp_path, port=broker.port, strict=strict)
    event_id = str(uuid.uuid4())
    monkeypatch.setenv('BB_HOOK_EVENT_ID', event_id)
    adapter = Adapter(tmp_path)
    def fail(*args, **kwargs):
        raise RuntimeError('local projection failure')
    monkeypatch.setattr(adapter, 'post_publish', fail)
    spec = importlib.util.spec_from_file_location('bb39_entrypoint', ROOT / 'publish.py')
    entrypoint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entrypoint)
    monkeypatch.setattr(entrypoint, 'get_adapter', lambda name: adapter)
    try:
        code = entrypoint.main(['publish.py', '--client', 'claude', '--hook', 'AfterTool', '--report'])
        report = json.loads(capsys.readouterr().out)
        assert code == int(strict)
        assert (report['status'], report['reason'], report['publish_status'], report['stream'], report['seq']) == ('failed', 'post_publish_error', 'stored', 'BLOODBANK_EVENTS', 17)
        persist(tmp_path, report, code, event_id)
    finally:
        broker.close()


def test_integer_column_migrates_with_existing_stored_and_null_rows(tmp_path):
    path = tmp_path / 'candidate.db'
    store = ReceiptStore(path)
    for iid, seq, status in [('old-stored', 2**63 - 1, 'stored'), ('old-null', None, 'sent')]:
        store.claim(dict(invocation_id=iid, cli='claude', native='PostToolUse', role=None,
                         event_type=None, session_id='s', identity_kind='provided', received_at=now_iso()))
        store.select(iid, 'bloodbank-publisher', 'async')
        store.update(iid, 'bloodbank-publisher', 'succeeded', event_id=iid,
                     publish_status=status, stream='BLOODBANK_EVENTS' if seq else None, seq=seq)
    store.close()
    with sqlite3.connect(path) as db:
        db.execute('ALTER TABLE executions DROP COLUMN seq_decimal')
        before = db.execute('SELECT sequence, envelope FROM observation_outbox ORDER BY sequence').fetchall()
    store = ReceiptStore(path)
    for iid, seq in [('old-stored', 2**63 - 1), ('old-null', None)]:
        execution = store.detail(iid)['executions'][0]
        assert execution['seq'] == seq
        assert 'seq_decimal' not in execution
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT sequence, envelope FROM observation_outbox ORDER BY sequence').fetchall() == before
    store.close()
    store = ReceiptStore(path)
    assert store.detail('old-stored')['executions'][0]['seq'] == 2**63 - 1
    store.close()


def test_actual_legacy_database_migrates_without_ack(tmp_path):
    path = tmp_path / 'legacy.db'
    store = ReceiptStore(path)
    iid = str(uuid.uuid4())
    store.claim(dict(invocation_id=iid, cli='claude', native='PostToolUse', role=None,
                     event_type=None, session_id='s', identity_kind='provided', received_at=now_iso()))
    store.select(iid, 'bloodbank-publisher', 'async')
    store.update(iid, 'bloodbank-publisher', 'succeeded', event_id='legacy-id', publish_status='sent')
    store.close()
    with sqlite3.connect(path) as db:
        db.execute('ALTER TABLE executions DROP COLUMN stream')
        db.execute('ALTER TABLE executions DROP COLUMN seq')
    store = ReceiptStore(path)
    row = store.detail(iid)['executions'][0]
    assert (row['event_id'], row['publish_status'], row['stream'], row['seq']) == ('legacy-id', 'sent', None, None)
    store.close()
    store = ReceiptStore(path)
    row = store.detail(iid)['executions'][0]
    assert (row['stream'], row['seq']) == (None, None)
    store.close()
