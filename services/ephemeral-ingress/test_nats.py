"""Real isolated core NATS request/reply into the synthetic consumer seam."""
import asyncio
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import unittest
import uuid

import nats
import core
import journal
import nats_ingress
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
            proc = subprocess.Popen([str(executable), "-a", "127.0.0.1", "-p", str(port)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            nc = None
            c = None
            j = None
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
                c = core.Core("consumer", "instance", "host", {subject: ("caller", lambda reply: reply == inbox)}, {"key": ("caller", signing)}, j, policy)
                c.active = True
                async def submit(msg):
                    await nats_ingress.handle_submit(c, msg)
                await nc.subscribe(subject, cb=submit)
                await nc.flush()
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
                envelope = {"id": cid, "command_id": cid, "subject": "synthetic.command", "idempotency_key": cid, "data": {"scope": scope, "secret_ref": {"version": wire.VERSION, "consumer": "consumer", "instance": "instance", "host": "host", "secret_handle": response["secret_handle"]}}, "ephemeralproof": {"version": wire.VERSION, "key_id": "key"}}
                envelope["ephemeralproof"]["mac"] = wire.b64encode(wire._digest(signing, wire.COMMAND_DOMAIN, envelope))
                self.assertEqual(c.execute("synthetic.command", wire.canonical(envelope)), "success")
                self.assertEqual(policy.received, [b"synthetic-test-input"])
                await sub.unsubscribe()
            finally:
                if nc:
                    await nc.close()
                if c:
                    c.close()
                if j:
                    j.close()
                proc.terminate()
                proc.wait(timeout=5)
