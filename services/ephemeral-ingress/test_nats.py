"""The live consumer path over a real, isolated NATS server with JetStream."""
import asyncio
import contextlib
import logging
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest

import nats
from nats.js.api import ConsumerConfig, StorageType, StreamConfig

import core
import journal
import ownership
import runtime
import testkit
import wire

ROUTE = "bloodbank.ephemeral.consumer.{}.caller.submit"
INBOX = "_INBOX.fixture.caller"
IMAGE = "nats:2.10-alpine"


def server_binary(directory):
    """BB_NATS_SERVER, one on PATH, or the one in an already pulled image."""
    found = os.environ.get("BB_NATS_SERVER") or shutil.which("nats-server")
    if found:
        return found
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        made = subprocess.run(["docker", "create", "--pull=never", IMAGE], capture_output=True, text=True, timeout=30, check=True).stdout.strip()
        try:
            target = Path(directory) / "nats-server"
            subprocess.run(["docker", "cp", "-L", f"{made}:/usr/local/bin/nats-server", str(target)], capture_output=True, timeout=30, check=True)
            return str(target)
        finally:
            subprocess.run(["docker", "rm", made], capture_output=True, timeout=30)
    return None


class RealNats(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.shared = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.shared.cleanup)
        cls.binary = server_binary(cls.shared.name)
        if cls.binary is None:
            raise unittest.SkipTest("no nats-server binary or local image")
        cls.schemas = testkit.schema_tree(cls.shared.name)

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.server = subprocess.Popen([self.binary, "-js", "-sd", self.temp.name, "-a", "127.0.0.1", "-p", str(port)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.server.wait)
        self.addCleanup(self.server.terminate)
        for _ in range(200):
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.1):
                break
            await asyncio.sleep(0.02)
        self.nc = await nats.connect(f"nats://127.0.0.1:{port}", max_reconnect_attempts=0)
        self.js = self.nc.jetstream()
        await self.js.add_stream(config=StreamConfig(name="SYNTHETIC", subjects=["bloodbank.cmd.>", "bloodbank.rpy.>"], storage=StorageType.FILE))
        self.effects, self.outcomes, self.apps, self.instances = testkit.Effects(), asyncio.Queue(), [], 0
        self.responses = asyncio.Queue()

        async def receive(message):
            self.responses.put_nowait(wire.parse_wire(message.data))
        await self.nc.subscribe(INBOX, cb=receive)

    async def asyncTearDown(self):
        for app in self.apps:
            await app.stop()
            app.core.journal.close()
        await self.nc.close()

    async def start(self):
        self.instances += 1
        instance = f"instance{self.instances}"
        j = journal.Journal(Path(self.temp.name) / "journal.db", "consumer", {"j": testkit.JOURNAL_KEY}, "j")
        c = core.Core("consumer", instance, "host", {ROUTE.format(instance): ("caller", lambda reply: reply == INBOX)}, {"signer": ("caller", testkit.SIGNING_KEY)}, j, self.effects.contract(self.schemas), owner=ownership.OwnerLock(self.temp.name, "consumer"), fence=testkit.fence(), max_age_seconds=60)

        async def executor(callback):
            return await self.js.subscribe(testkit.SUBJECT, durable="synthetic", stream="SYNTHETIC", cb=callback, manual_ack=True, config=ConsumerConfig(ack_wait=1))

        async def publish(command_id, _correlation_id, outcome):
            self.outcomes.put_nowait((command_id, outcome))
        app = runtime.Runtime(c, self.nc, executor, publish, [lambda: True])
        await app.start()
        self.apps.append(app)
        return app

    async def submit(self, instance, secret=testkit.SECRET):
        cid, payload = testkit.request(instance=instance, secret=secret)
        await self.nc.publish(ROUTE.format(instance), bytes(payload), reply=INBOX)
        response = await asyncio.wait_for(self.responses.get(), 5)
        self.assertEqual((response["status"], response["command_id"]), ("ok", cid))
        return cid, response["secret_handle"]

    async def send(self, command):
        await self.js.publish(testkit.SUBJECT, wire.canonical(command))

    async def outcome(self):
        return await asyncio.wait_for(self.outcomes.get(), 10)

    async def unacknowledged(self):
        info = await self.js.consumer_info("SYNTHETIC", "synthetic")
        return info.num_ack_pending + info.num_pending

    async def test_submit_execute_duplicate_and_no_exposure(self):
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage())
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            await self.start()
            secret = b"sentinel-7f3a-secret"
            cid, handle = await self.submit("instance1", secret)
            command = testkit.command(cid, handle)
            command["data"]["secret_ref"]["instance"] = "instance1"
            command = testkit.sign(command)
            await self.send(command)
            await self.send(command)
            self.assertEqual([await self.outcome(), await self.outcome()], [(cid, "success")] * 2)
            self.assertEqual(self.effects.received, [secret])
        finally:
            root.removeHandler(handler)
            root.setLevel(level)
        logged = "".join(records)
        for needle in (secret.decode(), wire.b64encode(secret), handle):
            self.assertNotIn(needle, logged)
        # Broker storage and journal: the handle travels in the command, by
        # design; the secret must be in neither.
        for file in Path(self.temp.name).rglob("*"):
            if file.is_file():
                content = file.read_bytes()
                self.assertNotIn(secret, content)
                self.assertNotIn(wire.b64encode(secret).encode(), content)
                if file.name.startswith("journal.db"):
                    self.assertNotIn(handle.encode(), content)

    async def test_unsubscribing_during_an_action_still_finishes_and_acknowledges(self):
        import threading
        entered, finish = threading.Event(), threading.Event()
        self.effects.perform = lambda scope, secret: (entered.set(), finish.wait(5))
        app = await self.start()
        cid, handle = await self.submit("instance1")
        await self.send(testkit.command(cid, handle, instance="instance1"))
        self.assertTrue(await asyncio.to_thread(entered.wait, 5))
        stopping = asyncio.create_task(app.stop())
        await asyncio.sleep(0.2)
        self.assertFalse(stopping.done())
        finish.set()
        await stopping
        self.assertEqual(await self.outcome(), (cid, "success"))
        await self.nc.flush()
        self.assertEqual(await self.unacknowledged(), 0)

    async def test_nonowner_leaves_the_delivery_for_the_owner(self):
        app = await self.start()
        cid, handle = await self.submit("instance1")
        # A process that never became the owner receives the message first.
        stranger = core.Core("consumer", "stranger", "host", {}, {"signer": ("caller", testkit.SIGNING_KEY)}, app.core.journal, app.core.operations, owner=app.core.owner, fence=testkit.fence(), max_age_seconds=60)
        real = app.core
        app.core = stranger
        await self.send(testkit.command(cid, handle, instance="instance1"))
        await asyncio.sleep(0.4)
        self.assertEqual(await self.unacknowledged(), 1)
        self.assertEqual(real.journal.db.execute("SELECT count(*) FROM executions").fetchone()[0], 0)
        app.core = real
        self.assertEqual(await self.outcome(), (cid, "success"))
        stranger.close()

    async def test_replacement_answers_an_old_handle_without_acting(self):
        first = await self.start()
        cid, handle = await self.submit("instance1")
        await first.stop()
        await self.send(testkit.command(cid, handle, instance="instance1"))
        await self.start()
        self.assertEqual(await self.outcome(), (cid, "secret_unavailable"))
        await self.nc.flush()
        await asyncio.sleep(0.1)
        self.assertEqual(await self.unacknowledged(), 0)
        self.assertEqual(self.effects.received, [])


if __name__ == "__main__":
    unittest.main()
