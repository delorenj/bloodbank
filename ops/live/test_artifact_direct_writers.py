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
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        self.home = self.root / 'home'
        self.home.mkdir()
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
                    self.assertEqual((hit['path'], hit['operation'], hit['bucket']), ('rogue.sh', op, bucket))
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

    def test_untracked_not_scanned(self):
        (self.repo / 'untracked.sh').write_text('mc cp x alias/projects/x\n')
        self.assertEqual(self.cli().returncode, 0)


if __name__ == '__main__':
    unittest.main()
