"""BB-66 projection milestone against a guarded, owned Redis child."""
import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SERVICE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE))
from core import asm, publisher, sweep
from core.resp import Connection
from isolated_redis import DisposableRedis
from clients.hermes import HermesAdapter


class ProjectionTest(unittest.TestCase):
    def setUp(self):
        self.redis = DisposableRedis()
        connect = socket.create_connection
        def guard(address, *args, **kwargs):
            host, port = address
            child = DisposableRedis.active.get(port)
            if host != '127.0.0.1' or child is None or child.poll() is not None:
                raise AssertionError(f'non-owned endpoint: {address}')
            return connect(address, *args, **kwargs)
        self.guard = mock.patch('socket.create_connection', side_effect=guard)
        self.guard.start()
        self.addCleanup(self.guard.stop)
        self.addCleanup(self.redis.close)
        self.redis.start()
        self.prefix = self.redis.prefix
        self.env = mock.patch.dict(os.environ, {'BLOODBANK_ASM': 'true',
            'ASM_REDIS_URL': self.redis.url, 'HERMES_HOME': '/profiles/example',
            'BB_HOOK_PARENT_PID': '99999999'}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.dispatch = mock.patch.object(asm, 'dispatch')
        self.dispatch.start()
        self.addCleanup(self.dispatch.stop)
        self.scope = 'hermes:a:example'

    def emit(self, kind, *, tool='', lane='', event=None, **kwargs):
        data = {'tool_call_id': tool}
        if lane:
            data['child_session_id'] = lane
        asm.record('hermes', kind, None, data, prefix=self.prefix,
                   native_session_id='session-1', event_id=event, **kwargs)

    def read(self, **kwargs):
        with Connection(self.redis.url) as conn:
            return asm.read_projection(conn, self.scope, prefix=self.prefix, **kwargs)

    def test_nested_children_replay_turn_and_exit(self):
        start = 'bloodbank.agent.session.started'
        request = 'bloodbank.agent.tool.requested'
        done = 'bloodbank.agent.tool.completed'
        self.emit(start, employee='employee-1', parent_scope='parent-scope')
        self.emit(request, tool='outer', event='e1')
        self.emit(request, tool='inner', event='e2')
        row = self.read()
        self.assertEqual(row['lanes']['main']['primary'], ['session', 'working', 'working'])
        self.assertTrue(row['lanes']['main']['derived']['busy'])
        self.assertEqual((row['scope'], row['employee'], row['session'], row['parent_scope']),
                         (self.scope, 'employee-1', 'session-1', 'parent-scope'))
        self.emit(done, tool='inner', event='e3')
        self.emit(done, tool='inner', event='e3')
        self.emit(done, tool='missing', event='e4')
        self.assertEqual(self.read()['lanes']['main']['primary'], ['session', 'working'])
        self.emit('bloodbank.agent.invocation.started', lane='child')
        self.emit(request, tool='child-call', lane='child')
        self.assertEqual(self.read()['lanes']['child']['primary'], ['session', 'working'])
        self.emit(done, tool='outer', event='e5')
        self.assertTrue(self.read()['lanes']['main']['derived']['idle'])
        self.emit('bloodbank.conversation.turn.completed')
        self.assertIn('child', self.read()['lanes'])
        self.emit('bloodbank.agent.invocation.completed', lane='child')
        self.assertNotIn('child', self.read()['lanes'])
        self.emit('bloodbank.agent.session.ended', hook_name='on_session_finalize')
        self.assertEqual(self.read()['lanes'], {})
        self.assertIsNone(self.read()['session'])

    def test_burnout_boundaries_and_new_declaration(self):
        self.emit('bloodbank.agent.session.started')
        for i, project in enumerate(('one', 'two', 'three')):
            self.emit('bloodbank.agent.tool.requested', tool=f't{i}', project=project)
        with Connection(self.redis.url) as c:
            key = f'{self.prefix}asm:a:{self.scope}'
            p = json.loads(c.command('HGET', key, 'projection_v1'))
            now = p['work_since']
            boundary = now + 7200000 - p['work_ms']
            before = asm.read_projection(c, self.scope, prefix=self.prefix, now_ms=boundary - 1)
            at = asm.read_projection(c, self.scope, prefix=self.prefix, now_ms=boundary)
            self.assertFalse(before['lanes']['main']['derived']['burnout'])
            self.assertTrue(at['lanes']['main']['derived']['burnout'])
            config = {'version': 1, 'derived': {'long_work': {'primary': 'working', 'min_projects': 3}}}
            self.assertTrue(asm.read_projection(c, self.scope, prefix=self.prefix,
                                                config=config)['lanes']['main']['derived']['long_work'])
            p['projects'].pop('three')
            c.command('HSET', key, 'projection_v1', json.dumps(p))
            self.assertFalse(asm.read_projection(c, self.scope, prefix=self.prefix,
                              now_ms=now + 7200000)['lanes']['main']['derived']['burnout'])

    def test_fire_observer_terminates_projection(self):
        self.emit('bloodbank.agent.session.started')
        self.emit('bloodbank.agent.tool.requested', tool='active')
        with Connection(self.redis.url) as c:
            key = f'{self.prefix}asm:a:{self.scope}'
            c.command('HSET', key, 'last_ms', '1')
            raw = c.command('HGETALL', key)
            h = dict(zip(raw[::2], raw[1::2]))
            asm.fire(c, self.scope, 'discover', h, prefix=self.prefix)
            self.assertEqual(asm.read_projection(c, self.scope, prefix=self.prefix)['lanes']['main']['primary'],
                             ['session', 'working'])
            raw = c.command('HGETALL', key)
            current = dict(zip(raw[::2], raw[1::2]))
            self.assertNotEqual(current['last_ms'], h['last_ms'])
            asm.fire(c, self.scope, 'gone', current, prefix=self.prefix)
            self.assertIsNone(asm.read_projection(c, self.scope, prefix=self.prefix))

    def test_absent_unresolved_and_config_validation(self):
        with Connection(self.redis.url) as c:
            self.assertIsNone(asm.read_projection(c, 'absent', prefix=self.prefix))
            c.command('HSET', f'{self.prefix}asm:a:legacy', 'state', 'idle')
            self.assertEqual(asm.read_projection(c, 'legacy', prefix=self.prefix)['status'], 'unresolved')
        self.emit('bloodbank.agent.session.started')
        row = self.read()
        self.assertIsNone(row['employee'])
        self.assertIsNone(row['parent_scope'])
        for invalid in ({}, {'version': 1, 'derived': {'x': {'primary': 'busy'}}},
                        {'version': 1, 'derived': {'x': {'primary': 'working', 'min_projects': True}}}):
            with self.assertRaises(ValueError):
                asm.validate_projection_config(invalid)

    def test_prompt_busy_until_turn_end(self):
        self.emit('bloodbank.agent.session.started', event='s')
        self.emit('bloodbank.conversation.turn.started', event='p')
        lane = self.read()['lanes']['main']
        self.assertEqual(lane['primary'], ['session'])
        self.assertTrue(lane['derived']['busy'])
        self.emit('bloodbank.conversation.turn.completed', event='q')
        self.assertTrue(self.read()['lanes']['main']['derived']['idle'])

    def test_subscription_unique_two_project_union_and_config_reset(self):
        self.emit('bloodbank.agent.session.started', event='start')
        cfg = {'version': 1, 'derived': {}, 'subscriptions': {'five': {'projects': ['one', 'two'], 'threshold': 5}}}
        with Connection(self.redis.url) as c:
            asm.configure_projection(c, self.scope, cfg, prefix=self.prefix)
        for i, project in enumerate(['one', 'other', 'two', 'one', 'two', 'one', 'two']):
            self.emit('bloodbank.agent.tool.requested', tool=f't{i}', event=f'r{i}', project=project)
            self.emit('bloodbank.agent.tool.completed', tool=f't{i}', event=f'd{i}', project=project)
            with Connection(self.redis.url) as c:
                self.assertEqual(c.command('XLEN', f'{self.prefix}asm:subscription:{self.scope}'), 0 if i < 5 else 1)
            self.emit('bloodbank.agent.tool.completed', tool=f't{i}', event=f'd{i}', project=project)
        with Connection(self.redis.url) as c:
            row = asm.read_projection(c, self.scope, prefix=self.prefix)
            self.assertEqual(row['subscriptions']['five'], {'count': 5, 'fired': True})
            stream = f'{self.prefix}asm:subscription:{self.scope}'
            self.assertEqual(c.command('XLEN', stream), 1)
            asm.configure_projection(c, self.scope, cfg, prefix=self.prefix)
            self.assertEqual(asm.read_projection(c, self.scope, prefix=self.prefix)['subscriptions']['five']['count'], 5)
            cfg['subscriptions']['five']['threshold'] = 3
            asm.configure_projection(c, self.scope, cfg, prefix=self.prefix)
            self.assertEqual(asm.read_projection(c, self.scope, prefix=self.prefix)['subscriptions'], {})

    def test_generation_reset_survives_events_and_expiry(self):
        self.emit('bloodbank.agent.session.started', event='start')
        cfg = {'version': 1, 'derived': {}, 'inactivity_ms': 1000,
               'subscriptions': {'test': {'projects': ['one'], 'threshold': 3}}}
        with Connection(self.redis.url) as c:
            asm.configure_projection(c, self.scope, cfg, prefix=self.prefix)
        self.emit('bloodbank.agent.tool.requested', tool='first', event='r1', project='one')
        self.emit('bloodbank.agent.tool.completed', tool='first', event='d1', project='one')
        self.assertEqual(self.read()['subscriptions']['test']['count'], 1)
        cfg['subscriptions']['test']['threshold'] = 2
        with Connection(self.redis.url) as c:
            asm.configure_projection(c, self.scope, cfg, prefix=self.prefix)
        self.emit('bloodbank.agent.tool.requested', tool='second', event='r2', project='one')
        self.emit('bloodbank.agent.tool.completed', tool='second', event='d2', project='one')
        self.assertEqual(self.read()['subscriptions']['test'], {'count': 1, 'fired': False})
        with Connection(self.redis.url) as c:
            key = f'{self.prefix}asm:a:{self.scope}'
            c.command('HSET', key, 'basis', 'sid', 'pid', 0)
            activity = int(c.command('HGET', key, 'activity_ms'))
            sweep.sweep_once(c, now_ms=activity + 1000, discover=False, prefix=self.prefix)
        self.emit('bloodbank.agent.tool.completed', tool='second', event='d2', project='one')
        self.assertEqual(self.read()['status'], 'expired')
        self.emit('bloodbank.agent.tool.requested', tool='third', event='r3', project='one')
        self.emit('bloodbank.agent.tool.completed', tool='third', event='d3', project='one')
        self.assertEqual(self.read()['subscriptions']['test'], {'count': 2, 'fired': True})
        with Connection(self.redis.url) as c:
            self.assertEqual(c.command('XLEN', f'{self.prefix}asm:subscription:{self.scope}'), 1)

    def test_observer_verdicts_are_fenced_against_fresh_sessions(self):
        for verdict in ('stale', 'gone'):
            with self.subTest(verdict=verdict):
                scope = f'{self.scope}-{verdict}'
                def send(kind, sid, event, tool=''):
                    with mock.patch.object(asm, 'resolve_scope', return_value=(scope, 'agent-env', 0, 0)):
                        asm.record('hermes', kind, None, {'tool_call_id': tool}, prefix=self.prefix,
                                   native_session_id=sid, event_id=event)
                send('bloodbank.agent.session.started', 'A', 'start-a')
                send('bloodbank.agent.tool.requested', 'A', 'tool-a', 'a')
                with Connection(self.redis.url) as c:
                    key = f'{self.prefix}asm:a:{scope}'
                    c.command('HSET', key, 'basis', 'proc-env', 'pid', 12345, 'starttime', 99)
                    timestamp = int(c.command('HGET', key, 'last_ms'))
                    original = asm.fire
                    seen = []
                    def interleave(conn, target, signal, h, *args, **kwargs):
                        if target == scope and signal == verdict:
                            seen.append(signal)
                            send('bloodbank.agent.session.started', 'B', 'start-b')
                            send('bloodbank.agent.tool.requested', 'B', 'tool-b', 'b')
                        return original(conn, target, signal, h, *args, **kwargs)
                    with mock.patch.object(sweep, '_alive', return_value=(verdict == 'stale')), mock.patch.object(asm, 'fire', side_effect=interleave):
                        sweep.sweep_once(c, now_ms=timestamp + sweep.STALE_MS + 1, discover=False, prefix=self.prefix)
                    self.assertEqual(seen, [verdict])
                    row = asm.read_projection(c, scope, prefix=self.prefix)
                    self.assertEqual(row['session'], 'B')
                    self.assertEqual(row['lanes']['main']['primary'], ['session', 'working'])
                    self.assertNotIn(row['legacy_state'], ('stale', 'gone'))

    def test_expiry_configuration_change_fences_stale_sweep(self):
        self.emit('bloodbank.agent.session.started', event='start')
        with Connection(self.redis.url) as c:
            key = f'{self.prefix}asm:a:{self.scope}'
            c.command('HSET', key, 'basis', 'sid', 'pid', 0)
            activity = int(c.command('HGET', key, 'activity_ms'))
            asm.configure_projection(c, self.scope, {'version': 1, 'derived': {}, 'inactivity_ms': 1000}, prefix=self.prefix)
            original = asm.fire
            for bounce in (False, True):
                def interleave(conn, scope, signal, h, *args, **kwargs):
                    if signal == 'expire':
                        asm.configure_projection(conn, scope, {'version': 1, 'derived': {}, 'inactivity_ms': 86400000}, prefix=self.prefix)
                        if bounce:
                            asm.configure_projection(conn, scope, {'version': 1, 'derived': {}, 'inactivity_ms': 1000}, prefix=self.prefix)
                    return original(conn, scope, signal, h, *args, **kwargs)
                with mock.patch.object(asm, 'fire', side_effect=interleave):
                    result = sweep.sweep_once(c, now_ms=activity + 1000, discover=False, prefix=self.prefix)
                self.assertEqual(result['reaped'], 0)
                self.assertEqual(self.read()['status'], 'resolved')
                if not bounce:
                    asm.configure_projection(c, self.scope, {'version': 1, 'derived': {}, 'inactivity_ms': 1000}, prefix=self.prefix)
            self.assertEqual(sweep.sweep_once(c, now_ms=activity + 1000, discover=False, prefix=self.prefix)['reaped'], 1)
            self.assertEqual(self.read()['status'], 'expired')

    def test_long_child_lane_identity_and_replay(self):
        self.emit('bloodbank.agent.session.started', event='start')
        first, second = 'a' * 64 + '1', 'a' * 64 + '2'
        first_key = asm._lane('sub_start', {'child_session_id': first})
        second_key = asm._lane('sub_start', {'child_session_id': second})
        self.assertNotEqual(first_key, second_key)
        self.assertEqual(asm._lane('sub_start', {'child_session_id': 'short'}), 'short')
        self.assertNotEqual(first_key, asm._lane('sub_start', {'child_session_id': first_key}))
        self.assertNotEqual('raw:sha256:x', asm._lane('sub_start', {'child_session_id': 'raw:sha256:x'}))
        for i, child in enumerate((first, second)):
            self.emit('bloodbank.agent.invocation.started', event=f's{i}', lane=child)
            self.emit('bloodbank.agent.tool.requested', event=f'r{i}', tool=f't{i}', lane=child)
        self.assertEqual(self.read()['lanes'][first_key]['primary'], ['session', 'working'])
        self.assertEqual(self.read()['lanes'][second_key]['primary'], ['session', 'working'])
        self.emit('bloodbank.agent.invocation.completed', event='d0', lane=first)
        self.emit('bloodbank.agent.invocation.completed', event='d0', lane=first)
        self.assertNotIn(first_key, self.read()['lanes'])
        self.assertEqual(self.read()['lanes'][second_key]['primary'], ['session', 'working'])
        self.emit('bloodbank.agent.invocation.completed', event='d1', lane=second)
        self.assertNotIn(second_key, self.read()['lanes'])

    def test_superseded_session_cannot_take_over(self):
        def send(kind, sid, event, tool='', **kw):
            asm.record('hermes', kind, None, {'tool_call_id': tool}, prefix=self.prefix,
                       native_session_id=sid, event_id=event, **kw)
        start, req, done = ('bloodbank.agent.session.started', 'bloodbank.agent.tool.requested',
                            'bloodbank.agent.tool.completed')
        send(start, 'A', 'as', employee='old')
        send(req, 'A', 'ar', 'a')
        send(start, 'B', 'bs', employee='current', parent_scope='parent')
        send(req, 'B', 'br', 'b')
        for kind, event, tool, kw in ((done, 'ad', 'a', {}),
                ('bloodbank.conversation.turn.completed', 'aq', '', {}),
                (req, 'ar2', 'late', {}),
                ('bloodbank.agent.session.ended', 'ae', '', {'hook_name': 'on_session_finalize'}),
                (start, 'as2', '', {})):
            send(kind, 'A', event, tool, **kw)
            row = self.read()
            self.assertEqual((row['session'], row['employee'], row['parent_scope']), ('B', 'current', 'parent'))
            self.assertEqual(row['lanes']['main']['primary'], ['session', 'working'])
        send(start, 'C', 'cs')
        self.assertEqual(self.read()['session'], 'C')

    def test_existing_history_adopted_on_noop(self):
        with Connection(self.redis.url) as c:
            asm.fire(c, self.scope, 'start', {'cli': 'hermes', 'basis': 'agent-env', 'profile': 'example'}, prefix=self.prefix)
            stream, key = f'{self.prefix}asm:t:{self.scope}', f'{self.prefix}asm:a:{self.scope}'
            self.assertGreater(c.command('TTL', stream), 0)
            self.emit('bloodbank.agent.session.started', event='adopt')
            self.assertEqual(c.command('XLEN', stream), 1)
            self.assertEqual(c.command('TTL', stream), -1)
            c.command('HSET', key, 'basis', 'sid', 'pid', 0)
            activity = int(c.command('HGET', key, 'activity_ms'))
            asm.configure_projection(c, self.scope, {'version': 1, 'derived': {}, 'inactivity_ms': 1000}, prefix=self.prefix)
            sweep.sweep_once(c, now_ms=activity + 1000, discover=False, prefix=self.prefix)
            self.assertEqual(self.read()['status'], 'expired')
            self.assertEqual(c.command('TTL', stream), -1)
            self.assertEqual(c.command('XLEN', stream), 1)

    def test_interleaved_discovery_fences_stale_expiry(self):
        self.emit('bloodbank.agent.session.started', event='s')
        discovered = {'cli': 'hermes', 'profile': 'example', 'pid': 12345, 'starttime': 99,
                      'scope': self.scope, 'cwd': '', 'session': '', 'pane': ''}
        with Connection(self.redis.url) as c:
            key = f'{self.prefix}asm:a:{self.scope}'
            asm.configure_projection(c, self.scope, {'version': 1, 'derived': {}, 'inactivity_ms': 1000}, prefix=self.prefix)
            activity = int(c.command('HGET', key, 'activity_ms'))
            original = asm.fire
            observed = []
            def interleave(conn, scope, signal, h, *args, **kwargs):
                if signal == 'expire':
                    with mock.patch.object(asm, 'fire', original), mock.patch.object(sweep.agent_discovery, 'discover', return_value=[discovered]), mock.patch.object(sweep, '_alive', return_value=True):
                        observed.append(sweep.sweep_once(conn, now_ms=activity + 1000, discover=True, prefix=self.prefix))
                return original(conn, scope, signal, h, *args, **kwargs)
            with mock.patch.object(asm, 'fire', side_effect=interleave):
                outer = sweep.sweep_once(c, now_ms=activity + 1000, discover=False, prefix=self.prefix)
            self.assertEqual(observed[0]['found'], 1)
            self.assertEqual(outer['reaped'], 0)
            self.assertEqual(self.read()['status'], 'resolved')
            self.assertEqual(int(c.command('HGET', key, 'activity_ms')), activity)
            self.assertEqual(sweep.sweep_once(c, now_ms=activity + 2000, discover=False, prefix=self.prefix)['reaped'], 1)
            self.assertEqual(self.read()['status'], 'expired')

    def test_publisher_hub_and_standalone_native_completion_identity(self):
        adapter = HermesAdapter()
        original = asm.record
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {'BB_HOOK_HUB': 'off', 'BLOODBANK_ENABLED': 'true', 'XDG_STATE_HOME': tmp}), \
                 mock.patch.object(adapter, 'get_session_path', return_value=Path(tmp) / 'session.json'), \
                 mock.patch.object(adapter, 'log'), mock.patch.object(publisher, 'publish_stored', return_value={'stream': 'TEST', 'seq': 1}), \
                 mock.patch('core.attribution._read_snapshot', return_value={'projects': {}}), \
                 mock.patch('core.attribution.verified_workspace_project', return_value='one'), \
                 mock.patch.object(asm, 'record', wraps=lambda *a, **kw: original(*a, prefix=self.prefix, **kw)):
                def run(name, payload, event=None):
                    if event is None: os.environ.pop('BB_HOOK_EVENT_ID', None)
                    else: os.environ['BB_HOOK_EVENT_ID'] = event
                    with mock.patch.object(adapter, 'read_payload', return_value=payload):
                        self.assertEqual(publisher.run(adapter, ['publish.py', name]), 0)
                for mode in ('standalone', 'hub'):
                    sid = mode + '-session'
                    pin = lambda i: f'00000000-0000-4000-8000-{i:012d}' if mode == 'hub' else None
                    run('on_session_start', {'session_id': sid}, pin(1))
                    with Connection(self.redis.url) as c:
                        asm.configure_projection(c, self.scope, {'version': 1, 'derived': {}, 'subscriptions': {'five': {'projects': ['one', 'two'], 'threshold': 5}}}, prefix=self.prefix)
                    for i in range(6):
                        payload = {'session_id': sid, 'tool_call_id': f'tool-{i}'}
                        run('pre_tool_call', payload, pin(10 + i * 2))
                        run('pre_tool_call', payload, pin(10 + i * 2))
                        run('post_tool_call', payload, pin(11 + i * 2))
                        run('post_tool_call', payload, pin(11 + i * 2))
                        with Connection(self.redis.url) as c:
                            self.assertEqual(c.command('XLEN', f'{self.prefix}asm:subscription:{self.scope}'), (0 if mode == 'standalone' else 1) + (1 if i >= 4 else 0))
                    self.assertEqual(self.read()['subscriptions']['five'], {'count': 5, 'fired': True})

    def test_identity_ceiling_refuses_without_evicting(self):
        import hashlib
        self.emit('bloodbank.agent.session.started', event='s')
        digest = hashlib.sha1((self.scope + '\0session-1').encode()).hexdigest()
        with Connection(self.redis.url) as c:
            events = f'{self.prefix}asm:session:{digest}:events'
            for base in range(1, 100000, 1000):
                c.command('SADD', events, *(f'fake-{i}' for i in range(base, min(base + 1000, 100000))))
            self.assertEqual(c.command('SCARD', events), 100000)
        self.emit('bloodbank.agent.tool.requested', event='over', tool='t')
        self.assertEqual(self.read()['accounting'], 'refused_identity_limit')
        self.assertEqual(self.read()['lanes']['main']['primary'], ['session'])
        with Connection(self.redis.url) as c:
            self.assertEqual(c.command('SISMEMBER', events, 's'), 1)
            self.assertEqual(c.command('SISMEMBER', events, 'over'), 0)

    def test_replay_after_expiry_and_new_work_preserves_fired(self):
        self.emit('bloodbank.agent.session.started', event='s')
        config = {'version': 1, 'derived': {}, 'inactivity_ms': 1000,
                  'subscriptions': {'one': {'projects': ['one'], 'threshold': 1}}}
        with Connection(self.redis.url) as c:
            asm.configure_projection(c, self.scope, config, prefix=self.prefix)
        self.emit('bloodbank.agent.tool.requested', event='r', tool='tool', project='one')
        self.emit('bloodbank.agent.tool.completed', event='d', tool='tool', project='one')
        with Connection(self.redis.url) as c:
            key = f'{self.prefix}asm:a:{self.scope}'
            c.command('HSET', key, 'basis', 'sid', 'pid', 0)
            activity = int(c.command('HGET', key, 'activity_ms'))
            sweep.sweep_once(c, now_ms=activity + 1000, discover=False, prefix=self.prefix)
            self.assertEqual(c.command('TTL', f'{self.prefix}asm:t:{self.scope}'), -1)
        self.emit('bloodbank.agent.tool.completed', event='d', tool='tool', project='one')
        self.assertEqual(self.read()['status'], 'expired')
        self.emit('bloodbank.agent.tool.requested', event='r2', tool='new', project='one')
        self.emit('bloodbank.agent.tool.completed', event='d2', tool='new', project='one')
        with Connection(self.redis.url) as c:
            self.assertEqual(self.read()['subscriptions']['one'], {'count': 1, 'fired': True})
            self.assertEqual(c.command('XLEN', f'{self.prefix}asm:subscription:{self.scope}'), 1)

    def test_expiry_activity_and_history(self):
        self.emit('bloodbank.agent.session.started', event='s')
        with Connection(self.redis.url) as c:
            key = f'{self.prefix}asm:a:{self.scope}'
            c.command('HSET', key, 'basis', 'sid', 'pid', '0')
            activity = int(c.command('HGET', key, 'activity_ms'))
            cfg = {'version': 1, 'derived': {}, 'inactivity_ms': 1000}
            asm.configure_projection(c, self.scope, cfg, prefix=self.prefix)
            sweep.sweep_once(c, now_ms=activity + 999, discover=False, prefix=self.prefix)
            self.assertEqual(asm.read_projection(c, self.scope, prefix=self.prefix)['status'], 'resolved')
            self.assertGreater(c.command('XLEN', f'{self.prefix}asm:t:{self.scope}'), 0)
            sweep.sweep_once(c, now_ms=activity + 1000, discover=False, prefix=self.prefix)
            self.assertEqual(asm.read_projection(c, self.scope, prefix=self.prefix)['status'], 'expired')
            self.assertGreater(c.command('XLEN', f'{self.prefix}asm:t:{self.scope}'), 0)

    def test_racing_real_activity_prevents_reap_same_timestamp(self):
        self.emit('bloodbank.agent.session.started', event='s')
        with Connection(self.redis.url) as c:
            key = f'{self.prefix}asm:a:{self.scope}'
            c.command('HSET', key, 'basis', 'sid', 'pid', 0)
            raw = c.command('HGETALL', key); old = dict(zip(raw[::2], raw[1::2]))
            activity = int(old['activity_ms'])
            self.emit('bloodbank.agent.tool.requested', event='r', tool='t')
            c.command('HSET', key, 'activity_ms', activity)
            result = asm.fire(c, self.scope, 'expire', old, prefix=self.prefix,
                              expected_activity=activity, expire_before=activity)
            self.assertIsNone(result)
            self.assertEqual(self.read()['status'], 'resolved')

    def test_discovered_headless_hermes_protects_inactive_projection(self):
        self.emit('bloodbank.agent.session.started', event='s')
        discovered = {'cli': 'hermes', 'profile': 'example', 'pid': 12345, 'starttime': 99,
                      'scope': self.scope, 'cwd': '', 'session': '', 'pane': ''}
        with Connection(self.redis.url) as c:
            key = f'{self.prefix}asm:a:{self.scope}'
            activity = int(c.command('HGET', key, 'activity_ms'))
            asm.configure_projection(c, self.scope, {'version': 1, 'derived': {}, 'inactivity_ms': 1000}, prefix=self.prefix)
            with mock.patch.object(sweep.agent_discovery, 'discover', return_value=[discovered]), \
                 mock.patch.object(sweep, '_alive', return_value=True):
                sweep.sweep_once(c, now_ms=activity + 2000, discover=True, prefix=self.prefix)
            self.assertEqual(self.read()['status'], 'resolved')
            self.assertEqual(int(c.command('HGET', key, 'activity_ms')), activity)
            self.assertEqual(c.command('TTL', f'{self.prefix}asm:t:{self.scope}'), -1)

    def test_liveness_and_observers_do_not_refresh_activity(self):
        self.emit('bloodbank.agent.session.started', event='start')
        with Connection(self.redis.url) as c:
            key = f'{self.prefix}asm:a:{self.scope}'
            activity = int(c.command('HGET', key, 'activity_ms'))
            asm.configure_projection(c, self.scope, {'version': 1, 'derived': {}, 'inactivity_ms': 1000}, prefix=self.prefix)
            c.command('HSET', key, 'basis', 'proc-env', 'pid', '12345', 'starttime', '99')
            with mock.patch.object(sweep, '_alive', return_value=True):
                sweep.sweep_once(c, now_ms=activity + 2000, discover=False, prefix=self.prefix)
            self.assertEqual(asm.read_projection(c, self.scope, prefix=self.prefix)['status'], 'resolved')
            self.assertEqual(int(c.command('HGET', key, 'activity_ms')), activity)
            raw = c.command('HGETALL', key); h = dict(zip(raw[::2], raw[1::2]))
            asm.fire(c, self.scope, 'ack', h, prefix=self.prefix)
            self.assertEqual(int(c.command('HGET', key, 'activity_ms')), activity)
            c.command('HSET', key, 'basis', 'sid', 'pid', '0')
            sweep.sweep_once(c, now_ms=activity + 2000, discover=False, prefix=self.prefix)
            self.assertEqual(asm.read_projection(c, self.scope, prefix=self.prefix)['status'], 'expired')

    def test_publisher_attribution_through_observe(self):
        adapter = mock.Mock()
        adapter.name = 'hermes'; adapter.agent_dir = SERVICE / 'hermes'
        adapter.native_session_id.return_value = 'session-1'
        adapter.correlation_for_native.return_value = 'corr'
        mapping = {'pre': ('bloodbank.agent.tool.requested', 'x')}
        original = asm.record
        with mock.patch.object(publisher, 'resolve_alert_map', return_value={}), \
             mock.patch.object(publisher, 'resolve_map', return_value=mapping), \
             mock.patch('core.attribution._read_snapshot', return_value={'projects': {}}), \
             mock.patch('core.attribution.verified_workspace_project', side_effect=['one', 'two', 'three']), \
             mock.patch.object(asm, 'record', wraps=lambda *a, **kw: original(*a, prefix=self.prefix, **kw)):
            for i in range(3):
                publisher._asm_observe(adapter, 'pre', {'tool_call_id': f't{i}'}, event_id=f'e{i}')
        self.assertEqual(self.read()['projects'], ['one', 'three', 'two'])

    def test_publisher_real_verified_workspace(self):
        adapter = mock.Mock()
        adapter.name = 'hermes'; adapter.agent_dir = SERVICE / 'hermes'
        adapter.native_session_id.return_value = 'session-1'
        adapter.correlation_for_native.return_value = 'corr'
        mapping = {'pre': ('bloodbank.agent.tool.requested', 'x')}
        original = asm.record
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry = {'projects': {}, 'domains': {}}
            paths = []
            for project in ('one', 'two', 'three'):
                path = root / project; path.mkdir(); paths.append(path)
                (path / '.project.json').write_text(json.dumps({'project_id': project}))
                registry['projects'][project] = {'repo_path': str(path)}
            with mock.patch.object(publisher, 'resolve_alert_map', return_value={}), \
                 mock.patch.object(publisher, 'resolve_map', return_value=mapping), \
                 mock.patch('core.attribution._read_snapshot', return_value=registry), \
                 mock.patch.object(asm, 'record', wraps=lambda *a, **kw: original(*a, prefix=self.prefix, **kw)):
                for i, path in enumerate(paths):
                    publisher._asm_observe(adapter, 'pre', {'tool_call_id': f't{i}', 'cwd': str(path)}, event_id=f'v{i}')
        self.assertEqual(self.read()['projects'], ['one', 'three', 'two'])

    def test_publisher_run_hermes_telegram_replay(self):
        adapter = HermesAdapter()
        original = asm.record
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            payload = {'session_id': 'session-1', 'extra': {'user_message': 'hello',
                       'origin': {'platform': 'telegram'}, 'cwd': str(state)}}
            with mock.patch.dict(os.environ, {'BB_HOOK_HUB': 'off', 'BLOODBANK_ENABLED': 'true',
                                              'XDG_STATE_HOME': str(state)}), \
                 mock.patch.object(adapter, 'read_payload', return_value=payload), \
                 mock.patch.object(adapter, 'get_session_path', return_value=state / 'session.json'), \
                 mock.patch.object(adapter, 'log'), \
                 mock.patch.object(publisher, 'publish_stored', return_value={'stream': 'TEST', 'seq': 1}), \
                 mock.patch.object(asm, 'record', wraps=lambda *a, **kw: original(*a, prefix=self.prefix, **kw)), \
                 mock.patch('core.attribution._read_snapshot', return_value=None):
                for _ in range(2):
                    os.environ['BB_HOOK_EVENT_ID'] = '12345678-1234-4234-9234-123456789abc'
                    self.assertEqual(publisher.run(adapter, ['publish.py', 'pre_llm_call']), 0)
            row = self.read()
            self.assertEqual(row['session'], 'session-1')
            self.assertTrue(row['lanes']['main']['derived']['busy'])
            with Connection(self.redis.url) as c:
                self.assertEqual(c.command('HGET', f'{self.prefix}asm:a:{self.scope}', 'activity_seq'), '1')

    def test_schema_parity_and_pinned_event_carriage(self):
        import jsonschema
        schema = json.loads((SERVICE / 'schemas/asm-state-config.v1.json').read_text())
        for invalid in ({'version': 1, 'derived': {'valid\n': {'primary': 'working'}}},
                        {'version': 1, 'derived': {}, 'subscriptions': {'sub': {'projects': ['one\n'], 'threshold': 1}}}):
            with self.assertRaises(ValueError): asm.validate_projection_config(invalid)
            self.assertFalse(jsonschema.Draft202012Validator(schema).is_valid(invalid))
        for valid in ({'version': 1.0, 'derived': {}}, {'version': 1, 'derived': {}, 'inactivity_ms': 1000.0}):
            self.assertTrue(jsonschema.Draft202012Validator(schema).is_valid(valid))
            asm.validate_projection_config(valid)
        jsonschema.Draft202012Validator.check_schema(schema)
        jsonschema.validate(asm.DEFAULT_DERIVED, schema)
        for invalid in ({}, {'version': 1, 'derived': {'a': {'primary': 'working', 'min_projects': True}}},
                        {'version': 1, 'derived': {}, 'subscriptions': {'x': {'projects': ['one', 'one'], 'threshold': 5}}},
                        {'version': 1, 'derived': {}, 'subscriptions': {'x': {'projects': [], 'threshold': True}}},
                        {'version': 1, 'derived': {}, 'inactivity_ms': 0}):
            with self.assertRaises(ValueError):
                asm.validate_projection_config(invalid)
            with self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate(invalid, schema)
        adapter = mock.Mock(name='adapter')
        adapter.name = 'hermes'; adapter.agent_dir = SERVICE / 'hermes'
        adapter.native_session_id.return_value = 'session-1'
        adapter.correlation_for_native.return_value = 'corr'
        with mock.patch.object(asm, 'record') as record, \
             mock.patch.object(publisher, 'resolve_alert_map', return_value={}), \
             mock.patch.object(publisher, 'resolve_map', return_value={'pre_tool_call': ('bloodbank.agent.tool.requested', 'x')}):
            publisher._asm_observe(adapter, 'pre_tool_call', {'tool_call_id': 't'}, event_id='pinned')
            self.assertEqual(record.call_args.kwargs['event_id'], 'pinned')

if __name__ == '__main__':
    unittest.main()
