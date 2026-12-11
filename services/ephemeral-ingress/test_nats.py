"""Real isolated core NATS request/reply into the synthetic consumer seam."""
import asyncio
import datetime as dt
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import unittest
import uuid

import nats
from nats.js.api import StreamConfig, StorageType
import command_delivery
import core
import journal
import nats_ingress
import ownership
import runtime
import wire
from test_lifecycle import Policy


class RealNats(unittest.IsolatedAsyncioTestCase):
    async def test_submit_then_execute(self):
        executable = Path(os.environ["TMPDIR"]) / "bb85-bin/nats-server"
        if not executable.is_file():
            self.skipTest("isolated nats-server not present")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as temp:
            proc = subprocess.Popen([str(executable), "-js", "-sd", temp, "-a", "127.0.0.1", "-p", str(port)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            nc = None
            c = None
            j = None
            owner = None
            app = None
            try:
                for _ in range(100):
                    try:
                        nc = await nats.connect(f"nats://127.0.0.1:{port}", connect_timeout=0.1, max_reconnect_attempts=0)
                        break
                    except Exception:
                        await asyncio.sleep(0.01)
                self.assertIsNotNone(nc)
                signing = bytes(range(32))
                j = journal.Journal(Path(temp) / "journal.db", "consumer", {"j": bytes(range(32, 64))}, "j")
                policy = Policy()
                subject = "bloodbank.ephemeral.consumer.instance.caller.submit"
                inbox = "_INBOX.fixture.caller"
                owner = ownership.OwnerLock(temp, "consumer")
                c = core.Core("consumer", "instance", "host", {subject: ("caller", lambda reply: reply == inbox)}, {"key": ("caller", signing)}, j, policy, owner=owner, max_age_seconds=60)
                js = nc.jetstream()
                await js.add_stream(config=StreamConfig(name="SYNTHETIC", subjects=["synthetic.command"], storage=StorageType.MEMORY))
                outcomes = []
                finished = asyncio.Event()
                async def executor(callback):
                    return await js.subscribe("synthetic.command", durable="synthetic", stream="SYNTHETIC", cb=callback, manual_ack=True)
                async def publish_outcome(outcome):
                    outcomes.append(outcome)
                    finished.set()
                app = runtime.Runtime(c, nc, executor, publish_outcome, [lambda: True])
                await app.start()
                response_future = asyncio.get_running_loop().create_future()
                async def receive(msg):
                    if not response_future.done():
                        response_future.set_result(msg.data)
                sub = await nc.subscribe(inbox, cb=receive)
                await nc.flush()
                cid = str(uuid.uuid4())
                scope = {"operation": "test", "resource": {"kind": "none", "id": "none"}, "parameters": {}}
                request = {"version": wire.VERSION, "command_id": cid, "consumer": "consumer", "instance": "instance", "host": "host", "scope": scope, "secret_b64": wire.b64encode(b"synthetic-test-input")}
                await nc.publish(subject, wire.canonical(request), reply=inbox)
                response = wire.parse_wire(await asyncio.wait_for(response_future, 2))
                self.assertEqual(response["status"], "ok")
                envelope = {"specversion": "1.0", "type": "synthetic.command", "source": "urn:synthetic:caller", "time": dt.datetime.now(dt.timezone.utc).isoformat(), "kind": "command", "delivery": "single_consumer", "actor": {"type": "service"}, "id": cid, "command_id": cid, "subject": "synthetic.command", "idempotency_key": cid, "data": {"scope": scope, "secret_ref": {"version": wire.VERSION, "consumer": "consumer", "instance": "instance", "host": "host", "secret_handle": response["secret_handle"]}}, "ephemeralproof": {"version": wire.VERSION, "key_id": "key"}}
                envelope["ephemeralproof"]["mac"] = wire.b64encode(wire._digest(signing, wire.COMMAND_DOMAIN, envelope))
                await js.publish("synthetic.command", wire.canonical(envelope))
                await asyncio.wait_for(finished.wait(), 2)
                self.assertEqual(outcomes, ["success"])
                self.assertEqual(policy.received, [b"synthetic-test-input"])
                await sub.unsubscribe()
            finally:
                if app:
                    await app.stop()
                if nc:
                    await nc.close()
                if c:
                    c.close()
                if j:
                    j.close()
                if owner:
                    owner.close()
                proc.terminate()
                proc.wait(timeout=5)
