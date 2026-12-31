"""The generated broker beside an open one: every service test again, and what the open one gets to see."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
import uuid

import nats
import nats.errors

import broker_config
import contract
import service
import test_service
from test_service import CODE, CONSUMER, REPLY, SUBJECT, quiet, values


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Rendering(unittest.TestCase):
    def render(self, *configs):
        return broker_config.render(configs, hub="nats-leaf://hub:7422", listen="0.0.0.0:4222", tls="/tls")

    def test_each_login_gets_its_own_line_and_no_credential(self):
        caller = values()["callers"][0]
        second = {"caller": "other", "key_id": "other", "key_env": "FIXTURE_OTHER", "inbox": "_INBOX.other", "user": "other-caller"}
        text = self.render(values(callers=[caller, second]))
        for login in ("SERVICE", "CALLER", "OTHER_CALLER"):
            self.assertEqual(text.count(f"password: $BB_EPHEMERAL_LOGIN_{login},"), 1)
        self.assertIn('deny_exports: ["bloodbank.ephemeral.>", "_INBOX.caller.>", "_INBOX.other.>"]', text)
        self.assertIn(f'publish: ["bloodbank.ephemeral.{CONSUMER}.*.other.submit", "{SUBJECT}"]\n      subscribe: ["_INBOX.other.>"]', text)
        self.assertNotIn("FIXTURE", text)

    def test_the_command_line(self):
        def run(*args):
            return subprocess.run([sys.executable, "broker_config.py", *args], cwd=Path(__file__).parent, capture_output=True, text=True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(values()))
            self.assertIn("password: $BB_EPHEMERAL_LOGIN_CALLER,", run(str(path)).stdout)
            self.assertEqual(run("--logins", str(path)).stdout, "BB_EPHEMERAL_LOGIN_SERVICE\nBB_EPHEMERAL_LOGIN_CALLER\n")
            path.write_text("{")
            refused = run(str(path))
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertNotIn("Traceback", refused.stderr)

    def test_two_consumers_may_share_nothing(self):
        other = values(consumer="other", callers=[{**values()["callers"][0], "inbox": "_INBOX.c2", "user": "caller-2"}],
                       broker={**values()["broker"], "user": "service-2", "inbox": "_INBOX.s2"})
        self.assertEqual(self.render(values(), other).count("password:"), 4)
        for change in (
            {"consumer": CONSUMER},
            {"broker": {**other["broker"], "user": "service"}},
            {"broker": {**other["broker"], "user": "SERVICE"}},
            {"broker": {**other["broker"], "inbox": "_INBOX.caller"}},
            {"broker": {**other["broker"], "inbox": values()["callers"][0]["inbox"]}},  # the very same string object
            {"broker": {**other["broker"], "inbox": "_INBOX.caller.deeper"}},
        ):
            with self.subTest(change), self.assertRaises(service.ServiceError):
                self.render(values(), {**other, **change})
        with self.assertRaises(contract.ContractError):
            self.render(values(operations={"wireless_pair": "https://33god.dev/none.json"}))


class Beside(test_service.Live):
    """All of test_service.Live, with the open broker for the test itself and the generated one for everyone else."""

    async def start(self, config, name, port, **environ):
        path, log = self.dir / f"nats-{name}-{port}.conf", self.dir.parent / f"{self.dir.name}-{name}.log"
        path.write_text(config)
        self.addCleanup(log.unlink, missing_ok=True)
        with open(log, "ab") as out:
            server = subprocess.Popen([self.binary, "-c", str(path), *(["-V"] if name == "main" else [])], env={"PATH": os.environ["PATH"], **environ},
                                      stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        for _ in range(200):
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.1):
                break
            await asyncio.sleep(0.02)
        return server, log

    async def broker(self, tls=True):
        main, leaf, port = free_port(), free_port(), free_port()
        self.main, self.main_log = await self.start(f"""
            listen: "127.0.0.1:{main}"
            jetstream {{ store_dir: "{self.dir}/js-{main}" }}
            leafnodes {{ listen: "127.0.0.1:{leaf}" }}
            default_js_domain: {{ "$G": "" }}""", "main", main)
        tls = self.dir / "tls"
        tls.mkdir(exist_ok=True)
        shutil.copy(self.cert, tls / "cert.pem")
        shutil.copy(self.key, tls / "key.pem")
        config = broker_config.render([values()], hub=f"nats-leaf://127.0.0.1:{leaf}", listen=f"127.0.0.1:{port}", tls=str(tls))
        self.server, self.log = await self.start(config, "ephemeral", port, BB_EPHEMERAL_LOGIN_SERVICE="service-password", BB_EPHEMERAL_LOGIN_CALLER="fixture-password")
        self.url, self.open = f"tls://127.0.0.1:{port}", f"nats://127.0.0.1:{main}"
        for _ in range(200):
            if b"JetStream using domains" in self.log.read_bytes():
                break
            await asyncio.sleep(0.02)
        return port

    async def test_it_does_not_start_without_every_password(self):
        config = next(self.dir.glob("nats-ephemeral-*.conf"))
        both = {"BB_EPHEMERAL_LOGIN_SERVICE": "service-password", "BB_EPHEMERAL_LOGIN_CALLER": "fixture-password"}
        for environ, code in ((both, 0), ({"BB_EPHEMERAL_LOGIN_SERVICE": "service-password"}, 1)):
            result = await asyncio.to_thread(subprocess.run, [self.binary, "-t", "-c", str(config)], env=environ,
                                             stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, code, result.stderr)

    async def administrator(self):
        return await nats.connect(self.open, allow_reconnect=False, error_cb=quiet)

    async def login(self, user, password):
        client = await nats.connect(self.url, user=user, password=password, inbox_prefix=f"_INBOX.{user}", tls=ssl.create_default_context(cafile=self.cert),
                                    allow_reconnect=False, error_cb=quiet)
        self.addAsyncCleanup(client.close)
        return client

    async def test_the_open_broker_sees_only_the_command_and_the_reply(self):
        seen = []

        async def note(message):
            seen.append((message.subject, bytes(message.data)))
        await self.admin.subscribe(">", cb=note)
        await self.admin.flush()
        async with self.running() as (made, _):
            self.assertEqual((await asyncio.to_thread(self.send)).returncode, 0)
            await self.answers()
            # A submission from the open side reaches only this test's own subscription.
            with self.assertRaises(nats.errors.TimeoutError):
                await self.admin.request(f"bloodbank.ephemeral.{CONSUMER}.{made.instance}.caller.submit", b"{}", timeout=1)
        self.assertEqual(self.effects.received, [CODE])
        subjects = {subject for subject, _ in seen}
        self.assertLessEqual({SUBJECT, REPLY}, subjects)
        self.assertEqual({each for each in subjects if each.startswith("_INBOX.caller") and b"secret_handle" in dict(seen)[each]}, set())
        traced = self.main_log.read_bytes()
        self.assertIn(SUBJECT.encode(), traced)
        for needle in (CODE, service.wire.b64encode(CODE).encode()):
            self.assertNotIn(needle, b"".join(data for _, data in seen))
            self.assertNotIn(needle, traced)
            self.assertNotIn(needle, self.log.read_bytes())

    async def test_a_stream_that_would_store_submissions_is_refused(self):
        await super().test_a_stream_that_would_store_submissions_is_refused()
        # Even one made later gets nothing.
        client = await self.login("caller", "fixture-password")
        await client.publish(f"bloodbank.ephemeral.{CONSUMER}.{uuid.uuid4().hex}.caller.submit", b"{}")
        await client.flush()
        await self.admin.flush()
        self.assertEqual((await self.js.stream_info("WIDE")).state.messages, 0)

    async def test_it_stops_when_the_open_broker_goes_away(self):
        async with self.running() as (made, task):
            route = made.routes / "caller.json"
            self.assertTrue(route.exists())
            self.main.terminate()
            self.assertIs(await asyncio.wait_for(asyncio.shield(task), 15), False)
            self.assertFalse(route.exists())
            self.assertIsNone(self.server.poll())  # its own broker never went away

    async def test_a_login_can_do_only_its_own_part(self):
        for user, password in (("caller", "wrong"), ("nobody", "fixture-password"), (None, None)):
            with self.subTest(user), self.assertRaises(nats.errors.Error):
                await self.login(user, password)

        def refused(user):  # by the server's own count, which is complete once a flush returns
            return self.log.read_text().count(f' Violation - User "{user}"')
        caller = await self.login("caller", "fixture-password")
        for subject in (f"bloodbank.ephemeral.{CONSUMER}.one.other.submit", "bloodbank.ephemeral.other.one.caller.submit", REPLY, "bloodbank.evt.any", "$JS.API.STREAM.LIST", "_INBOX.caller.x"):
            await caller.publish(subject, b"{}")
        for subject in (">", "bloodbank.ephemeral.>", f"bloodbank.ephemeral.{CONSUMER}.one.caller.submit", "_INBOX.>", "_INBOX.service.>", SUBJECT):
            await caller.subscribe(subject)
        await caller.flush()
        self.assertEqual(refused("caller"), 12)
        served = await self.login("service", "service-password")
        for subject in (SUBJECT, "$JS.API.STREAM.DELETE.BLOODBANK_COMMANDS", "$JS.API.STREAM.CREATE.MINE", "$JS.API.CONSUMER.INFO.BLOODBANK_COMMANDS.other"):
            await served.publish(subject, b"{}")
        await served.subscribe("bloodbank.cmd.>")
        await served.flush()
        self.assertEqual(refused("service"), 5)



if __name__ == "__main__":
    unittest.main()
