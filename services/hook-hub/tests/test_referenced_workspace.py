"""BB-113: native evidence to pinned, payload-free observation."""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from test_hub import HubHarness, CLIENT, echo_handler
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from receipts import ReceiptStore
from core.attribution import verified_workspace_project
from core.validate import validate_envelope


def project(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / '.project.json').write_text(json.dumps({'project_id': 'demo'}))
    return repo, {'projects': {'demo': {'repo_path': str(repo)}}, 'domains': {}}


def test_strict_workspace_evidence(tmp_path):
    repo, registry = project(tmp_path)
    other = tmp_path / 'other'; other.mkdir()
    good = {'cwd': str(repo)}
    assert verified_workspace_project(good, cli='claude', registry=registry) == 'demo'
    for payload in ({}, {'cwd': str(repo / 'missing')}, {'cwd': str(repo), 'workspacePaths': [str(other)]},
                    {'cwd': str(repo), 'working_directory': None}, {'workspacePaths': [str(repo), str(other)]}):
        assert verified_workspace_project(payload, cli='claude', registry=registry) is None
    assert verified_workspace_project(good, cli='unknown', registry=registry) is None
    assert verified_workspace_project(good, cli='claude', registry={'projects': {}}) is None
    assert verified_workspace_project(good, cli='claude', registry=None) is None


def test_linked_worktree(tmp_path):
    repo, registry = project(tmp_path)
    def git(*args):
        subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True)
    git('init'); git('-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty', '-m', 'base')
    tree = tmp_path / 'linked'
    git('worktree', 'add', '--detach', str(tree), 'HEAD')
    assert verified_workspace_project({'cwd': str(tree)}, cli='claude', registry=registry) == 'demo'


class Registry(BaseHTTPRequestHandler):
    body = b'{}'
    delay = 0
    def do_GET(self):
        time.sleep(self.delay)
        try:
            self.send_response(200); self.end_headers(); self.wfile.write(self.body)
        except OSError:
            pass
    def log_message(self, *args):
        pass


def test_native_client_end_to_end_and_slow_registry(tmp_path, monkeypatch):
    import test_hub
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_hub, '_free_socket_path', lambda _: 'hub.sock')
    repo, registry = project(tmp_path)
    Registry.body = json.dumps(registry).encode(); Registry.delay = 0
    server = ThreadingHTTPServer(('127.0.0.1', 0), Registry)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env_extra = {'PJANGLER_REGISTRY_URL': f'http://127.0.0.1:{server.server_port}/registry',
                 'XDG_CACHE_HOME': str(tmp_path / 'cache')}
    try:
        with HubHarness(tmp_path, echo_handler('echo', 'SAFE'), env_extra=env_extra) as hub:
            env = dict(os.environ, **env_extra, BB_HOOK_SOCKET=hub.sock)
            def invoke(payload):
                return subprocess.run([str(CLIENT), 'claude', 'UserPromptSubmit'], input=json.dumps(payload),
                                      text=True, capture_output=True, env=env, cwd=tmp_path, timeout=5)
            result = invoke({'cwd': str(repo), 'prompt': 'PRIVATE-INPUT'})
            assert result.returncode == 0 and result.stdout.strip() == 'SAFE'
            store = ReceiptStore(tmp_path / 'receipts.sqlite3')
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                rows = store.pending_observations(200)
                matches = [json.loads(r['envelope']) for r in rows if json.loads(r['envelope'])['data'].get('project') == 'demo']
                if matches:
                    break
                time.sleep(.05)
            assert matches
            event = matches[-1]
            validate_envelope(event)
            assert event['data']['project'] == 'demo'
            assert 'PRIVATE-INPUT' not in json.dumps(event)
            assert str(repo) not in json.dumps(event)
            Registry.delay = 2
            before = time.monotonic()
            result = invoke({'cwd': str(repo), 'event_id': 'slow'})
            assert result.returncode == 0 and result.stdout.strip() == 'SAFE'
            assert time.monotonic() - before < 1.5
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                rows = store.pending_observations(200)
                candidates = [json.loads(r['envelope']) for r in rows]
                if len(candidates) >= 2:
                    break
                time.sleep(.05)
            assert len(candidates) >= 2
            assert any('project' not in e['data'] for e in candidates)
            store.close()
    finally:
        server.shutdown(); server.server_close(); Registry.delay = 0


def test_pinning_and_legacy_outbox_migration(tmp_path):
    path = tmp_path / 'journal.db'
    store = ReceiptStore(path)
    row = {'invocation_id':'old', 'cli':'claude', 'native':'UserPromptSubmit', 'role':None,
           'event_type':None, 'session_id':None, 'identity_kind':'provided', 'received_at':'2026-12-31T00:00:00Z'}
    store.claim(row)
    original = store.pending_observations()[0]['envelope']
    store.close()
    with sqlite3.connect(path) as db:
        db.execute('ALTER TABLE invocations DROP COLUMN referenced_project')
    store = ReceiptStore(path)
    assert store.pending_observations()[0]['envelope'] == original
    new = dict(row, invocation_id='new', project=None, project_kind=None, attribution_pending=1)
    store.claim(new)
    assert store.pin_attribution('new', 'bound', 'project', 'demo')
    assert not store.pin_attribution('new', 'different', 'project', 'other')
    events = [json.loads(r['envelope']) for r in store.pending_observations()]
    event = next(e for e in events if e['data']['invocation']['invocation_id'] == 'new')
    assert (event['project'], event['project_kind']) == ('bound', 'project')
    assert event['data']['project'] == 'demo'
    validate_envelope(event)
    store.observation_failed(next(r['sequence'] for r in store.pending_observations() if json.loads(r['envelope'])['id'] == event['id']), 'retry')
    assert next(r['envelope'] for r in store.pending_observations() if json.loads(r['envelope'])['id'] == event['id']) == json.dumps(event, separators=(',', ':'), ensure_ascii=True)
    store.close()
