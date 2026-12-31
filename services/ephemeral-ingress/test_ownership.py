"""Lock exclusion, inheritance and lease semantics."""
import os
import subprocess
import sys
import tempfile
import threading
import unittest

import ownership


class OwnerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = self.temp.name

    def refuse_second(self):
        with self.assertRaises(ownership.OwnershipError):
            ownership.OwnerLock(self.dir, "consumer")

    def test_competing_owner_and_inherited_child(self):
        first = ownership.OwnerLock(self.dir, "consumer")
        self.refuse_second()
        child = first.spawn([sys.executable, "-c", "import sys; sys.stdin.read(1)"], stdin=subprocess.PIPE)
        try:
            self.assertTrue(first.release())
            self.refuse_second()
            child.communicate(b"x", timeout=5)
            second = ownership.OwnerLock(self.dir, "consumer")
            second.release()
        finally:
            child.kill()
            child.wait()

    def test_concurrent_starts_yield_one_owner(self):
        barrier, won = threading.Barrier(12), []

        def start():
            barrier.wait()
            try:
                won.append(ownership.OwnerLock(self.dir, "consumer"))
            except ownership.OwnershipError:
                pass
        threads = [threading.Thread(target=start) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(won), 1)
        won[0].release()

    def test_adopts_an_inherited_lock_but_not_a_foreign_descriptor(self):
        first = ownership.OwnerLock(self.dir, "consumer")
        second = ownership.OwnerLock(self.dir, "consumer", inherited_fd=os.dup(first.fd))
        self.assertTrue(second.valid())
        fresh = os.open(os.path.join(self.dir, "consumer.lock"), os.O_RDWR)
        with self.assertRaises(ownership.OwnershipError):
            ownership.OwnerLock(self.dir, "consumer", inherited_fd=fresh)
        other = ownership.OwnerLock(self.dir, "other")
        with self.assertRaises(ownership.OwnershipError):
            ownership.OwnerLock(self.dir, "consumer", inherited_fd=os.dup(other.fd))
        first.release()
        self.refuse_second()
        second.release()
        other.release()

    def test_unprotected_directory_refused(self):
        os.chmod(self.dir, 0o777)
        self.refuse_second()

    def test_release_waits_for_leases_and_revocation_stops_new_ones(self):
        owner = ownership.OwnerLock(self.dir, "consumer")
        with owner.lease() as lease:
            lease.check()
            self.assertFalse(owner.release(timeout=0.05))
            with self.assertRaises(ownership.OwnershipLost):
                lease.check()
            with self.assertRaises(ownership.OwnershipLost), owner.lease():
                self.fail("lease after revocation")
            with self.assertRaises(ownership.OwnershipLost):
                owner.spawn(["true"])
            self.refuse_second()
        self.assertTrue(owner.release(timeout=1))
        ownership.OwnerLock(self.dir, "consumer").release()

    def test_replaced_lock_path_is_a_permanent_loss(self):
        owner = ownership.OwnerLock(self.dir, "consumer")
        path = os.path.join(self.dir, "consumer.lock")
        os.rename(path, path + ".moved")
        self.assertFalse(owner.valid())
        os.rename(path + ".moved", path)
        self.assertFalse(owner.valid())
        owner.release()


if __name__ == "__main__":
    unittest.main()
