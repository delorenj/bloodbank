"""Activation order and draining, over an in-process stand-in for the broker.

The stand-in cancels a subscription's callback task on unsubscribe, as nats-py
does.
"""
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

import core
import journal
import nats_ingress
import ownership
import runtime
import testkit
import wire


class Message:
    def __init__(self, broker, subject, data, reply=None):
        self.broker, self.subject, self.data, self.reply = broker, subject, data, reply
        self.acked = False
        self.answer = None

    async def respond(self, data):
        self.answer = wire.parse_wire(data)

    async def ack(self):
        self.broker.events.append("ack")
        self.acked = True


class Subscription:
    def __init__(self, broker, name, callback):
        self.broker, self.name, self.callback = broker, name, callback
        self.queue = asyncio.Queue()
        self.task = asyncio.create_task(self.pump())

    async def pump(self):
        while True:
            await self.callback(await self.queue.get())

    async def unsubscribe(self):
        self.broker.events.append("stop-" + self.name)
        self.task.cancel()


class Broker:
    def __init__(self):
        self.events, self.subs = [], {}

    async def flush(self):
        pass

    async def subscribe(self, subject, cb):
        self.events.append("start-" + subject)
        self.subs[subject] = Subscription(self, subject, cb)
        return self.subs[subject]

    def send(self, subject, message):
        self.subs[subject].queue.put_nowait(message)


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = tempfile.TemporaryDirectory()
        cls.schemas = testkit.schema_tree(cls.tree.name)

    @classmethod
    def tearDownClass(cls):
        cls.tree.cleanup()

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.effects, self.broker, self.published = testkit.Effects(), Broker(), []
        self.j = journal.Journal(Path(self.temp.name) / "journal.db", "consumer", {"j": testkit.JOURNAL_KEY}, "j")
        self.owner = ownership.OwnerLock(self.temp.name, "consumer")
        self.core = core.Core("consumer", "instance", "host", {"ingress": ("caller", lambda reply: reply == "inbox")}, {"signer": ("caller", testkit.SIGNING_KEY)}, self.j, self.effects.contract(self.schemas), owner=self.owner, fence=testkit.fence(), max_age_seconds=60)
        self.app = self.make()

    async def asyncTearDown(self):
        await self.app.stop()
        self.j.close()
        self.temp.cleanup()

    def make(self, checks=(lambda: True,), **kwargs):
        async def executor(callback):
            return await self.broker.subscribe("executor", callback)

        async def publish(command_id, _correlation_id, outcome):
            self.broker.events.append("publish")
            self.published.append((command_id, outcome))
        return runtime.Runtime(self.core, self.broker, executor, publish, list(checks), **kwargs)

    async def handle(self):
        cid, payload = testkit.request()
        message = Message(self.broker, "ingress", bytes(payload), "inbox")
        self.broker.send("ingress", message)
        await until(lambda: message.answer)
        self.assertEqual(message.data, b"")
        return cid, message.answer["secret_handle"]

    def deliver(self, command):
        message = Message(self.broker, testkit.SUBJECT, wire.canonical(command))
        self.broker.send("executor", message)
        return message

    async def test_order_and_outcome_before_ack(self):
        await self.app.start()
        cid, handle = await self.handle()
        message = self.deliver(testkit.command(cid, handle))
        await until(lambda: message.acked)
        await self.app.stop()
        self.assertEqual(self.broker.events, ["start-executor", "start-ingress", "publish", "ack", "stop-ingress", "stop-executor"])
        self.assertEqual(self.published, [(cid, "success")])
        ownership.OwnerLock(self.temp.name, "consumer").release()

    async def test_stop_drains_the_accepted_command_and_wipes_the_rest(self):
        entered, finish = threading.Event(), threading.Event()

        def perform(scope, secret):
            entered.set()
            finish.wait(5)
        self.effects.perform = perform
        await self.app.start()
        running = self.deliver(testkit.command(*await self.handle()))
        await self.handle()
        idle = next(iter(self.core.store.records.values()))
        await until(entered.is_set)
        stopping = asyncio.create_task(self.app.stop())
        await until(lambda: "stop-executor" in self.broker.events)
        await asyncio.sleep(0.05)
        self.assertFalse(stopping.done())
        self.assertTrue(self.core.ready())
        with self.assertRaises(ownership.OwnershipError):
            ownership.OwnerLock(self.temp.name, "consumer")
        finish.set()
        await stopping
        self.assertTrue(running.acked)
        self.assertEqual(self.published[0][1], "success")
        self.assertEqual(set(idle.secret), {0})
        ownership.OwnerLock(self.temp.name, "consumer").release()

    async def test_blocked_action_does_not_hold_up_other_commands(self):
        finish, calls = threading.Event(), []

        def perform(scope, secret):
            calls.append(1)
            if len(calls) == 1:
                finish.wait(5)
        self.effects.perform = perform
        await self.app.start()
        first = self.deliver(testkit.command(*await self.handle()))
        await until(lambda: calls)
        second = self.deliver(testkit.command(*await self.handle()))
        await until(lambda: second.acked)
        self.assertFalse(first.acked)
        finish.set()
        await until(lambda: first.acked)

    async def test_command_waiting_for_a_slot_is_left_for_redelivery(self):
        self.app = self.make(max_commands=1)
        entered, finish = threading.Event(), threading.Event()
        self.effects.perform = lambda scope, secret: (entered.set(), finish.wait(5))
        await self.app.start()
        self.deliver(testkit.command(*await self.handle()))
        await until(entered.is_set)
        waiting = self.deliver(testkit.command(*await self.handle()))
        await asyncio.sleep(0.05)
        stopping = asyncio.create_task(self.app.stop())
        await asyncio.sleep(0.05)
        finish.set()
        await stopping
        self.assertFalse(waiting.acked)
        self.assertEqual(len(self.published), 1)

    async def test_ownership_lost_during_an_action_is_never_answered(self):
        self.effects.perform = lambda scope, secret: self.owner.revoke()
        await self.app.start()
        message = self.deliver(testkit.command(*await self.handle()))
        await until(lambda: self.j.db.execute("SELECT count(*) FROM executions").fetchone()[0])
        await self.app.stop()
        self.assertFalse(message.acked)
        self.assertEqual(self.published, [])
        self.assertEqual(self.j.db.execute("SELECT outcome FROM executions").fetchall(), [(None,)])

    async def test_failed_publish_is_not_acknowledged_or_quoted(self):
        async def refuse(command_id, _correlation_id, _outcome):
            raise RuntimeError("quotes " + command_id)
        self.app.publish_outcome = refuse
        await self.app.start()
        cid, handle = await self.handle()
        with self.assertLogs("bloodbank.ephemeral") as logs:
            message = self.deliver(testkit.command(cid, handle))
            await until(lambda: logs.output)
        self.assertFalse(message.acked)
        self.assertNotIn(cid, "".join(logs.output))
        self.assertNotIn(handle, "".join(logs.output))

    async def test_activation_failure_never_subscribes_and_releases(self):
        self.app = self.make(checks=[lambda: False])
        with self.assertRaises(runtime.RuntimeUnavailable):
            await self.app.start()
        self.assertEqual(self.broker.events, [])
        self.assertFalse(self.core.active)
        ownership.OwnerLock(self.temp.name, "consumer").release()

    async def test_message_reference_cleared_even_if_response_fails(self):
        self.core.activate()
        _, payload = testkit.request()
        message = Message(self.broker, "ingress", bytes(payload), "inbox")

        async def fail(data):
            raise RuntimeError("synthetic")
        message.respond = fail
        with self.assertRaises(RuntimeError):
            await nats_ingress.handle_submit(self.core, message)
        self.assertEqual(message.data, b"")


class MemoryGate(unittest.TestCase):
    def test_memlock_zero_blocks_runtime_before_subscription(self):
        code = """import asyncio, resource, runtime
resource.setrlimit(resource.RLIMIT_MEMLOCK, (0, 0))
class Owner:
 def valid(self): return True
 def release(self): pass
class Core:
 owner=Owner(); active=admitting=False
 def close(self): pass
async def forbidden(*a): raise AssertionError('subscribed')
async def main():
 app=runtime.Runtime(Core(), object(), forbidden, forbidden, [lambda: True])
 try: await app.start()
 except runtime.RuntimeUnavailable: pass
 else: raise AssertionError('activated')
asyncio.run(main())
"""
        env = dict(os.environ, PYTHONPATH=os.path.dirname(runtime.__file__), PYTHONDONTWRITEBYTECODE="1")
        child = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(child.returncode, 0, child.stderr)


if __name__ == "__main__":
    unittest.main()
