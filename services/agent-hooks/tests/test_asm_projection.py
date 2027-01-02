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
            raw = c.command('HGETALL', key)
            h = dict(zip(raw[::2], raw[1::2]))
            asm.fire(c, self.scope, 'discover', h, prefix=self.prefix)
            self.assertEqual(asm.read_projection(c, self.scope, prefix=self.prefix)['lanes']['main']['primary'],
                             ['session', 'working'])
            asm.fire(c, self.scope, 'gone', h, prefix=self.prefix)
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

    def test_subscription_unique_two_project_union_and_config_reset(self):
        self.emit('bloodbank.agent.session.started', event='start')
        cfg = {'version': 1, 'derived': {}, 'subscriptions': {'five': {'projects': ['one', 'two'], 'threshold': 5}}}
        with Connection(self.redis.url) as c:
            asm.configure_projection(c, self.scope, cfg, prefix=self.prefix)
        for i, project in enumerate(['one', 'other', 'two', 'one', 'two', 'one']):
            self.emit('bloodbank.agent.tool.requested', tool=f't{i}', event=f'r{i}', project=project)
            self.emit('bloodbank.agent.tool.completed', tool=f't{i}', event=f'd{i}', project=project)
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

    def test_schema_parity_and_pinned_event_carriage(self):
        import jsonschema
        schema = json.loads((SERVICE / 'schemas/asm-state-config.v1.json').read_text())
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
