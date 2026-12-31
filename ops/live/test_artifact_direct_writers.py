"""Exercise the actual inventory entrypoint against isolated tracked Git fixtures."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLI = HERE / 'artifact-writer-inventory.py'


class DirectWriters(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.repo = self.home / 'code/33GOD/bloodbank'
        self.repo.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        self.registry = self.root / 'registry.json'
        self.registry.write_text(json.dumps({'roots': [], 'skip_dirs': [], 'skip_paths': [], 'scan_extensions': [], 'patterns': [], 'entries': []}))
        self.doc = self.root / 'exceptions.md'
        self.write_doc()

    def write_doc(self, bucket='projects', writer='33GOD/bloodbank/allowed.sh'):
        self.doc.write_text(f'''# Direct writers
## Allowed
| Writer | Bucket | Owner | Why | Until |
|---|---|---|---|---|
| `{writer}` | `{bucket}` | owner | reason | permanent |
## Still to move through the door
| Writer | Owner | What it writes |
|---|---|---|
| `elsewhere/report.py` | owner | reports |
## Not artifacts
''')

    def tracked(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        subprocess.run(['git', '-C', str(self.repo), 'add', '--', path], check=True)

    def cli(self):
        return subprocess.run(['python3', str(CLI), '--repo', str(self.repo), '--exceptions', str(self.doc),
                               '--home', str(self.home), '--registry', str(self.registry), '--no-crontab', '--json'],
                              text=True, capture_output=True)

    def test_mc_operations_buckets_and_unknown_alias(self):
        for bucket in ('projects', 'share', 'artifact-private', 'video', 'daily-reports'):
            for op, cmd in [('mc cp', f'mc cp source strange-new-alias/{bucket}/out'),
                            ('mc mirror', f'mc mirror source strange-new-alias/{bucket}/out'),
                            ('mc pipe', f'mc pipe strange-new-alias/{bucket}/out')]:
                with self.subTest(bucket=bucket, op=op):
                    self.tracked('rogue.sh', cmd + '\n')
                    result = self.cli()
                    self.assertEqual(result.returncode, 1, result.stderr)
                    hit = json.loads(result.stdout)['direct_writers'][0]
                    self.assertEqual((hit['path'], hit['operation'], hit['bucket']), ('33GOD/bloodbank/rogue.sh', op, bucket))
                    self.assertNotIn('strange-new-alias', result.stdout)

    def test_python_and_aws_operations(self):
        for op, code in [('put_object', 'c.put_object(Bucket="share", Key="x")'),
                         ('upload_file', 'c.upload_file("x", "video", "key")'),
                         ('copy_object', 'c.copy_object(Bucket="projects", Key="x")')]:
            with self.subTest(op=op):
                self.tracked('rogue.py', code + '\n')
                result = self.cli()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(json.loads(result.stdout)['direct_writers'][0]['operation'], op)
        self.tracked('rogue.py', 'pass\n')
        self.tracked('rogue.sh', 'aws s3api put-object --bucket daily-reports --key x\n')
        result = self.cli()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)['direct_writers'][0]['operation'], 'aws s3api put-object')

    def test_documented_exception_only_and_unrelated_bucket(self):
        self.tracked('allowed.sh', 'mc cp source alias/projects/x\n')
        self.tracked('other.sh', 'mc cp source alias/backups/x\n')
        self.assertEqual(self.cli().returncode, 0)
        self.tracked('allowed.sh', 'mc cp source alias/share/x\n')
        self.assertEqual(self.cli().returncode, 1)
        self.write_doc('share')
        self.assertEqual(self.cli().returncode, 0)

    def test_invalid_or_missing_exceptions_fail_closed(self):
        self.doc.unlink()
        result = self.cli()
        self.assertEqual(result.returncode, 2)
        self.assertIn('exceptions', result.stderr)
        self.doc.write_text('# empty\n')
        self.assertEqual(self.cli().returncode, 2)
        self.write_doc()
        self.doc.write_text(self.doc.read_text().replace('| `projects` |', '| anything |'))
        self.assertEqual(self.cli().returncode, 2)

    def test_command_boundaries_options_and_real_forms(self):
        cases = [
            ('rogue.sh', 'mc cp input freshalias/projects/output && printf done\n', 'mc cp'),
            ('rogue.sh', 'mc cp input freshalias/projects/output; printf done\n', 'mc cp'),
            ('rogue.sh', 'mc cp input freshalias/projects/output || printf done\n', 'mc cp'),
            ('rogue.sh', 'mc cp input freshalias/projects/output --attr Content-Type=text/html\n', 'mc cp'),
            ('rogue.sh', 'aws s3 cp input s3://projects/output --content-type text/html\n', 'aws s3 cp'),
            ('rogue.sh', 'curl -X PUT --upload-file input https://s3.example/projects/output\n', 'curl PUT'),
            ('rogue.sh', 'KEY="${SHIP_BOARD_MC_ALIAS:-ship-board}/projects/33god/id/g33-ship-board"\nmc cp input "$KEY/index.html" --attr Cache-Control=no-cache\n', 'mc cp'),
            ('rogue.py', 'import subprocess\nsubprocess.run(["mc", "cp", "input", "freshalias/projects/output"])\n', 'mc cp'),
            ('rogue.py', 'prefix = "freshalias/" + "projects"\ntarget = f"{prefix}/output"\nsubprocess.run(("mc", "cp", "input", target))\n', 'mc cp'),
            ('rogue.py', 's3.Bucket("projects").put_object(Key="x", Body=b"x")\n', 'put_object'),
        ]
        for path, source, operation in cases:
            with self.subTest(source=source):
                self.tracked(path, source)
                result = self.cli()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(operation, [h['operation'] for h in json.loads(result.stdout)['direct_writers']])
                subprocess.run(['git', '-C', str(self.repo), 'rm', '-fq', '--', path], check=True)

    def test_cross_repo_identity_and_authoritative_daily_exception(self):
        self.registry.write_text(json.dumps({'roots': ['code'], 'skip_dirs': ['.git', '.worktrees'],
                                             'skip_paths': [], 'scan_extensions': [], 'patterns': [], 'entries': []}))
        self.doc.write_text('''# Direct writers
## Allowed
| Writer | Bucket | Owner | Why | Until |
|---|---|---|---|---|
| `33GOD/bloodbank/services/artifact-service/*` | `projects` | bloodbank | door | permanent |
## Still to move through the door
| Writer | Owner | What it writes |
|---|---|---|
| `33GOD/candybar/src/candybar/steward/reports.py` | Candybar | reports |
''')
        outsider = self.home / 'code/elsewhere/outsider'
        outsider.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(outsider)], check=True)
        rogue = outsider / 'services/artifact-service/rogue.sh'
        rogue.parent.mkdir(parents=True)
        rogue.write_text('mc cp input alias/projects/out\n')
        subprocess.run(['git', '-C', str(outsider), 'add', '--', str(rogue)], check=True)
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)['direct_writers'][0]['path'], 'elsewhere/outsider/services/artifact-service/rogue.sh')
        subprocess.run(['git', '-C', str(outsider), 'rm', '-fq', '--', str(rogue)], check=True)
        daily = self.home / 'code/33GOD/candybar'
        daily.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(daily)], check=True)
        report = daily / 'src/candybar/steward/reports.py'
        report.parent.mkdir(parents=True)
        report.write_text('s3.put_object(Bucket="daily-reports", Key="x")\n')
        subprocess.run(['git', '-C', str(daily), 'add', '--', str(report)], check=True)
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    @unittest.skipUnless((Path.home() / 'code/33GOD/artifacts/docs/exceptions.md').is_file(), 'authoritative document not installed')
    def test_actual_document_daily_and_ship_scope(self):
        self.doc.write_text((Path.home() / 'code/33GOD/artifacts/docs/exceptions.md').read_text())
        daily = self.home / 'code/33GOD/candybar'
        daily.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(daily)], check=True)
        self.repo = daily
        self.tracked('src/candybar/steward/reports.py', 's3.put_object(Bucket="daily-reports", Key="x")\n')
        self.assertEqual(self.cli().returncode, 0)
        ship = self.home / 'code/33GOD/33god-platform'
        ship.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(ship)], check=True)
        self.repo = ship
        self.tracked('aperture/scripts/update-ship-board.sh', 'mc cp input alias/projects/other/out\n')
        self.assertEqual(self.cli().returncode, 1)

    def test_selected_worktree_uses_real_git_identity(self):
        self.registry.write_text(json.dumps({'roots': ['code'], 'skip_dirs': ['.git', '.worktrees'],
                                             'skip_paths': [], 'scan_extensions': [], 'patterns': [], 'entries': []}))
        self.write_doc(writer='33GOD/bloodbank/services/artifact-service/*')
        self.tracked('services/artifact-service/allowed.sh', 'mc cp input alias/projects/out\n')
        tree = subprocess.check_output(['git', '-C', str(self.repo), 'write-tree'], text=True).strip()
        env = dict(os.environ, GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
                   GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')
        commit = subprocess.check_output(['git', '-C', str(self.repo), 'commit-tree', tree, '-m', 'fixture'], env=env, text=True).strip()
        subprocess.run(['git', '-C', str(self.repo), 'update-ref', 'HEAD', commit], check=True)
        worktree = self.repo / '.worktrees' / 'candidate'
        subprocess.run(['git', '-C', str(self.repo), 'worktree', 'add', '-qb', 'candidate', str(worktree)], check=True)
        self.repo = worktree
        self.assertEqual(self.cli().returncode, 0)
        outsider = self.home / 'code/other/repo'
        outsider.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(outsider)], check=True)
        self.repo = outsider
        self.tracked('services/artifact-service/rogue.sh', 'mc cp input alias/projects/out\n')
        result = self.cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn('other/repo/services/artifact-service/rogue.sh', result.stdout)

    def test_unavailable_repo_fails_without_hiding_other_writers(self):
        self.registry.write_text(json.dumps({'roots': ['code'], 'skip_dirs': ['.git'], 'skip_paths': [],
                                             'scan_extensions': [], 'patterns': [], 'entries': []}))
        broken = self.home / 'code/broken'
        broken.mkdir(parents=True)
        (broken / '.git').write_text('gitdir: /nonexistent/location\n')
        self.tracked('rogue.sh', 'mc cp input fresh/projects/out\n')
        result = self.cli()
        self.assertEqual(result.returncode, 1)
        hits = json.loads(result.stdout)['direct_writers']
        self.assertIn('unavailable git repository', [x['operation'] for x in hits])
        self.assertIn('mc cp', [x['operation'] for x in hits])

    def test_untracked_not_scanned(self):
        (self.repo / 'untracked.sh').write_text('mc cp x alias/projects/x\n')
        self.assertEqual(self.cli().returncode, 0)


if __name__ == '__main__':
    unittest.main()
