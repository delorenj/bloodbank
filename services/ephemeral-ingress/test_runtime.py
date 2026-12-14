"""Synthetic lifecycle tests for local supervision and activation order."""
import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import unittest

import nats_ingress
import ownership
import runtime
import supervisor


class Supervision(unittest.TestCase):
    def test_memlock_zero_blocks_runtime_before_subscription(self):
        code = """import asyncio, resource, runtime
resource.setrlimit(resource.RLIMIT_MEMLOCK, (0, 0))
class Owner:
 def valid(self): return True
class Core:
 owner=Owner(); active=False
class Client: pass
async def forbidden(cb): raise AssertionError('subscribed')
async def main():
 app=runtime.Runtime(Core(), Client(), forbidden, forbidden, [lambda: True])
 try: await app.start()
 except runtime.RuntimeUnavailable: pass
 else: raise AssertionError('activated')
 assert not app.core.active
asyncio.run(main())
"""
        env = dict(os.environ, PYTHONPATH=os.path.dirname(runtime.__file__), PYTHONDONTWRITEBYTECODE="1")
        child = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(child.returncode, 0, child.stderr)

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
    async def test_message_reference_cleared_even_if_handler_raises(self):
        class Msg:
            data = b"synthetic-transport-bytes"
            subject = "route"
            reply = "reply"
        class Core:
            payload = None
            def submit(self, subject, reply, payload):
                self.payload = payload
                raise RuntimeError("synthetic")
        msg, core = Msg(), Core()
        with self.assertRaises(RuntimeError):
            await nats_ingress.handle_submit(core, msg)
        self.assertEqual(msg.data, b"")
        self.assertEqual(set(core.payload), {0})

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
