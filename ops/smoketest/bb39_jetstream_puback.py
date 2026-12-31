#!/usr/bin/env python3
"""BB-39 isolated JetStream proof. Starts and removes its own Docker container.

Requires Docker and the local nats:2-alpine image. All runtime files use TMPDIR;
no host hook, live broker or consumer is invoked.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'services' / 'hook-hub'))
sys.path.insert(0, str(ROOT / 'services' / 'agent-hooks'))
from hub import decode_result
from receipts import ReceiptStore, now_iso
from core.validate import validate_envelope


def request(port, subject, value):
    inbox = '_INBOX.' + uuid.uuid4().hex
    body = json.dumps(value).encode()
    with socket.create_connection(('127.0.0.1', port), timeout=3) as sock:
        stream = sock.makefile('rb')
        if not stream.readline().startswith(b'INFO '):
            raise ConnectionError('broker not ready')
        sock.sendall(b'CONNECT {"verbose":false}\r\nSUB ' + inbox.encode() + b' 1\r\nPUB ' + subject.encode() + b' ' + inbox.encode() + b' ' + str(len(body)).encode() + b'\r\n' + body + b'\r\n')
        while True:
            line = stream.readline()
            if line.startswith(b'MSG '):
                data = stream.read(int(line.split()[-1]))
                assert stream.read(2) == b'\r\n'
                return json.loads(data)
            if not line:
                raise RuntimeError('broker closed API request')


def receipt(path, report, raw, code):
    parsed = decode_result(raw, b'', code, publisher=True)
    store = ReceiptStore(path)
    iid = str(uuid.uuid4())
    store.claim(dict(invocation_id=iid, cli='claude', native='fixture', role=None,
                     event_type=None, session_id='isolated', identity_kind='provided', received_at=now_iso()))
    store.select(iid, 'bloodbank-publisher', 'async')
    store.update(iid, 'bloodbank-publisher', parsed.status, **parsed.receipt())
    store.close()
    store = ReceiptStore(path)
    row = store.detail(iid)['executions'][0]
    fact = json.loads(store.pending_observations()[0]['envelope'])
    validate_envelope(fact)
    projection = fact['data']['invocation']['executions'][0]
    for key in ('event_id', 'publish_status', 'stream', 'seq'):
        assert row[key] == projection[key] == report.get(key), (key, row, report)
    store.close()


def main():
    name = 'bb39-' + uuid.uuid4().hex[:12]
    started = False
    with tempfile.TemporaryDirectory(prefix='bb39-jetstream-') as tmp:
        home = Path(tmp)
        try:
            subprocess.run(['docker', 'run', '-d', '--rm', '--name', name, '-p', '127.0.0.1::4222',
                            'nats:2-alpine', '-js'], check=True, stdout=subprocess.DEVNULL)
            started = True
            port = int(subprocess.check_output(['docker', 'port', name, '4222/tcp'], text=True).strip().rsplit(':', 1)[1])
            for attempt in range(30):
                try:
                    result = request(port, '$JS.API.STREAM.CREATE.BLOODBANK_EVENTS',
                                     {'name': 'BLOODBANK_EVENTS', 'subjects': ['bloodbank.evt.agent.tool.completed'], 'storage': 'memory'})
                    break
                except OSError:
                    if attempt == 29:
                        raise
                    time.sleep(.1)
            assert result.get('config', {}).get('name') == 'BLOODBANK_EVENTS', result
            env = {'HOME': str(home), 'XDG_STATE_HOME': str(home / 'state'),
                   'XDG_CONFIG_HOME': str(home / 'config'), 'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                   'TMPDIR': os.environ['TMPDIR'], 'BB_HOOK_HUB': 'off', 'BLOODBANK_ASM': 'false',
                   'BLOODBANK_ENABLED': 'true', 'BLOODBANK_NATS_HOST': '127.0.0.1',
                   'BLOODBANK_NATS_PORT': str(port), 'BLOODBANK_NATS_TIMEOUT': '2',
                   'PYTHONDONTWRITEBYTECODE': '1'}
            def emit(hook):
                event_id = str(uuid.uuid4())
                payload = {'session_id': str(uuid.uuid4()), 'cwd': str(home), 'tool_name': 'Read',
                           'tool_input': {'file_path': 'fixture'}, 'tool_response': 'fixture'}
                process = subprocess.run([sys.executable, str(ROOT / 'services/agent-hooks/publish.py'), '--client',
                                          'claude', '--hook', hook, '--report'], input=json.dumps(payload).encode(),
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={**env, 'BB_HOOK_EVENT_ID': event_id},
                                         cwd=home, timeout=10)
                assert process.returncode == 0, process.stderr
                report = json.loads(process.stdout)
                assert report['event_id'] == event_id, report
                files = list((home / 'state').rglob('*.json'))
                envelopes = [json.loads(f.read_text()).get('prepared_publication') for f in files]
                envelope = next(e['envelope'] for e in envelopes if isinstance(e, dict) and e.get('id') == event_id)
                return process, report, envelope
            proc, report, envelope = emit('PostToolUse')
            assert report['publish_status'] == 'stored', report
            assert report['stream'] == 'BLOODBANK_EVENTS' and type(report['seq']) is int and report['seq'] > 0
            expected = json.dumps(envelope).encode()
            stored = request(port, '$JS.API.STREAM.MSG.GET.BLOODBANK_EVENTS', {'seq': report['seq']})
            actual = base64.b64decode(stored['message']['data'])
            assert actual == expected
            validate_envelope(envelope)
            receipt(home / 'receipts.sqlite', report, proc.stdout, proc.returncode)
            proc2, report2, _ = emit('UserPromptSubmit')
            assert report2['publish_status'] == 'failed' and 'stream' not in report2 and 'seq' not in report2, report2
            receipt(home / 'negative.sqlite', report2, proc2.stdout, proc2.returncode)
            print(json.dumps({'event_id': report['event_id'], 'stream': report['stream'], 'seq': report['seq'],
                              'bytes': len(actual), 'bytes_match': True, 'receipt_reopened': True,
                              'observation_validated': True, 'unmatched_status': report2['publish_status'],
                              'unmatched_seq': None}, sort_keys=True))
        finally:
            if started:
                subprocess.run(['docker', 'stop', name], stdout=subprocess.DEVNULL, check=True)


if __name__ == '__main__':
    main()
