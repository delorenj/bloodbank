"""Tests run Linux memory changes only in disposable child processes."""
import os
from pathlib import Path
import subprocess
import sys
import unittest


class MemoryTest(unittest.TestCase):
    def run_code(self, code):
        return subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent,
                              env=os.environ.copy(), capture_output=True, text=True, timeout=10)

    def test_mlock_failure_is_closed(self):
        result = self.run_code("import resource; resource.setrlimit(resource.RLIMIT_MEMLOCK,(0,0)); import memory; memory.protect()")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("memory protection unavailable", result.stderr)

    def test_success_or_real_limit_refusal(self):
        result = self.run_code("import memory; memory.protect(); print('protected')")
        if result.returncode == 0:
            self.assertEqual(result.stdout.strip(), "protected")
        else:
            self.assertIn("memory protection unavailable", result.stderr)


if __name__ == "__main__":
    unittest.main()
