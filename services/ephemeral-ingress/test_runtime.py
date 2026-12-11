"""Synthetic lifecycle tests for local supervision and activation order."""
import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import unittest

import ownership
import runtime
import supervisor


class Supervision(unittest.TestCase):
    def test_unconfirmed_previous_owner_refused(self):
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as directory:
            with self.assertRaises(ownership.OwnershipError):
                supervisor.Supervisor(directory, "consumer", previous_fenced=lambda: False)

    def test_close_waits_for_child_before_releasing_lock(self):
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as directory:
            owner = supervisor.Supervisor(directory, "consumer", previous_fenced=lambda: True)
            child = owner.spawn([sys.executable, "-c", "import sys; sys.stdin.read(1)"], stdin=subprocess.PIPE)
            thread = threading.Thread(target=owner.close)
            thread.start()
            try:
                with self.assertRaises(ownership.OwnershipError):
                    ownership.OwnerLock(directory, "consumer")
                assert child.stdin is not None
                child.stdin.write(b"x")
                child.stdin.flush()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
                second = ownership.OwnerLock(directory, "consumer")
                second.close()
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
                if child.stdin:
                    child.stdin.close()
                thread.join(timeout=5)


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_executor_before_ingress_and_shutdown_order(self):
        events = []
        class Owner:
            def valid(self): return True
        class Core:
            owner = Owner()
            routes = {"route": None}
            active = False
            def ready(self): return self.active
        class Sub:
            def __init__(self, name): self.name = name
            async def unsubscribe(self): events.append("stop-" + self.name)
        class Client:
            async def flush(self): pass
            async def subscribe(self, subject, cb):
                events.append("start-ingress")
                return Sub("ingress")
        async def executor(cb):
            events.append("start-executor")
            return Sub("executor")
        async def publish(outcome): pass
        app = runtime.Runtime(Core(), Client(), executor, publish, [lambda: True])
        await app.start()
        await app.stop()
        self.assertEqual(events, ["start-executor", "start-ingress", "stop-ingress", "stop-executor"])

    async def test_activation_failure_never_subscribes(self):
        class Owner:
            def valid(self): return True
        class Core:
            owner = Owner()
            active = False
        async def forbidden(cb):
            self.fail("subscription must not start")
        app = runtime.Runtime(Core(), object(), forbidden, forbidden, [lambda: False])
        with self.assertRaises(runtime.RuntimeUnavailable):
            await app.start()


if __name__ == "__main__":
    unittest.main()
