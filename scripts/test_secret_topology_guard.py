import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('guard', ROOT / 'scripts/secret_topology_guard.py')
assert spec and spec.loader
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
SCHEMAS = ROOT / 'schemas'
docs = [json.loads(p.read_text()) for p in SCHEMAS.rglob('*.json')]
registry = Registry().with_resources((d['$id'], Resource.from_contents(d)) for d in docs)
by_id = {d['$id']: d for d in docs}
BASE = 'https://33god.dev/schemas/_common/'
SENTINEL = 'FIXTURE_SENTINEL_NOT_A_REAL_SECRET'
BANNED_HANDLES = ('pairing_handle', 'pairingHandle', 'secretHandle', 'pairingCode', 'secretRef', 'nested_pairing_handle')


class GuardTests(unittest.TestCase):
    def test_inventory_and_runtime_prohibited(self):
        self.assertGreaterEqual(g.schema_check(SCHEMAS), 28)
        guard = Draft202012Validator(by_id[BASE + 'command-secret-guard.v1.json'], registry=registry)
        for value in ({'data': {'Password': SENTINEL}}, {'data': [{'nested': {'pairing_code': SENTINEL}}]}, {'secret_ref': {}}):
            self.assertFalse(guard.is_valid(value))
        self.assertTrue(guard.is_valid({'usage': {'input_tokens': 10, 'output_tokens': 8}, 'window_handle': 'safe'}))
        for name in BANNED_HANDLES:
            self.assertFalse(guard.is_valid({'data': {'nested': [{name: SENTINEL}]}}), name)

    def test_raw_base_schema_compatibility(self):
        # Raw readers still see the exact original properties and required list.
        # This also prevents drift between the ordinary and profile envelopes.
        base = by_id[BASE + 'cloudevent_base.v1.json']
        envelope = by_id[BASE + 'cloudevent_envelope.v1.json']
        self.assertEqual(base['properties'], envelope['properties'])
        self.assertEqual(base['required'], envelope['required'])
        self.assertIn('actor', base['properties'])
        self.assertIn('id', base['required'])

    def test_full_existing_open_command_rejects_known_handles(self):
        schema = by_id['https://33god.dev/schemas/bloodbank/agent/invocation.start.json']
        validator = Draft202012Validator(schema, registry=registry)
        command = {
            'specversion': '1.0', 'id': '00000000-0000-4000-8000-000000000001',
            'command_id': '00000000-0000-4000-8000-000000000001',
            'source': 'urn:fixture:test', 'type': 'bloodbank.agent.invocation.start',
            'kind': 'command', 'domain': 'agent', 'time': '2026-01-01T00:00:00Z',
            'subject': 'bloodbank.cmd.agent.invocation.start', 'correlationid': '00000000-0000-4000-8000-000000000002',
            'causationid': None, 'producer': 'fixture', 'service': 'fixture',
            'datacontenttype': 'application/json', 'dataschema': 'apicurio://holyfields/bloodbank.agent.invocation.start/versions/1',
            'schemaref': 'bloodbank.agent.invocation.start.v1', 'actor': {'type': 'service', 'agent_id': 'fixture'},
            'idempotency_key': 'fixture', 'delivery': 'single_consumer',
            'data': {'target_agent_id': 'fixture', 'prompt': 'fixture', 'window_handle': 'safe'}
        }
        self.assertTrue(validator.is_valid(command))
        for name in BANNED_HANDLES:
            bad = copy.deepcopy(command)
            bad['data'][name] = SENTINEL
            self.assertFalse(validator.is_valid(bad), name)

    def test_complete_synthetic_profile_and_no_payload_opt_in(self):
        schema = json.loads((ROOT / 'scripts/fixtures/bb87-future-command.schema.json').read_text())
        guard = Draft202012Validator(schema, registry=registry)
        vector = json.loads((ROOT / 'docs/contracts/ephemeral-secret-ingress-vectors.json').read_text())
        obj = copy.deepcopy(vector['envelope_without_mac'])
        obj.update(type='bloodbank.fixture.fixture.execute', subject='bloodbank.cmd.fixture.fixture.execute',
                   correlationid='00000000-0000-4000-8000-000000000002', producer='fixture', service='fixture', domain='fixture')
        obj['actor']['agent_id'] = 'fixture'
        # MAC is the BB-84 vector value; envelope adaptation does not re-sign it.
        # This test proves schema shape only, never cryptographic validity.
        obj['ephemeralproof']['mac'] = vector['command_mac_b64']
        self.assertTrue(guard.is_valid(obj), [e.message for e in guard.iter_errors(obj)])
        ordinary = Draft202012Validator(by_id[BASE + 'cloudevent_base.v1.json'], registry=registry)
        self.assertFalse(ordinary.is_valid(obj))
        for name in BANNED_HANDLES:
            # Even a future schema that explicitly declares the forbidden
            # parameter cannot weaken the inherited profile's instance guard.
            amended = copy.deepcopy(schema)
            amended['properties']['data']['properties']['scope']['properties']['parameters']['properties'][name] = {'type': 'string'}
            bad = copy.deepcopy(obj)
            bad['data']['scope']['parameters'][name] = SENTINEL
            self.assertFalse(Draft202012Validator(amended, registry=registry).is_valid(bad), name)
        for mutation in ('inline', 'ref_extra', 'bad_mac', 'misplaced', 'extra_parameter', 'extra_envelope'):
            bad = copy.deepcopy(obj)
            if mutation == 'inline': bad['data']['scope']['parameters']['password'] = SENTINEL
            if mutation == 'ref_extra': bad['data']['secret_ref']['extra'] = SENTINEL
            if mutation == 'bad_mac': bad['ephemeralproof']['mac'] = 'A' * 42 + 'B'
            if mutation == 'misplaced': bad['secret_handle'] = SENTINEL
            if mutation == 'extra_parameter': bad['data']['scope']['parameters']['other'] = SENTINEL
            if mutation == 'extra_envelope': bad['unknown'] = SENTINEL
            self.assertFalse(guard.is_valid(bad), mutation)

    def test_device_enrollment(self):
        schema = by_id['https://33god.dev/schemas/bloodbank/project/device.enroll.json']
        validator = Draft202012Validator(schema, registry=registry)
        command = json.loads((ROOT / 'services/agent-hooks/tests/fixtures/project.device.enroll.command.ios.json').read_text())
        self.assertTrue(validator.is_valid(command))
        for field in ('secret_ref', 'password'):
            bad = copy.deepcopy(command)
            bad['data'][field] = SENTINEL
            self.assertFalse(validator.is_valid(bad))

    def run_guard(self, root):
        env = dict(os.environ, BLOODBANK_SCHEMAS_DIR=str(root))
        return subprocess.run([sys.executable, str(ROOT / 'scripts/secret_topology_guard.py')], env=env, text=True, capture_output=True)

    def test_real_cli_mutated_schema_root(self):
        with tempfile.TemporaryDirectory(prefix='bb87-schema-') as tmp:
            root = Path(tmp) / 'schemas'
            shutil.copytree(SCHEMAS, root)
            target = root / 'bloodbank/agent/invocation.start.json'
            original = json.loads(target.read_text())
            cases = []
            # The synthetic future registration passes the actual inventory, but
            # an open nested parameter fails it, even if no instance is supplied.
            fixture_path = root / 'bloodbank/fixture/future.json'
            fixture_path.parent.mkdir()
            future = json.loads((ROOT / 'scripts/fixtures/bb87-future-command.schema.json').read_text())
            fixture_path.write_text(json.dumps(future))
            self.assertEqual(self.run_guard(root).returncode, 0)
            for file, component_path in (
                ('ephemeral-profile-guard.v1.json', ('properties', 'data', 'properties')),
                ('ephemeral-command.v1.json', ('$defs', 'secret_ref', 'properties')),
            ):
                component = root / '_common' / file
                pristine = json.loads(component.read_text())
                amended = copy.deepcopy(pristine)
                spot = amended
                for key in component_path:
                    spot = spot[key]
                spot['pairing_handle'] = {'type': 'string'}
                component.write_text(json.dumps(amended))
                self.assertNotEqual(self.run_guard(root).returncode, 0)
                component.write_text(json.dumps(pristine))
            for name in BANNED_HANDLES:
                candidate = copy.deepcopy(future)
                candidate['properties']['data']['properties']['scope']['properties']['parameters']['properties'][name] = {'type': 'string'}
                fixture_path.write_text(json.dumps(candidate))
                result = self.run_guard(root)
                self.assertNotEqual(result.returncode, 0, name)
                self.assertNotIn(SENTINEL, result.stdout + result.stderr)
                env = dict(os.environ, BLOODBANK_SCHEMAS_DIR=str(root))
                result = subprocess.run(['bash', str(ROOT / 'scripts/validate_schemas.sh')], env=env, text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0, name)
                self.assertIn('prohibited property declaration', result.stderr)
            future['properties']['data']['properties']['scope']['properties']['parameters']['properties']['unsafe'] = {'type': 'object'}
            fixture_path.write_text(json.dumps(future))
            self.assertNotEqual(self.run_guard(root).returncode, 0)
            fixture_path.unlink()
            for name in BANNED_HANDLES:
                doc = copy.deepcopy(original)
                doc['properties']['data']['properties'][name] = {'type': 'string'}
                target.write_text(json.dumps(doc))
                result = self.run_guard(root)
                self.assertNotEqual(result.returncode, 0, name)
                env = dict(os.environ, BLOODBANK_SCHEMAS_DIR=str(root))
                result = subprocess.run(['bash', str(ROOT / 'scripts/validate_schemas.sh')], env=env, text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0, name)
                self.assertIn('prohibited property declaration', result.stderr)
            # Traverse composition, arrays and referenced definitions.
            for variant in ('direct', 'definition', 'array', 'composed_kind', 'inherited_kind', 'unsupported_ref'):
                doc = copy.deepcopy(original)
                if variant == 'direct': doc['properties']['data']['properties']['password'] = {'const': SENTINEL}
                if variant == 'definition':
                    doc['$defs'] = {'bad': {'properties': {'credential': {'const': SENTINEL}}}}
                    doc['properties']['data']['properties']['nested'] = {'$ref': '#/$defs/bad'}
                if variant == 'array': doc['properties']['data']['properties']['nested'] = {'type': 'array', 'items': {'properties': {'secret': {'const': SENTINEL}}}}
                if variant == 'composed_kind':
                    kind = doc['properties'].pop('kind')
                    doc['allOf'].append({'properties': {'kind': kind}, 'properties_extra': SENTINEL})
                    doc['properties']['data']['properties']['password'] = {'const': SENTINEL}
                if variant == 'inherited_kind':
                    kind = doc['properties'].pop('kind')
                    doc['$defs'] = {'kind_layer': {'properties': {'kind': kind}}}
                    doc['allOf'].append({'$ref': '#/$defs/kind_layer'})
                    doc['properties']['data']['properties']['password'] = {'const': SENTINEL}
                if variant == 'unsupported_ref': doc['allOf'].append({'$ref': '#bad' + SENTINEL})
                cases.append(doc)
            for doc in cases:
                target.write_text(json.dumps(doc))
                result = self.run_guard(root)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(SENTINEL, result.stdout + result.stderr)
            target.write_text('{"' + SENTINEL)
            result = self.run_guard(root)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(SENTINEL, result.stdout + result.stderr)
            env = dict(os.environ, BLOODBANK_SCHEMAS_DIR=str(root))
            result = subprocess.run(['bash', str(ROOT / 'scripts/validate_schemas.sh')], env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(SENTINEL, result.stdout + result.stderr)

    def test_topology(self):
        manifest = json.loads((ROOT / 'compose/nats/streams.json').read_text())
        g.topology(manifest, [])
        for subject in ('>', 'bloodbank.>', 'bloodbank.*.*.*.*.*', 'bloodbank.ephemeral.*.*.*.submit', '_INBOX.*.>', 'private.>'):
            bad = copy.deepcopy(manifest)
            bad['streams'][0]['name'] = SENTINEL
            bad['streams'][0]['subjects'].append(subject)
            with self.assertRaises(g.GuardError) as exc: g.topology(bad, ['private'])
            self.assertNotIn(SENTINEL, str(exc.exception))
        self.assertFalse(g.overlaps('a.>', 'a'))
        self.assertFalse(g.overlaps('a.*', 'a.b.c'))
        self.assertTrue(g.overlaps('a.*.>', 'a.b.c'))
        with tempfile.TemporaryDirectory(prefix='bb87-topology-') as tmp:
            path = Path(tmp) / 'streams.json'
            mutant = copy.deepcopy(manifest)
            mutant['streams'][0]['name'] = SENTINEL
            mutant['streams'][0]['subjects'].append('bloodbank.>')
            path.write_text(json.dumps(mutant))
            env = dict(os.environ, BLOODBANK_STREAMS_FILE=str(path))
            result = subprocess.run([sys.executable, str(ROOT / 'scripts/secret_topology_guard.py')], env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('overlap', result.stderr)
            self.assertNotIn(SENTINEL, result.stdout + result.stderr)
            path.write_text('{"' + SENTINEL)
            result = subprocess.run([sys.executable, str(ROOT / 'scripts/secret_topology_guard.py')], env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(SENTINEL, result.stdout + result.stderr)
        bad = copy.deepcopy(manifest)
        bad['streams'][-1]['subjects'].remove('bloodbank.rpy.>')
        with self.assertRaises(g.GuardError): g.topology(bad, [])

    def test_missing_dependency_fails_closed(self):
        # -S disables site packages in a fresh interpreter.
        with tempfile.TemporaryDirectory(prefix='bb87-python-') as tmp:
            link = Path(tmp) / 'python3'
            link.symlink_to(sys.executable)
            shim = Path(tmp) / 'python3-shim'
            shim.write_text('#!/bin/sh\nexec "' + str(link) + '" -S "$@"\n')
            shim.chmod(0o755)
            link.unlink()
            link.symlink_to(shim)
            # Use a separate real interpreter path to avoid recursive symlink.
            shim.write_text('#!/bin/sh\nexec "' + sys.executable + '" -S "$@"\n')
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ['PATH'])
            result = subprocess.run(['bash', str(ROOT / 'scripts/validate_schemas.sh')], env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('requires jsonschema', result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
