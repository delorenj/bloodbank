import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import catalog


class CatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files, cls.manifest = catalog.expected()
        cls.gib = [row for row in cls.manifest['rows'] if row['source'] == 'gib']
        common = Path(subprocess.check_output(['git', '-C', str(catalog.ROOT), 'rev-parse', '--path-format=absolute', '--git-common-dir'], text=True).strip())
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
            href = '/' + Path(row['schema']).relative_to('public').as_posix()
            page.write_text(' '.join(row['schemarefs']) + f'<a href="{href}">Download schema</a>')
        for rel in self.manifest['files']:
            if rel.startswith('public/contracts/'):
                path = dist / Path(rel).relative_to('public')
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.site / rel, path)
        with contextlib.redirect_stdout(io.StringIO()):
            catalog.check_rendered(self.site, self.manifest)
        row = next(r for r in self.gib if r['schemarefs'])
        page = dist / 'docs' / ('events' if row['kind'] == 'event' else 'commands') / row['type'] / '0.0.0/index.html'
        page.write_text(' '.join(row['schemarefs']))
        with self.assertRaisesRegex(ValueError, 'rendered schema download link missing or incorrect'):
            catalog.check_rendered(self.site, self.manifest)
        page.write_text('missing')
        with self.assertRaisesRegex(ValueError, 'rendered schema revision missing'):
            catalog.check_rendered(self.site, self.manifest)
        page.unlink()
        with self.assertRaisesRegex(ValueError, 'rendered page missing'):
            catalog.check_rendered(self.site, self.manifest)
        href = '/' + Path(row['schema']).relative_to('public').as_posix()
        page.write_text(' '.join(row['schemarefs']) + f'<a href="{href}">Download schema</a>')
        (dist / Path(row['schema']).relative_to('public')).unlink()
        with self.assertRaisesRegex(ValueError, 'rendered schema missing'):
            catalog.check_rendered(self.site, self.manifest)

    def test_rendered_download_href_cli_on_private_build(self):
        source_dist = catalog.SITE / 'dist'
        if not (source_dist / catalog.MANIFEST).is_file():
            self.skipTest('requires an existing real EventCatalog build at compose/eventcatalog/site/dist')
        dist = self.site / 'dist'
        shutil.copytree(source_dist, dist)
        # The build predates edits to the generator; use the current generated manifest
        # while retaining the real rendered pages and schemas from that private copy.
        shutil.copyfile(self.site / catalog.MANIFEST, dist / catalog.MANIFEST)
        row = next(r for r in self.gib if r['schemarefs'])
        collection = 'events' if row['kind'] == 'event' else 'commands'
        page = dist / 'docs' / collection / row['type'] / '0.0.0/index.html'
        original = page.read_text()
        href = '/' + Path(row['schema']).relative_to('public').as_posix()
        anchor = f'<a href="{href}">Download schema</a>'
        self.assertIn(anchor, original)
        cli = [sys.executable, str(catalog.HERE / 'catalog.py'), 'check-rendered', '--site', str(self.site)]
        result = subprocess.run(cli, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for replacement in (f'<a href="/missing-schema.json">Download schema</a>',
                            '<a>Download schema</a>', 'Download schema'):
            with self.subTest(replacement=replacement):
                page.write_text(original.replace(anchor, replacement, 1))
                result = subprocess.run(cli, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('rendered schema download link missing or incorrect', result.stderr)
        page.write_text(original)

    def test_default_external_path_in_normal_checkout_from_other_cwd(self):
        workspace = Path(self.tmp.name) / 'workspace'
        root = workspace / '33GOD/bloodbank'
        external = workspace / 'green-in-between'
        root.mkdir(parents=True)
        shutil.copytree(catalog.ROOT / 'schemas', root / 'schemas')
        shutil.copytree(catalog.HERE, root / 'compose/eventcatalog',
                        ignore=shutil.ignore_patterns('site', '__pycache__', 'node_modules'))
        shutil.copytree(self.external / 'server/schemas/gib', external / 'server/schemas/gib')
        for repo in (root, external):
            subprocess.run(['git', '-C', str(repo), 'init', '-q'], check=True)
            subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Test',
                            '-c', 'user.email=test@example.invalid', 'commit',
                            '--allow-empty', '-qm', 'fixture'], check=True)
        env = os.environ.copy()
        env.pop('GIB_REPO', None)
        result = subprocess.run([sys.executable, str(root / 'compose/eventcatalog/catalog.py'),
                                 'generate', '--site', str(root / 'output')],
                                cwd=self.tmp.name, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((root / 'output' / catalog.MANIFEST).read_text())
        self.assertEqual(manifest['sources']['gib']['revision'], catalog.git_revision(external))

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
