import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import catalog


class CatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files, cls.manifest = catalog.expected()
        cls.gib = [row for row in cls.manifest['rows'] if row['source'] == 'gib']
        common = Path(subprocess.check_output(['git', '-C', str(catalog.ROOT), 'rev-parse', '--git-common-dir'], text=True).strip()).resolve()
        config = json.loads((catalog.HERE / 'inventories.json').read_text())['inventories'][0]
        cls.external = Path(os.environ.get(config['path_env'], str((common.parent / config['default_path']).resolve())))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='bb73-test-')
        self.addCleanup(self.tmp.cleanup)
        self.site = Path(self.tmp.name) / 'site'
        catalog.generate(self.site, self.files)

    def check(self):
        with contextlib.redirect_stdout(io.StringIO()):
            catalog.check(self.site, self.files, self.manifest)

    def test_exact_input_pairs_and_all_refs(self):
        inventory = json.loads((self.external / 'server/schemas/gib/catalog.json').read_text())
        rows = inventory['types']
        actual = {(r['kind'], r['type']) for r in self.gib}
        self.assertEqual(actual, {(r['kind'], r['type']) for r in rows})
        self.assertEqual(len(actual), len(rows))
        for expected in rows:
            actual_row = next(r for r in self.gib if r['type'] == expected['type'] and r['kind'] == expected['kind'])
            self.assertEqual(actual_row['schemarefs'], sorted(expected['schemarefs']))
            self.assertEqual((self.site / actual_row['schema']).read_bytes(),
                             (self.external / 'server' / expected['schema']).read_bytes())
        bloodbank = {r['type'] for r in self.manifest['rows'] if r['source'] == 'bloodbank'}
        inputs = {json.loads(p.read_bytes())['properties']['type']['const']
                  for p in (catalog.ROOT / 'schemas/bloodbank').rglob('*.json')}
        self.assertEqual(bloodbank, inputs)
        self.check()

    def test_repeat_is_byte_identical(self):
        before = {p: (self.site / p).read_bytes() for p in catalog.actual_files(self.site)}
        second, meta = catalog.expected()
        self.assertEqual(meta['revision'], self.manifest['revision'])
        catalog.generate(self.site, second)
        after = {p: (self.site / p).read_bytes() for p in catalog.actual_files(self.site)}
        self.assertEqual(before, after)
        self.check()

    def test_missing_pair_rejected(self):
        (self.site / self.gib[0]['page']).unlink()
        with self.assertRaisesRegex(ValueError, 'missing='):
            self.check()

    def test_removed_revision_rejected(self):
        row = next(r for r in self.gib if len(r['schemarefs']) > 1)
        p = self.site / row['page']
        p.write_text(p.read_text().replace(row['schemarefs'][1], 'removed'))
        with self.assertRaisesRegex(ValueError, 'artifact content mismatch'):
            self.check()

    def test_missing_schema_and_dependency_rejected(self):
        row = self.gib[0]
        (self.site / row['schema']).unlink()
        with self.assertRaisesRegex(ValueError, 'missing='):
            self.check()
        catalog.generate(self.site, self.files)
        prefix = '/'.join(Path(row['schema']).parts[:4]) + '/'
        dependency = next(p for p in self.files if p.startswith(prefix) and p != row['schema'])
        (self.site / dependency).write_text('{}')
        with self.assertRaisesRegex(ValueError, 'content mismatch'):
            self.check()

    def test_unversioned_command_is_not_assigned_schemaref(self):
        row = next(r for r in self.gib if r['kind'] == 'command' and not r['schemarefs'])
        page = (self.site / row['page']).read_text()
        self.assertIn('No schema reference declared', page)
        self.assertNotIn(row['type'] + '.v1', page)
        self.assertTrue((self.site / row['schema']).is_file())

    def test_foreign_output_is_not_overwritten(self):
        (self.site / 'foreign.txt').write_text('keep')
        with self.assertRaisesRegex(ValueError, 'unowned'):
            catalog.generate(self.site, self.files)
        self.assertEqual((self.site / 'foreign.txt').read_text(), 'keep')

    def test_rendered_tamper_is_rejected(self):
        dist = self.site / 'dist'
        (dist / catalog.MANIFEST).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.site / catalog.MANIFEST, dist / catalog.MANIFEST)
        for row in self.manifest['rows']:
            collection = 'events' if row['kind'] == 'event' else 'commands'
            page = dist / 'docs' / collection / row['type'] / '0.0.0/index.html'
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text(' '.join(row['schemarefs']))
        for rel in self.manifest['files']:
            if rel.startswith('public/contracts/'):
                path = dist / Path(rel).relative_to('public')
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.site / rel, path)
        with contextlib.redirect_stdout(io.StringIO()):
            catalog.check_rendered(self.site, self.manifest)
        row = next(r for r in self.gib if r['schemarefs'])
        page = dist / 'docs' / ('events' if row['kind'] == 'event' else 'commands') / row['type'] / '0.0.0/index.html'
        page.write_text('missing')
        with self.assertRaisesRegex(ValueError, 'rendered schema revision missing'):
            catalog.check_rendered(self.site, self.manifest)
        page.unlink()
        with self.assertRaisesRegex(ValueError, 'rendered page missing'):
            catalog.check_rendered(self.site, self.manifest)
        page.write_text(' '.join(row['schemarefs']))
        (dist / Path(row['schema']).relative_to('public')).unlink()
        with self.assertRaisesRegex(ValueError, 'rendered schema missing'):
            catalog.check_rendered(self.site, self.manifest)

    def test_missing_inventory_fails(self):
        with mock.patch.dict(os.environ, {'GIB_REPO': self.tmp.name}):
            with self.assertRaisesRegex(ValueError, 'missing or unsafe input'):
                catalog.expected()

    def test_dirty_external_input_is_hashed_and_not_modified(self):
        fake = Path(self.tmp.name) / 'external'
        shutil.copytree(self.external / 'server/schemas/gib', fake / 'server/schemas/gib')
        def git(*args):
            subprocess.run(['git', '-C', str(fake), *args], check=True, capture_output=True)
        git('init', '-q')
        git('add', 'server/schemas')
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture')
        path = fake / 'server/schemas/gib/catalog.json'
        path.write_bytes(path.read_bytes() + b'\n')
        changed = path.read_bytes()
        with mock.patch.dict(os.environ, {'GIB_REPO': str(fake)}):
            _, manifest = catalog.expected()
        self.assertEqual(manifest['sources']['gib']['files']['inventory:server/schemas/gib/catalog.json'], catalog.digest(changed))
        self.assertEqual(path.read_bytes(), changed)
        self.assertNotEqual(manifest['revision'], self.manifest['revision'])


if __name__ == '__main__':
    unittest.main()
