"""BB-113: native evidence to pinned, payload-free observation."""
import concurrent.futures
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
    count = 0
    lock = threading.Lock()
    def do_GET(self):
        with self.lock:
            type(self).count += 1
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
            assert any('project' in e['data'] and e['data']['project'] is None for e in candidates)
            store.close()
    finally:
        server.shutdown(); server.server_close(); Registry.delay = 0


def test_synthetic_native_client_matrix(tmp_path, monkeypatch):
    """Source-backed adapter shapes, not captured native traffic.

    cwd examples: agent-hooks/tests/test_working_directory.py:29-37;
    workspacePaths and PreInvocation: agent-hooks/clients/antigravity.py:3-16.
    """
    import test_hub
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_hub, '_free_socket_path', lambda _: 'hub.sock')
    repo, registry = project(tmp_path)
    other = tmp_path / 'unregistered'; other.mkdir()
    Registry.body = json.dumps(registry).encode(); Registry.delay = 0
    server = ThreadingHTTPServer(('127.0.0.1', 0), Registry)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env_extra = {'PJANGLER_REGISTRY_URL': f'http://127.0.0.1:{server.server_port}/registry',
                 'XDG_CACHE_HOME': str(tmp_path / 'cache')}
    try:
        with HubHarness(tmp_path, echo_handler('echo', 'SAFE'), env_extra=env_extra) as hub:
            env = dict(os.environ, **env_extra, BB_HOOK_SOCKET=hub.sock)
            cases = [
                ('claude', 'UserPromptSubmit', {'cwd': str(repo)}, 'demo'),
                ('copilot', 'userPromptSubmitted', {'cwd': str(repo)}, 'demo'),
                ('codex', 'UserPromptSubmit', {'cwd': str(repo)}, 'demo'),
                ('hermes', 'pre_llm_call', {'cwd': str(repo)}, 'demo'),
                ('antigravity', 'PreInvocation', {'workspacePaths': [str(repo)]}, 'demo'),
                ('gemini', 'BeforeAgent', {'cwd': str(repo)}, 'demo'),
                ('opencode', 'chat.message', {'cwd': str(repo)}, 'demo'),
                ('kimi', 'UserPromptSubmit', {'cwd': str(repo)}, 'demo'),
                ('claude', 'UserPromptSubmit', {}, None),
                ('claude', 'UserPromptSubmit', {'cwd': str(repo), 'working_directory': str(other)}, None),
                ('claude', 'UserPromptSubmit', {'cwd': str(other)}, None),
                ('openclaw', 'prompt', {'cwd': str(repo)}, None),
            ]
            store = ReceiptStore(tmp_path / 'receipts.sqlite3')
            for n, (cli, native, fields, expected) in enumerate(cases):
                # Synthetic privacy marker is never expected to leave the native request.
                payload = {**fields, 'session_id': f'matrix-{n}', 'prompt': 'PRIVATE-MATRIX'}
                result = subprocess.run([str(CLIENT), cli, native], input=json.dumps(payload),
                                        text=True, capture_output=True, env=env, cwd=tmp_path, timeout=5)
                assert result.returncode == 0
                deadline = time.monotonic() + 5
                matches = []
                while time.monotonic() < deadline:
                    matches = [json.loads(row['envelope']) for row in store.pending_observations(200)
                               if json.loads(row['envelope'])['data']['invocation']['session_id'] == f'matrix-{n}']
                    if matches:
                        break
                    time.sleep(.03)
                assert matches, (cli, native)
                event = matches[-1]
                assert 'project' in event['data'] and event['data']['project'] == expected
                assert 'PRIVATE-MATRIX' not in json.dumps(event) and str(repo) not in json.dumps(event)
                validate_envelope(event)
            store.close()
    finally:
        server.shutdown(); server.server_close(); Registry.delay = 0


def test_concurrent_slow_registry_does_not_starve_real_hub(tmp_path, monkeypatch):
    """Admission is bounded; overloaded invocations settle unknown, not pending."""
    import test_hub
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_hub, '_free_socket_path', lambda _: 'hub.sock')
    repo, registry = project(tmp_path)
    Registry.body = json.dumps(registry).encode()
    Registry.delay = 0
    server = ThreadingHTTPServer(('127.0.0.1', 0), Registry)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env_extra = {'PJANGLER_REGISTRY_URL': f'http://127.0.0.1:{server.server_port}/registry',
                 'XDG_CACHE_HOME': str(tmp_path / 'cache')}
    try:
        with HubHarness(tmp_path, echo_handler('echo', 'SAFE'), env_extra=env_extra) as hub:
            def call(i):
                return hub.request('claude', 'UserPromptSubmit',
                                   {'cwd': str(repo), 'event_id': str(i), 'session_id': str(i)}, timeout=10)
            assert call('warm')['stdout'] == 'SAFE'
            store = ReceiptStore(tmp_path / 'receipts.sqlite3')
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                events = [json.loads(r['envelope']) for r in store.pending_observations(100)]
                if any(e['data'].get('project') == 'demo' for e in events):
                    break
                time.sleep(.03)
            assert any(e['data'].get('project') == 'demo' for e in events)
            Registry.delay = 3
            with Registry.lock:
                start = Registry.count
            with concurrent.futures.ThreadPoolExecutor(max_workers=40) as pool:
                futures = [pool.submit(call, i) for i in range(40)]
                deadline = time.monotonic() + 10   # a busy CI runner can take over 2 s to start four lookups
                while time.monotonic() < deadline:
                    with Registry.lock:
                        active = Registry.count - start
                    if active >= 4:
                        break
                    time.sleep(.01)
                assert active == 4
                before = time.monotonic()
                response = call('probe')
                elapsed = time.monotonic() - before
                assert response['stdout'] == 'SAFE'
                assert elapsed < .35, f'native response starved: {elapsed:.3f}s'
                assert all(f.result()['stdout'] == 'SAFE' for f in futures)
                with Registry.lock:
                    assert Registry.count - start <= 4
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with sqlite3.connect(tmp_path / 'receipts.sqlite3') as db:
                    pending = db.execute('SELECT COUNT(*) FROM invocations WHERE attribution_pending=1').fetchone()[0]
                if not pending:
                    break
                time.sleep(.05)
            assert pending == 0
            events = [json.loads(r['envelope']) for r in store.pending_observations(200)]
            probe = next(e for e in events if e['data']['invocation']['session_id'] == 'probe')
            assert probe['project_kind'] == 'service' and 'project' in probe['data'] and probe['data']['project'] is None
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


def test_hub_linked_worktree(tmp_path, monkeypatch):
    import test_hub
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_hub, '_free_socket_path', lambda _: 'hub.sock')
    repo, registry = project(tmp_path)
    subprocess.run(['git', '-C', str(repo), 'init'], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
                    'commit', '--allow-empty', '-m', 'base'], check=True, capture_output=True)
    tree = tmp_path / 'linked'
    subprocess.run(['git', '-C', str(repo), 'worktree', 'add', '--detach', str(tree), 'HEAD'], check=True, capture_output=True)
    Registry.body = json.dumps(registry).encode(); Registry.delay = 0
    server = ThreadingHTTPServer(('127.0.0.1', 0), Registry)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env_extra = {'PJANGLER_REGISTRY_URL': f'http://127.0.0.1:{server.server_port}/registry',
                 'XDG_CACHE_HOME': str(tmp_path / 'cache')}
    try:
        with HubHarness(tmp_path, echo_handler('echo', 'SAFE'), env_extra=env_extra) as hub:
            result = subprocess.run([str(CLIENT), 'claude', 'UserPromptSubmit'],
                input=json.dumps({'cwd': str(tree), 'session_id': 'linked'}), text=True,
                capture_output=True, env=dict(os.environ, **env_extra, BB_HOOK_SOCKET=hub.sock), timeout=5)
            assert result.returncode == 0 and result.stdout.strip() == 'SAFE'
            store = ReceiptStore(tmp_path / 'receipts.sqlite3')
            for _ in range(100):
                matches = [json.loads(r['envelope']) for r in store.pending_observations(100)
                           if json.loads(r['envelope'])['data']['invocation']['session_id'] == 'linked']
                if matches:
                    break
                time.sleep(.05)
            assert matches and matches[-1]['data']['project'] == 'demo'
            store.close()
    finally:
        server.shutdown(); server.server_close()


def test_held_transaction_and_reconciler_retry(tmp_path, monkeypatch):
    import asyncio
    import hub as hubmod
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(hubmod, 'RECEIPT_PATH', tmp_path / 'lock.db')
    monkeypatch.setattr(hubmod, 'PUBLISH_SPOOL', str(tmp_path / 'spool'))
    monkeypatch.setattr(hubmod, 'ATTRIBUTION_SLOTS', 1)
    gate = threading.Event(); resolving = threading.Event(); inside = threading.Event()
    marker = threading.local(); calls = {'fallback': 0, 'normal': 0}

    async def run():
        server = hubmod.Server()
        server.cfg.handlers = [hubmod.Handler({'id': 'echo', 'mode': 'sync',
            'on': ['prompt_submit'], 'command': ['/usr/bin/printf', 'SAFE'], 'timeout_ms': 3000})]
        server.cfg.bindings = {('claude', 'UserPromptSubmit'): {'role': 'prompt_submit'}}
        server.cfg.maybe_reload = lambda: None
        def resolve(req):
            resolving.set(); gate.wait(10)
            return 'hook-hub', 'service', None
        server._resolve_attribution = resolve
        original_batch = server.store.fallback_attribution_batch
        original_observe = server.store._observe
        original_pin = server.store.pin_attribution
        def pin(*args, **kwargs):
            calls['normal'] += 1
            if calls['normal'] <= 4:
                raise sqlite3.OperationalError('temporary')
            return original_pin(*args, **kwargs)
        def batch(*args, **kwargs):
            calls['fallback'] += 1
            if calls['fallback'] <= 4:
                raise sqlite3.OperationalError('temporary')
            marker.active = True
            try:
                return original_batch(*args, **kwargs)
            finally:
                marker.active = False
        def observe(*args, **kwargs):
            if getattr(marker, 'active', False) and not inside.is_set():
                inside.set(); gate.wait(10)
            return original_observe(*args, **kwargs)
        server.store.pin_attribution = pin
        server.store.fallback_attribution_batch = batch
        server.store._observe = observe
        listener = await asyncio.start_unix_server(server.handle, path='lock.sock')
        async def invoke(s):
            reader, writer = await asyncio.open_unix_connection('lock.sock')
            writer.write(json.dumps({'v':1, 'cli':'claude', 'native':'UserPromptSubmit', 'env':{},
                'payload':{'session_id':s, 'event_id':s}}).encode() + b'\n'); await writer.drain()
            response = json.loads(await asyncio.wait_for(reader.readline(), 3))
            writer.close(); await writer.wait_closed(); return response
        try:
            assert (await invoke('one'))['stdout'] == 'SAFE'
            assert await asyncio.to_thread(resolving.wait, 2)
            assert (await invoke('overload'))['stdout'] == 'SAFE'
            await asyncio.wait_for(server.fallback_task, 4)
            assert calls['fallback'] == 4
            # The existing reconciler starts the next bounded round, without a new request.
            await server.reconcile_receipts()
            assert await asyncio.to_thread(inside.wait, 2)
            start = time.monotonic()
            assert (await asyncio.wait_for(invoke('probe'), .7))['stdout'] == 'SAFE'
            duplicate = await asyncio.wait_for(invoke('one'), .7)
            assert duplicate['deduplicated'] is True
            assert time.monotonic() - start < .7
            gate.set()
            await asyncio.wait_for(server.fallback_task, 4)
            assert (await invoke('probe'))['deduplicated'] is True
            await asyncio.gather(*list(server.attribution_tasks))
            assert calls['normal'] == 4
            await server.reconcile_receipts()
            with sqlite3.connect(tmp_path / 'lock.db') as db:
                rows = dict(db.execute("SELECT session_id,attribution_pending FROM invocations"))
            assert rows['one'] == 0 and rows['overload'] == 0
            events = [json.loads(r['envelope']) for r in server.store.pending_observations(100)]
            for session in ('one', 'overload'):
                event = next(e for e in events if e['data']['invocation']['session_id'] == session)
                assert 'project' in event['data'] and event['data']['project'] is None
        finally:
            gate.set(); listener.close(); await listener.wait_closed()
            await asyncio.gather(*list(server.background), return_exceptions=True)
            server.attribution_pool.shutdown(wait=True); server.store.close()
    asyncio.run(run())


def test_three_state_migration_and_recovery(tmp_path):
    path = tmp_path / 'states.db'
    store = ReceiptStore(path)
    row = {'invocation_id': 'legacy', 'cli': 'claude', 'native': 'UserPromptSubmit',
           'role': None, 'event_type': None, 'session_id': None, 'identity_kind': 'provided',
           'received_at': '2026-12-31T00:00:00Z'}
    store.claim(row)
    old = store.pending_observations()[0]['envelope']
    store.close()
    with sqlite3.connect(path) as db:
        db.execute('ALTER TABLE invocations DROP COLUMN referenced_project_looked')
    store = ReceiptStore(path)
    assert store.pending_observations()[0]['envelope'] == old
    store.finish('legacy')
    legacy = [json.loads(r['envelope']) for r in store.pending_observations()
              if json.loads(r['envelope'])['data']['invocation']['invocation_id'] == 'legacy'][-1]
    assert 'project' not in legacy['data']
    store.claim(dict(row, invocation_id='unknown', project=None, project_kind=None, attribution_pending=1))
    assert store.pin_attribution('unknown', 'bound', 'project', None)
    store.claim(dict(row, invocation_id='overload', project=None, project_kind=None, attribution_pending=2))
    store.recover()
    events = [json.loads(r['envelope']) for r in store.pending_observations()]
    for iid in ('unknown', 'overload'):
        event = next(e for e in events if e['data']['invocation']['invocation_id'] == iid)
        assert 'project' in event['data'] and event['data']['project'] is None
        validate_envelope(event)
    assert next(e for e in events if e['data']['invocation']['invocation_id'] == 'unknown')['project'] == 'bound'
    store.close()


def test_overload_held_and_transient_pin_through_real_socket(tmp_path, monkeypatch):
    import asyncio
    import hub as hubmod
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(hubmod, 'RECEIPT_PATH', tmp_path / 'socket.sqlite3')
    monkeypatch.setattr(hubmod, 'PUBLISH_SPOOL', str(tmp_path / 'spool'))
    monkeypatch.setattr(hubmod, 'ATTRIBUTION_SLOTS', 1)
    gate = threading.Event()
    entered = threading.Event()
    calls = []

    async def run():
        server = hubmod.Server()
        server.cfg.handlers = [hubmod.Handler({'id': 'echo', 'mode': 'sync',
            'on': ['prompt_submit'], 'command': ['/usr/bin/printf', 'SAFE'], 'timeout_ms': 3000})]
        server.cfg.bindings = {('claude', 'UserPromptSubmit'): {'role': 'prompt_submit'}}
        server.cfg.maybe_reload = lambda: None
        def resolve(req):
            gate.wait(5)
            return 'hook-hub', 'service', None
        server._resolve_attribution = resolve
        original = server.store.fallback_attribution_batch
        def blocked_batch(limit=32):
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                assert gate.wait(5)
                raise sqlite3.OperationalError('transient')
            return original()
        server.store.fallback_attribution_batch = blocked_batch
        listener = await asyncio.start_unix_server(server.handle, path='real.sock')
        async def invoke(session):
            reader, writer = await asyncio.open_unix_connection('real.sock')
            request = {'v': 1, 'cli': 'claude', 'native': 'UserPromptSubmit', 'env': {},
                       'payload': {'session_id': session, 'event_id': session, 'prompt': 'SECRET'}}
            writer.write(json.dumps(request).encode() + b'\n')
            await writer.drain()
            response = json.loads(await asyncio.wait_for(reader.readline(), 2))
            writer.close(); await writer.wait_closed()
            return response
        try:
            assert (await invoke('first'))['stdout'] == 'SAFE'
            assert (await invoke('overload'))['stdout'] == 'SAFE'
            assert await asyncio.to_thread(entered.wait, 2)
            assert (await asyncio.wait_for(invoke('probe'), 1))['stdout'] == 'SAFE'
            gate.set()
            for _ in range(100):
                events = [json.loads(r['envelope']) for r in server.store.pending_observations(100)]
                probes = [e for e in events if e['data']['invocation']['session_id'] == 'probe']
                if probes:
                    break
                await asyncio.sleep(.05)
            assert len(calls) >= 2 and probes
            assert 'project' in probes[-1]['data'] and probes[-1]['data']['project'] is None
            assert 'SECRET' not in json.dumps(events)
        finally:
            gate.set()
            listener.close(); await listener.wait_closed()
            await asyncio.gather(*list(server.background), return_exceptions=True)
            server.attribution_pool.shutdown(wait=True)
            server.store.close()
    asyncio.run(run())


def test_claim_reconcile_barrier_preserves_attribution(tmp_path, monkeypatch):
    import asyncio
    import hub as h
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(h, 'RECEIPT_PATH', tmp_path / 'race.db')
    monkeypatch.setattr(h, 'PUBLISH_SPOOL', str(tmp_path / 'spool'))

    async def run():
        server = h.Server()
        server.cfg.handlers = [h.Handler({'id': 'echo', 'mode': 'sync', 'on': ['prompt_submit'],
                                         'command': ['/usr/bin/printf', 'SAFE'], 'timeout_ms': 3000})]
        server.cfg.bindings = {('claude', 'UserPromptSubmit'): {'role': 'prompt_submit'}}
        server.cfg.maybe_reload = lambda: None
        server._resolve_attribution = lambda req: ('bound-project', 'project', 'demo')
        committed, release = asyncio.Event(), asyncio.Event()
        original = server.journal
        async def journal(method, *args, **kwargs):
            result = await original(method, *args, **kwargs)
            if method == 'claim':
                committed.set()
                await release.wait()
            return result
        server.journal = journal
        listener = await asyncio.start_unix_server(server.handle, path='race.sock')
        async def invoke():
            reader, writer = await asyncio.open_unix_connection('race.sock')
            writer.write(json.dumps({'v': 1, 'cli': 'claude', 'native': 'UserPromptSubmit', 'env': {},
                'payload': {'session_id': 'race', 'event_id': 'race'}}).encode() + b'\n')
            await writer.drain()
            result = json.loads(await asyncio.wait_for(reader.readline(), 3))
            writer.close(); await writer.wait_closed()
            return result
        try:
            request = asyncio.create_task(invoke())
            await asyncio.wait_for(committed.wait(), 2)
            await server.reconcile_receipts()
            release.set()
            assert (await request)['stdout'] == 'SAFE'
            await asyncio.gather(*list(server.attribution_tasks))
            events = [json.loads(r['envelope']) for r in server.store.pending_observations(100)]
            event = next(e for e in events if e['data']['invocation']['session_id'] == 'race')
            assert event['data']['project'] == 'demo'
            assert (event['project'], event['project_kind']) == ('bound-project', 'project')
        finally:
            release.set(); listener.close(); await listener.wait_closed()
            await asyncio.gather(*list(server.background), return_exceptions=True)
            server.attribution_pool.shutdown(wait=True); server.store.close()
    asyncio.run(run())


def test_duplicate_uses_own_budget_while_handler_runs(tmp_path, monkeypatch):
    import asyncio
    import hub as h
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(h, 'RECEIPT_PATH', tmp_path / 'duplicate.db')
    monkeypatch.setattr(h, 'PUBLISH_SPOOL', str(tmp_path / 'spool'))

    async def run():
        server = h.Server()
        server.cfg.handlers = [h.Handler({'id': 'slow', 'mode': 'sync', 'on': ['prompt_submit'],
            'command': ['/bin/sh', '-c', 'sleep 1.5; printf SAFE'], 'timeout_ms': 3000})]
        server.cfg.bindings = {('claude', 'UserPromptSubmit'): {'role': 'prompt_submit'}}
        server.cfg.maybe_reload = lambda: None
        server._resolve_attribution = lambda req: ('hook-hub', 'service', None)
        listener = await asyncio.start_unix_server(server.handle, path='dup.sock')
        async def invoke(budget):
            reader, writer = await asyncio.open_unix_connection('dup.sock')
            writer.write(json.dumps({'v': 1, 'cli': 'claude', 'native': 'UserPromptSubmit', 'env': {},
                'budget_s': budget, 'payload': {'session_id': 'same', 'event_id': 'same'}}).encode() + b'\n')
            await writer.drain()
            result = json.loads(await asyncio.wait_for(reader.readline(), 4))
            writer.close(); await writer.wait_closed()
            return result
        try:
            first = asyncio.create_task(invoke(3))
            for _ in range(200):
                if server.pending:
                    break
                await asyncio.sleep(.005)
            assert server.pending
            start = time.monotonic()
            second = await invoke(.1)
            assert time.monotonic() - start < .6
            assert second['deduplicated'] is True and second['stdout'] == ''
            assert (await first)['stdout'] == 'SAFE'
            with sqlite3.connect(tmp_path / 'duplicate.db') as db:
                assert db.execute("SELECT count(*) FROM executions WHERE handler_id='slow'").fetchone()[0] == 1
        finally:
            listener.close(); await listener.wait_closed()
            await asyncio.gather(*list(server.background), return_exceptions=True)
            server.attribution_pool.shutdown(wait=True); server.store.close()
    asyncio.run(run())
