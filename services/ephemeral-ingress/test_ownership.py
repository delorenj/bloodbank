"""Local flock exclusion and inherited action-child lifetime tests."""
import os
import subprocess
import sys
import tempfile
import unittest

import ownership


class OwnerTest(unittest.TestCase):
    def test_competing_owner_and_inherited_child(self):
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as directory:
            first = ownership.OwnerLock(directory, "consumer")
            child = None
            try:
                with self.assertRaises(ownership.OwnershipError):
                    ownership.OwnerLock(directory, "consumer")
                child = first.spawn([sys.executable, "-c", "import sys; sys.stdin.read(1)"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                first.close()
                with self.assertRaises(ownership.OwnershipError):
                    ownership.OwnerLock(directory, "consumer")
                child.stdin.write(b"x")
                child.stdin.flush()
                self.assertEqual(child.wait(timeout=5), 0)
                second = ownership.OwnerLock(directory, "consumer")
                second.close()
            finally:
                first.close()
                if child:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=5)
                    if child.stdin:
                        child.stdin.close()

    def test_unprotected_directory_refused(self):
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as directory:
            os.chmod(directory, 0o777)
            with self.assertRaises(ownership.OwnershipError):
                ownership.OwnerLock(directory, "consumer")


if __name__ == "__main__":
    unittest.main()
