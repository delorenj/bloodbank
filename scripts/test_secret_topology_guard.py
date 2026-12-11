import copy
import importlib.util
import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('guard', ROOT / 'scripts/secret_topology_guard.py')
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
SCHEMAS = ROOT / 'schemas'
docs = [json.loads(p.read_text()) for p in SCHEMAS.rglob('*.json')]
registry = Registry().with_resources((d['$id'], Resource.from_contents(d)) for d in docs)
by_id = {d['$id']: d for d in docs}
BASE = 'https://33god.dev/schemas/_common/'


class GuardTests(unittest.TestCase):
    def test_schema_inventory(self):
        self.assertGreaterEqual(g.schema_check(SCHEMAS), 28)

    def test_base_rejects_nested_and_keeps_token_accounting(self):
        guard = Draft202012Validator(by_id[BASE + 'command-secret-guard.v1.json'], registry=registry)
        for value in ({'data': {'password': 'fixture'}}, {'data': [{'nested': {'pairing_code': 'fixture'}}]}, {'secret_ref': {}}):
            self.assertFalse(guard.is_valid(value))
        self.assertTrue(guard.is_valid({'usage': {'input_tokens': 10, 'output_tokens': 8}}))

    def test_profile_fixture(self):
        guard = Draft202012Validator(by_id[BASE + 'ephemeral-profile-guard.v1.json'], registry=registry)
        vector = json.loads((ROOT / 'docs/contracts/ephemeral-secret-ingress-vectors.json').read_text())
        obj = copy.deepcopy(vector['envelope_without_mac'])
        obj['ephemeralproof']['mac'] = vector['command_mac_b64']
        self.assertTrue(guard.is_valid(obj))
        for mutate in ('inline', 'ref_extra', 'bad_mac', 'misplaced'):
            bad = copy.deepcopy(obj)
            if mutate == 'inline': bad['data']['scope']['parameters']['password'] = 'fixture'
            if mutate == 'ref_extra': bad['data']['secret_ref']['extra'] = 'fixture'
            if mutate == 'bad_mac': bad['ephemeralproof']['mac'] = 'A' * 42 + 'B'
            if mutate == 'misplaced': bad['secret_handle'] = 'fixture'
            self.assertFalse(guard.is_valid(bad), mutate)

    def test_registered_command_full_schema(self):
        schema = by_id['https://33god.dev/schemas/bloodbank/project/device.enroll.json']
        validator = Draft202012Validator(schema, registry=registry)
        command = json.loads((ROOT / 'services/agent-hooks/tests/fixtures/project.device.enroll.command.ios.json').read_text())
        self.assertTrue(validator.is_valid(command))
        bad = copy.deepcopy(command)
        bad['data']['password'] = 'fixture-only'
        self.assertFalse(validator.is_valid(bad))

    def test_device_enrollment_remains_closed(self):
        schema = by_id['https://33god.dev/schemas/bloodbank/project/device.enroll.json']
        validator = Draft202012Validator({'$ref': schema['$id'] + '#/$defs/command_data'}, registry=registry)
        data = {'platform': 'ios', 'device_name': 'fixture', 'requested_by': 'fixture'}
        self.assertTrue(validator.is_valid(data))
        self.assertFalse(validator.is_valid({**data, 'secret_ref': {}}))

    def test_schema_definitions_and_safe_token(self):
        schema = {'$defs': {'nested': {'properties': {'password': {'type': 'string'}}}}}
        self.assertTrue(list(g.properties(schema)))
        self.assertFalse(list(g.properties({'properties': {'input_tokens': {'type': 'integer'}}})))

    def test_topology(self):
        manifest = json.loads((ROOT / 'compose/nats/streams.json').read_text())
        g.topology(manifest)
        for subject in ('>', 'bloodbank.>', 'bloodbank.*.*.*.*.*', 'bloodbank.ephemeral.*.*.*.submit', '_INBOX.*.>', 'private.>'):
            bad = copy.deepcopy(manifest)
            bad['streams'][0]['subjects'].append(subject)
            with self.assertRaises(ValueError, msg=subject): g.topology(bad, ['private'])
        self.assertFalse(g.overlaps('a.>', 'a'))
        self.assertFalse(g.overlaps('a.*', 'a.b.c'))
        self.assertTrue(g.overlaps('a.*.>', 'a.b.c'))
        bad = copy.deepcopy(manifest)
        bad['streams'][-1]['subjects'].remove('bloodbank.rpy.>')
        with self.assertRaises(ValueError): g.topology(bad)


if __name__ == '__main__':
    unittest.main()
