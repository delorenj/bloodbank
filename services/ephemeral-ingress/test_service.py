"""The owner program: configuration, checks at start, replies and restarts, on a private TLS broker."""
import asyncio
import contextlib
import copy
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

import nats
from nats.js.api import ConsumerConfig, StorageType, StreamConfig

import contract
import journal
import ownership
import runtime
import service
import testkit
import wire
from test_nats import server_binary
from test_producer import CLI, credentials

CONSUMER = "mobile-deploy-hub-pair"  # the one ephemeral consumer that declares a staleness bound
PAIR = "https://33god.dev/schemas/bloodbank/project/device.pair.json"
SUBJECT, REPLY = "bloodbank.cmd.project.device.pair", "bloodbank.rpy.project.device.pair"
SCOPE = {"operation": "wireless_pair", "resource": {"kind": "android_adb_pairing_service", "id": "adb-FIXTURE0001-AbCdEf"},
         "parameters": {"address": "phone.fixture.invalid", "port": 37123}}
CODE = b"493817"
ENVIRONMENT = {"FIXTURE_NATS": "service-password", "FIXTURE_JOURNAL": wire.b64encode(testkit.JOURNAL_KEY), "FIXTURE_CALLER": wire.b64encode(testkit.SIGNING_KEY)}


def values(**changes):
    return {"consumer": CONSUMER, "host": "host", "state": "/nonexistent", "operations": {"wireless_pair": PAIR}, "operation_seconds": 5, "settings": {},
            "broker": {"url": "tls://127.0.0.1:1", "user": "service", "password_env": "FIXTURE_NATS", "inbox": "_INBOX.service", "ca_file": None},
            "journal": {"active": "j", "keys": {"j": "FIXTURE_JOURNAL"}},
            "callers": [{"caller": "caller", "key_id": "signer", "key_env": "FIXTURE_CALLER", "inbox": "_INBOX.caller", "user": "caller"}], **changes}


async def quiet(_error):
    pass


class Effects(testkit.Effects):
    def authorize(self, caller, scope):
        return caller == "caller" and scope == SCOPE

    def operations(self, _spawn=None):
        return [contract.Operation("wireless_pair", PAIR, lambda *a: self.authorize(*a), lambda *a: self.perform(*a))]


class Configuration(unittest.TestCase):
    def test_credentials_leave_the_environment(self):
        environ = dict(ENVIRONMENT, OTHER="kept")
        found = service.Settings(values(), environ)
        self.assertEqual(environ, {"OTHER": "kept"})
        self.assertEqual((found.password, found.callers[0]["key"]), ("service-password", testkit.SIGNING_KEY))

    def test_refusals_quote_nothing(self):
        broker, caller = values()["broker"], values()["callers"][0]
        for name, changes in {
            "an unknown field": {"extra": 1},
            "a broker without TLS": {"broker": {**broker, "url": "nats://127.0.0.1:1"}},
            "a wildcard inbox": {"broker": {**broker, "inbox": "_INBOX.>"}},
            "a shared inbox": {"callers": [{**caller, "inbox": "_INBOX.service"}]},
            "an inbox inside another": {"callers": [{**caller, "inbox": "_INBOX.service.caller"}]},
            "a shared login": {"callers": [{**caller, "user": "service"}]},
            "a caller key used for the journal": {"callers": [{**caller, "key_env": "FIXTURE_AGAIN"}]},
            "a missing credential": {"callers": [{**caller, "key_env": "FIXTURE_ABSENT"}]},
            "a short key": {"callers": [{**caller, "key_env": "FIXTURE_SHORT"}]},
            "no callers": {"callers": []},
            "an operation without a schema": {"operations": {"wireless_pair": None}},
            "an endless operation": {"operation_seconds": 86400},
            "a relative state directory": {"state": "state"},
        }.items():
            with self.subTest(name), self.assertRaises(service.ServiceError) as caught:
                service.Settings(values(**changes), dict(ENVIRONMENT, FIXTURE_AGAIN=ENVIRONMENT["FIXTURE_JOURNAL"], FIXTURE_SHORT="c2hvcnQ"))
            self.assertNotIn("FIXTURE", str(caught.exception))

    def test_the_bound_comes_from_the_declaration(self):
        self.assertEqual(service.staleness(CONSUMER), 300)
        for undeclared in ("consumer", "bloodbank-artifact-service"):
            with self.assertRaises(service.ServiceError):
                service.staleness(undeclared)

    def test_a_program_outside_its_service_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps(values(state=directory + "/state")))
            done = subprocess.run([sys.executable, service.__file__, str(config), "/nonexistent"], env={**os.environ, **ENVIRONMENT}, capture_output=True, text=True, timeout=30)
            self.assertEqual((done.returncode, done.stderr), (75, "ephemeral service refused: not started by the supervisor\n"))
            self.assertFalse((Path(directory) / "state").exists())


class Replies(unittest.TestCase):
    def test_every_outcome_is_a_valid_bloodbank_reply(self):
        reply = contract.Contract(Effects().operations()).reply(SUBJECT)
        command, correlation = str(uuid.uuid4()), str(uuid.uuid4())
        for outcome in contract.OUTCOMES:
            envelope = reply.envelope(command, correlation, outcome)
            self.assertEqual((envelope["causationid"], envelope["correlationid"]), (command, correlation))
            self.assertEqual(envelope["id"], reply.envelope(command, correlation, outcome)["id"])
            # A process of its own: the validator's package is also called core.
            done = subprocess.run([sys.executable, str(contract.ROOT / "cli/bb.py"), "verify-envelope", "--schema"], input=json.dumps(envelope), capture_output=True, text=True, timeout=30)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        with self.assertRaises(contract.ContractError):
            reply.envelope(command, correlation, "paired")

    def test_a_command_without_a_reply_schema_cannot_be_served(self):
        with tempfile.TemporaryDirectory() as directory:
            registered = testkit.Effects().contract(testkit.schema_tree(directory))
            with self.assertRaises(contract.ContractError):
                registered.reply(testkit.SUBJECT)


class Live(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        shared = tempfile.TemporaryDirectory()
        cls.addClassCleanup(shared.cleanup)
        cls.binary = server_binary(shared.name)
        if cls.binary is None or shutil.which("openssl") is None:
            raise unittest.SkipTest("no nats-server binary or local image, or no openssl")
        cls.cert, cls.key = f"{shared.name}/cert.pem", f"{shared.name}/key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2", "-subj", "/CN=fixture",
                        "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", cls.key, "-out", cls.cert], check=True, capture_output=True, timeout=30)

    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir, self.effects = Path(temp.name), Effects()
        await self.broker()
        self.admin = await self.administrator()
        self.js = self.admin.jetstream()
        await self.js.add_stream(config=StreamConfig(name=service.STREAM, subjects=["bloodbank.cmd.>", "bloodbank.rpy.>"], storage=StorageType.FILE))

    async def administrator(self):
        return await nats.connect(self.url, user="admin", password="admin-password", tls=ssl.create_default_context(cafile=self.cert), allow_reconnect=False, error_cb=quiet)

    async def broker(self, tls=True):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config = self.dir / f"nats-{port}.conf"
        submit = f"bloodbank.ephemeral.{CONSUMER}.*.caller.submit"  # a test cannot know the instance beforehand
        config.write_text(f"""
            listen: "127.0.0.1:{port}"
            jetstream {{ store_dir: "{self.dir}/js-{port}" }}
            {f'tls {{ cert_file: "{self.cert}", key_file: "{self.key}" }}' if tls else ''}
            authorization {{ users: [
              {{ user: admin, password: "admin-password" }}
              {{ user: service, password: "service-password", permissions: {{
                 publish: ["$JS.API.>", "$JS.ACK.>", "_INBOX.caller.>", "{REPLY}"],
                 subscribe: ["_INBOX.service.>", "{submit}"] }} }}
              {{ user: caller, password: "fixture-password", permissions: {{ publish: ["{submit}", "{SUBJECT}"], subscribe: ["_INBOX.caller.>"] }} }}
            ] }}""")
        server = subprocess.Popen([self.binary, "-c", str(config)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        for _ in range(200):
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.1):
                break
            await asyncio.sleep(0.02)
        self.url, self.server = f"tls://127.0.0.1:{port}", server
        return port

    async def asyncTearDown(self):
        with contextlib.suppress(Exception):
            await self.admin.close()

    def make(self):
        settings = service.Settings(values(state=str(self.dir / "state"), broker={**values()["broker"], "url": self.url, "ca_file": self.cert}), dict(ENVIRONMENT))
        owner = ownership.OwnerLock(self.dir, CONSUMER)
        return service.Service(settings, self.effects.operations(owner.spawn), owner=owner, fence=testkit.fence(CONSUMER))

    @contextlib.asynccontextmanager
    async def running(self):
        made, ready = self.make(), asyncio.Event()
        task = asyncio.create_task(made.run(ready.set))
        try:
            await asyncio.wait_for(asyncio.wait((task, asyncio.create_task(ready.wait())), return_when=asyncio.FIRST_COMPLETED), 20)
            if task.done():
                task.result()
            yield made, task
        finally:
            if not task.done():
                os.kill(os.getpid(), signal.SIGTERM)
                self.assertTrue(await asyncio.wait_for(task, 20))
            self.assertEqual(list((self.dir / "state/routes").iterdir()), [])

    def send(self, *extra, secret=CODE):
        clean = {key: value for key, value in os.environ.items() if not key.startswith(("BB_EPHEMERAL_", "BLOODBANK_"))}
        return subprocess.run([*CLI, "--secret-stdin", "--secret-route", str(self.dir / "state/routes/caller.json"), "--port", self.url.rsplit(":", 1)[1], "--kind", "command",
                               "--type", "bloodbank.project.device.pair", "--actor", '{"type":"service","agent_id":"fixture"}', "--data", json.dumps({"scope": SCOPE}), "--print-ids", *extra],
                              input=secret, env={**clean, **credentials(), "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, timeout=60)

    async def stored(self):
        found = []
        for number in range(1, (await self.js.stream_info(service.STREAM)).state.last_seq + 1):
            message = await self.js.get_msg(service.STREAM, number)
            found.append((message.subject, json.loads(message.data)))
        return found

    async def answers(self, count=1, timeout=15):
        deadline = time.monotonic() + timeout
        while len(found := [each for subject, each in await self.stored() if subject == REPLY]) < count:
            self.assertLess(time.monotonic(), deadline, "no reply")
            await asyncio.sleep(0.05)
        return found

    async def test_a_command_is_done_once_and_answered(self):
        correlation = str(uuid.uuid4())
        async with self.running() as (made, _):
            route = self.dir / "state/routes/caller.json"
            self.assertEqual((route.stat().st_mode & 0o777, json.loads(route.read_text())["instance"]), (0o600, made.instance))
            done = await asyncio.to_thread(self.send, "--correlation", correlation)
            self.assertEqual(done.returncode, 0, done.stderr)
            command = json.loads(done.stdout)["command_id"]
            answer, = await self.answers()
            self.assertEqual(answer["data"], {"command_id": command, "outcome": "success", "retryable": False})
            self.assertEqual((answer["correlationid"], self.effects.received), (correlation, [CODE]))
            sent, = [each for subject, each in await self.stored() if subject == SUBJECT]
            self.assertEqual(sent["ordering_key"], "android_adb_pairing_service:adb-FIXTURE0001-AbCdEf")
        for file in self.dir.rglob("*"):
            if file.is_file():
                for needle in (CODE, wire.b64encode(CODE).encode(), b"service-password" if "nats-" not in file.name else CODE):
                    self.assertNotIn(needle, file.read_bytes(), file)
        # The next owner is a new instance, and a command it finds again is answered from the journal.
        async with self.running() as (again, _):
            self.assertNotEqual(again.instance, made.instance)
            await self.js.publish(SUBJECT, wire.canonical(sent))
            for _ in range(200):
                info = await self.js.consumer_info(service.STREAM, CONSUMER)
                if (info.num_pending, info.num_ack_pending, info.delivered.consumer_seq) == (0, 0, 2):
                    break
                await asyncio.sleep(0.05)
        self.assertEqual(([each["data"]["outcome"] for each in await self.answers()], self.effects.received), (["success"], [CODE]))

    async def test_a_failure_after_the_code_was_taken_is_uncertain(self):
        def fail(scope, secret):
            raise RuntimeError("quotes " + bytes(secret).decode())
        self.effects.perform = fail
        async with self.running():
            self.assertEqual((await asyncio.to_thread(self.send)).returncode, 0)
            answer, = await self.answers()
        self.assertEqual((answer["data"]["outcome"], answer["data"]["retryable"]), ("execution_uncertain", False))

    async def test_a_command_from_an_earlier_owner_gets_a_retryable_answer(self):
        async with self.running() as (made, _):
            pass
        self.assertEqual(made.core.active, False)
        envelope = json.loads((contract.ROOT / "services/agent-hooks/tests/fixtures/project.device.pair.command.json").read_text())
        envelope["time"], envelope["data"]["scope"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), copy.deepcopy(SCOPE)
        envelope["data"]["secret_ref"].update(instance=made.instance, host="host")
        envelope["ephemeralproof"]["key_id"] = "signer"
        await self.js.publish(SUBJECT, wire.canonical(testkit.sign(envelope)))
        await self.js.publish(SUBJECT, b"{}")  # nobody to answer: acknowledged and dropped
        async with self.running():
            answer, = await self.answers()
        self.assertEqual((answer["data"]["outcome"], answer["data"]["retryable"], self.effects.received), ("secret_unavailable", True, []))
        self.assertEqual((await self.js.consumer_info(service.STREAM, CONSUMER)).num_ack_pending, 0)

    async def test_a_lost_broker_ends_the_owner(self):
        async with self.running() as (made, task):
            self.server.terminate()
            self.assertFalse(await asyncio.wait_for(task, 20))
        self.assertFalse(made.core.owner.valid())
        ownership.OwnerLock(self.dir, CONSUMER).release()

    async def refused(self, error, text):
        with self.assertRaises(error) as caught:
            async with self.running():
                pass
        self.assertIn(text, str(caught.exception))
        self.assertFalse((self.dir / "state/routes/caller.json").exists())

    async def test_a_stream_that_would_store_submissions_is_refused(self):
        await self.js.add_stream(config=StreamConfig(name="WIDE", subjects=["bloodbank.ephemeral.>"], storage=StorageType.FILE))
        await self.refused(runtime.RuntimeUnavailable, "activation failed")

    async def test_a_durable_with_other_settings_is_refused(self):
        for other in ({"filter_subject": "bloodbank.cmd.>"}, {"ack_wait": 30}, {"max_deliver": 5}):
            with self.subTest(other):
                await self.js.add_consumer(service.STREAM, ConsumerConfig(**{"durable_name": CONSUMER, "deliver_subject": "_INBOX.service.old", "filter_subject": SUBJECT, "ack_wait": 300, **other}))
                await self.refused(runtime.RuntimeUnavailable, "activation failed")
                await self.js.delete_consumer(service.STREAM, CONSUMER)

    async def test_the_login_is_never_sent_without_tls(self):
        seen = []

        async def eavesdrop(reader, writer):
            writer.write(b'INFO {"server_id":"x","version":"2.10.0","headers":true,"auth_required":true,"max_payload":1048576}\r\n')
            seen.append(await reader.read(4096))
            writer.close()
        fake = await asyncio.start_server(eavesdrop, "127.0.0.1", 0)
        self.url = f"tls://127.0.0.1:{fake.sockets[0].getsockname()[1]}"
        # nats-py 2.17 refuses such a server itself; 2.15 would have logged in.
        await self.refused(service.ServiceError, "broker")
        fake.close()
        await asyncio.sleep(0.1)
        self.assertEqual(seen, [b""])

    async def test_no_broker(self):
        self.server.terminate()
        self.server.wait()
        await self.refused(service.ServiceError, "unavailable")


if __name__ == "__main__":
    unittest.main()
