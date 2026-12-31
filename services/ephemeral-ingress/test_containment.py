"""Descendant containment against the real user service manager.

The escaped descendant double-forks, starts its own session and closes every
inherited descriptor, so neither parent death nor the lock can account for it.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

import containment
import ownership

HERE = Path(__file__).resolve().parent
UNIT = containment.unit_name("fixture")
CONTAINED = ("KillMode=mixed", "TimeoutStopSec=10", "LimitMEMLOCK=infinity")


def user_manager():
    try:
        return subprocess.run(["systemd-run", "--user", "--wait", "--quiet", "--collect", "true"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def wait_for(condition, timeout=15):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.02)


class Refusals(unittest.TestCase):
    def test_outside_the_service_is_refused(self):
        with self.assertRaises(containment.ContainmentError):
            containment.Fence("fixture")

    def test_supervisor_refuses_before_starting_anything(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "ran"
            done = subprocess.run([sys.executable, str(HERE / "supervisor.py"), "fixture", directory, "--", "touch", str(marker)], capture_output=True, text=True)
            self.assertEqual(done.returncode, 75, done.stderr)
            self.assertFalse(marker.exists())


@unittest.skipUnless(user_manager(), "no systemd user manager")
class Contained(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.addCleanup(self.quiet, "reset-failed")
        self.addCleanup(self.quiet, "stop")

    def quiet(self, verb):
        subprocess.run(["systemctl", "--user", verb, UNIT], capture_output=True)

    def start(self, mode="wait", properties=CONTAINED):
        argv = ["systemd-run", "--user", "--quiet", f"--unit={UNIT}", "--setenv=PYTHONDONTWRITEBYTECODE=1"]
        argv += [f"--property={value}" for value in properties]
        argv += [sys.executable, str(HERE / "supervisor.py"), "fixture", str(self.dir), "--", sys.executable, str(HERE / "owner_fixture.py"), str(self.dir), mode]
        subprocess.run(argv, check=True, capture_output=True)

    def show(self, name):
        return subprocess.run(["systemctl", "--user", "show", UNIT, "-p", name, "--value"], capture_output=True, text=True).stdout.strip()

    def ready(self):
        wait_for((self.dir / "ready").exists)
        return json.loads((self.dir / "ready").read_text())

    def ended(self):
        wait_for(lambda: self.show("ActiveState") in ("inactive", "failed"))
        # The escaped process rewrites this file every 20 ms while it lives.
        (self.dir / "escaped").unlink(missing_ok=True)
        time.sleep(0.2)
        self.assertFalse((self.dir / "escaped").exists(), "a descendant survived")
        ownership.OwnerLock(self.dir, "fixture").release()

    def test_owner_exit_takes_the_escaped_descendant_with_it(self):
        self.start("exit")
        self.ready()
        self.ended()
        self.assertEqual(self.show("ExecMainStatus"), "7")

    def test_killed_supervisor_takes_everything_and_a_replacement_starts(self):
        self.start()
        first = self.ready()
        self.assertFalse(first["swapless"], "nothing said so")
        with self.assertRaises(ownership.OwnershipError):
            ownership.OwnerLock(self.dir, "fixture")
        os.kill(first["supervisor"], signal.SIGKILL)
        self.ended()
        self.quiet("reset-failed")
        (self.dir / "ready").unlink()
        self.start()
        self.assertNotEqual(self.ready()["owner"], first["owner"])

    def test_killed_owner_ends_the_service(self):
        self.start(properties=(*CONTAINED, "MemorySwapMax=0"))
        ready = self.ready()
        self.assertTrue(ready["swapless"])
        os.kill(ready["owner"], signal.SIGKILL)
        self.ended()
        self.assertEqual(self.show("ExecMainStatus"), str(128 + signal.SIGKILL))

    def test_stop_lets_the_running_action_finish(self):
        self.start()
        self.ready()
        self.quiet("stop")
        self.ended()
        self.assertEqual((self.dir / "drained").read_text(), "0")
        self.assertEqual(self.show("ExecMainStatus"), "0")

    def test_service_that_would_leave_processes_behind_is_refused(self):
        for properties in (("KillMode=process",), ("KillMode=control-group",), ("KillMode=mixed", "SendSIGKILL=no"), ("KillMode=mixed", "TimeoutStopSec=infinity")):
            with self.subTest(properties):
                self.start(properties=properties)
                wait_for(lambda: self.show("ActiveState") == "failed")
                self.assertEqual(self.show("ExecMainStatus"), "75")
                self.assertFalse((self.dir / "ready").exists())
                self.quiet("reset-failed")


if __name__ == "__main__":
    unittest.main()
