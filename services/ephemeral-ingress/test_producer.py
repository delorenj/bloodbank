"""bb-emit --secret-stdin / --secret-tty, from the prompt to the consumer."""
import asyncio
import contextlib
import copy
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import termios
import unittest
import uuid

import nats
from nats.js.api import ConsumerConfig, StorageType, StreamConfig

import contract
import core
import journal
import ownership
import runtime
import secret_producer as producer
import testkit
import wire
from test_nats import server_binary

TYPE, SUBJECT = "bloodbank.system.tool.invoke", "bloodbank.cmd.system.tool.invoke"
CLI = [sys.executable, str(contract.ROOT / "bin/bb-emit")]
INBOX, PASSWORD = "_INBOX.fixture.caller", "fixture-password"
SENTINEL = b"sentinel-41d9-secret"
HANDLE = wire.b64encode(bytes(range(32)))
PROMPT = b"Secret (not shown): "


def schema_tree(directory):
    """The real tree plus one synthetic command under a legal, unused name."""
    document = copy.deepcopy(testkit.FIXTURE)
    document["properties"]["type"]["const"] = TYPE
    document["properties"]["subject"]["const"] = SUBJECT
    root = testkit.schema_tree(directory, document)
    (root / "bloodbank/fixture/future.json").rename(root / "bloodbank/system/tool.invoke.json")
    (root / "bloodbank/fixture").rmdir()
    return root


def route_values(**changes):
    return {"consumer": "consumer", "instance": "instance", "host": "host", "caller": "caller", "key_id": "signer",
            "inbox": INBOX, "user": "caller", "ca_file": None, **changes}


def credentials():
    return {producer.KEY_VARIABLE: wire.b64encode(testkit.SIGNING_KEY), producer.PASSWORD_VARIABLE: PASSWORD}


def answer(cid, **changes):
    return {"version": wire.VERSION, "status": "ok", "command_id": cid, "instance": "instance",
            "secret_handle": HANDLE, "expires_at": "2026-01-01T00:05:00Z", **changes}


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shared = tempfile.TemporaryDirectory()
        cls.addClassCleanup(shared.cleanup)
        cls.schemas = schema_tree(shared.name)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def route_file(self, **changes):
        path = self.dir / f"route-{uuid.uuid4().hex}.json"
        path.write_text(json.dumps(route_values(**changes)))
        return str(path)

    def argv(self, *extra, mode="--secret-stdin", data=None, route=None):
        return [*CLI, mode, "--secret-route", route or self.route_file(), "--type", TYPE, "--kind", "command",
                "--actor", '{"type":"service","agent_id":"fixture"}',
                "--data", json.dumps({"scope": testkit.SCOPE} if data is None else data), *extra]

    def env(self, **changes):
        clean = {key: value for key, value in os.environ.items() if not key.startswith(("BB_EPHEMERAL_", "BLOODBANK_"))}
        return {**clean, "BLOODBANK_SCHEMAS_DIR": str(self.schemas), "PYTHONDONTWRITEBYTECODE": "1", **credentials(), **changes}

    def run_cli(self, argv, secret=SENTINEL, **env):
        return subprocess.run(argv, input=secret, env=self.env(**env), capture_output=True, timeout=60)


class FakeConnection:
    """Answers each request from a list; an exception in it is raised."""
    def __init__(self, *answers):
        self.answers, self.sent, self.closed = list(answers), [], False

    def request(self, subject, payload, message_id=None):
        self.sent.append((subject, bytes(payload), message_id))
        reply = self.answers.pop(0)
        if callable(reply):
            reply = reply(wire.parse_wire(payload))
        if isinstance(reply, BaseException):
            raise reply
        return json.dumps(reply).encode() if type(reply) in (dict, list) else reply

    def close(self):
        self.closed = True


class Producer(unittest.TestCase):
    ACK = {"stream": "BLOODBANK_COMMANDS", "seq": 7}

    def setUp(self):
        self.route = producer.Route(**route_values(), signing_key=testkit.SIGNING_KEY, password=PASSWORD)
        cid = str(uuid.uuid4())
        self.envelope = testkit.command(cid, HANDLE)
        self.envelope["data"] = {"scope": copy.deepcopy(testkit.SCOPE)}
        self.secret = bytearray(SENTINEL)

    def send(self, *answers, valid=True, read=None):
        self.connection = FakeConnection(*answers)
        return producer.send(self.envelope, self.route, read=read or (lambda _signals: self.secret), valid_command=lambda *_: valid,
                             connect=lambda _route: self.connection, stream="BLOODBANK_COMMANDS")

    def refused(self, code, exit_code, *answers, **options):
        with self.assertRaises(producer.SecretCommandError) as caught:
            self.send(*answers, **options)
        self.assertEqual((caught.exception.code, caught.exception.exit_code), (code, exit_code))
        for needle in (SENTINEL.decode(), wire.b64encode(SENTINEL), HANDLE, PASSWORD):
            self.assertNotIn(needle, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertEqual(bytes(self.secret), bytes(len(self.secret)), "the secret was not wiped")
        self.assertTrue(self.connection.closed)

    def ok(self, request):
        return answer(request["command_id"])

    def test_vectors(self):
        vectors = json.loads((contract.ROOT / "docs/contracts/ephemeral-secret-ingress-vectors.json").read_text())
        signed = wire.sign_command(vectors["envelope_without_mac"], "fixture_key", wire.b64decode(vectors["signing_key_b64"], length=32))
        self.assertEqual(signed["ephemeralproof"]["mac"], vectors["command_mac_b64"])
        route = producer.Route(**{**route_values(), "consumer": "mobile_hub", "instance": "instance_1", "host": "host_1"}, signing_key=testkit.SIGNING_KEY, password="x")
        submit = vectors["submit"]
        connection = FakeConnection(vectors["success"])
        handle = producer.submit(connection, route, submit["command_id"], submit["scope"], bytearray(b"fixture-only"))
        self.assertEqual(handle, vectors["success"]["secret_handle"])
        self.assertEqual(wire.parse_wire(connection.sent[0][1]), submit)

    def test_the_secret_goes_to_the_consumer_and_only_the_handle_to_the_stream(self):
        self.assertEqual(self.send(self.ok, self.ACK), {**self.ACK, "duplicate": False})
        (submit, payload, no_id), (subject, command, message_id) = self.connection.sent
        self.assertEqual((submit, no_id), ("bloodbank.ephemeral.consumer.instance.caller.submit", None))
        self.assertEqual(wire.b64decode(wire.parse_wire(payload)["secret_b64"]), SENTINEL)
        self.assertEqual((subject, message_id), (testkit.SUBJECT, self.envelope["command_id"]))
        for needle in (SENTINEL, wire.b64encode(SENTINEL).encode()):
            self.assertNotIn(needle, command)
        sent = wire.parse_wire(command)
        self.assertEqual(sent["data"]["secret_ref"]["secret_handle"], HANDLE)
        self.assertEqual(testkit.sign(sent)["ephemeralproof"], sent["ephemeralproof"])
        self.assertEqual(bytes(self.secret), bytes(len(SENTINEL)))

    def test_no_command_without_a_well_formed_acceptance(self):
        cid = self.envelope["command_id"]
        error = {"version": wire.VERSION, "status": "error", "code": "ingress_rejected", "retryable": False, "command_id": None}
        cases = [
            ("ingress_rejected", error), ("ingress_rejected", {**error, "command_id": cid}),
            ("ingress_unavailable", {**error, "code": "ingress_unavailable", "retryable": True}),
            ("ingress_unavailable", producer.NotDelivered()),
            ("submission_unknown", producer.Unanswered()),
            ("submission_unknown", b""), ("submission_unknown", b"not json"), ("submission_unknown", []),
            ("submission_unknown", json.dumps(answer(cid)).encode() + b" {}"),
            ("submission_unknown", {**error, "code": SENTINEL.decode()}), ("submission_unknown", {**error, "retryable": True}),
            ("submission_unknown", {**error, "command_id": str(uuid.uuid4())}),
        ] + [("submission_unknown", answer(cid, **change)) for change in (
            {"version": "bb-ephemeral-2"}, {"status": "error"}, {"command_id": str(uuid.uuid4())}, {"instance": "other"}, {"extra": 1},
            {"secret_handle": HANDLE + "="}, {"secret_handle": HANDLE[:-4]}, {"secret_handle": None}, {"expires_at": None}, {"expires_at": "soon"},
            {"expires_at": "2026-02-30T00:00:00Z"}, {"expires_at": "9999-99-99T99:99:99Z"}, {"expires_at": "2026-1-01T00:05:00Z"})]
        for code, reply in cases:
            with self.subTest(reply=reply):
                self.secret = bytearray(SENTINEL)
                self.refused(code, 1, reply)
                self.assertEqual(len(self.connection.sent), 1, "a command or a retry was sent")

    def test_publish_is_never_repeated_and_says_what_is_known(self):
        for code, exit_code, reply in (
                ("publish_unconfirmed", 3, producer.Unanswered()), ("publish_unconfirmed", 3, b"+"), ("publish_unconfirmed", 3, []),
                ("publish_unconfirmed", 3, {**self.ACK, "stream": "OTHER"}), ("publish_unconfirmed", 3, {**self.ACK, "seq": 0}),
                ("publish_refused", 1, producer.NotDelivered()), ("publish_refused", 1, {"error": {"code": 503}}),
                ("command_id_reused", 1, {**self.ACK, "duplicate": True})):
            with self.subTest(reply=reply):
                self.secret = bytearray(SENTINEL)
                self.refused(code, exit_code, self.ok, reply)
                self.assertEqual(len(self.connection.sent), 2)

    def test_a_finished_command_that_fails_its_schema_is_not_published(self):
        self.refused("invalid_command", 1, self.ok, valid=False)
        self.assertEqual(len(self.connection.sent), 1)

    def test_signals_during_submit_and_publish(self):
        def interrupt(_request):
            os.kill(os.getpid(), signal.SIGTERM)
        before = signal.getsignal(signal.SIGTERM)
        self.refused("interrupted", 143, interrupt)
        self.secret = bytearray(SENTINEL)
        self.refused("publish_unconfirmed", 143, self.ok, interrupt)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_route_and_command_are_refused_before_a_secret_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "route.json"
            good = credentials()
            for changes, environ in (
                    ({"consumer": "a.b"}, good), ({"instance": "*"}, good), ({"inbox": "_INBOX.>"}, good), ({"inbox": ""}, good),
                    ({"user": ""}, good), ({"ca_file": "relative.pem"}, good), ({"password": PASSWORD}, good), ({}, {}),
                    ({}, {**good, producer.KEY_VARIABLE: "short"}), ({}, {**good, producer.PASSWORD_VARIABLE: ""})):
                path.write_text(json.dumps(route_values(**changes)))
                with self.subTest(changes=changes, environ=sorted(environ)), self.assertRaises(producer.SecretCommandError) as caught:
                    producer.Route.load(str(path), environ)
                self.assertNotIn(PASSWORD, str(caught.exception))
            path.write_text(json.dumps(route_values()))
            route = producer.Route.load(str(path), good)
            self.assertNotIn(PASSWORD, repr(route))
            self.assertNotIn("signing_key", repr(route))
        for change in ({"data": {}}, {"data": {"scope": testkit.SCOPE, "secret": "x"}}, {"data": {"scope": {**testkit.SCOPE, "extra": 1}}},
                       {"data": {"scope": {**testkit.SCOPE, "parameters": {"port": 1.5}}}}, {"command_id": str(uuid.uuid4()).upper()}, {"source": "é"}):
            with self.subTest(change=change), self.assertRaises(producer.SecretCommandError):
                producer.prepare({**self.envelope, **change}, self.route)


class CommandLine(Case):
    """Everything that ends before a broker is reached."""

    def refused(self, done, text, code=1):
        self.assertEqual((done.returncode, done.stdout), (code, b""), done.stderr)
        self.assertIn(text, done.stderr)
        self.assertNotIn(b"Traceback", done.stderr)
        for needle in (SENTINEL, wire.b64encode(SENTINEL).encode(), PASSWORD.encode()):
            self.assertNotIn(needle, done.stderr)

    def test_a_secret_is_never_an_argument(self):
        word = SENTINEL.decode()
        for argv in (["--secret-stdin=" + word], ["--secret-tty=" + word], ["--secret", word], ["--secret=" + word], ["--secret-stdin", word],
                     ["--secret-value", word], ["--sec=" + word]):
            with self.subTest(argv):
                self.refused(self.run_cli([*CLI, "--type", TYPE, *argv]), b"never an argument")

    def test_modes_that_do_not_go_together(self):
        base = ["--secret-stdin", "--secret-route", "x"]
        for argv in (base[:1], base[1:], [*base, "--secret-tty"], [*base, "--id", str(uuid.uuid4())], [*base, "--feedback-evidence"],
                     [*base, "--feedback-submission"], [*base, "--replay-envelope", "x", "--ack", "--strict"], base):
            with self.subTest(argv):
                self.refused(self.run_cli([*CLI, "--type", TYPE, *argv]), b"bb-emit: ")

    def test_an_invalid_command_never_reads_the_secret(self):
        scope = testkit.SCOPE
        for name, argv, env in (
                ("not a command", [*self.argv(), "--kind", "event", "--type", "bloodbank.repo.decision.recorded"], {}),
                ("unregistered type", [*self.argv(), "--type", "bloodbank.system.command.invoke"], {}),
                ("ordinary command", [*self.argv(), "--type", "bloodbank.project.artifact.create"], {}),
                ("other operation", self.argv(data={"scope": {**scope, "operation": "other"}}), {}),
                ("open parameters", self.argv(data={"scope": {**scope, "parameters": {**scope["parameters"], "note": "x"}}}), {}),
                ("actor off schema", [*self.argv(), "--actor", '{"type":"operator","agent_id":"x"}'], {}),
                ("command id", self.argv("--command-id", "not-a-uuid"), {}),
                ("stored inbox", self.argv(route=self.route_file(inbox="bloodbank.rpy.system.tool.invoke")), {}),
                ("no key", self.argv(), {producer.KEY_VARIABLE: ""})):
            with self.subTest(name):
                read, write = os.pipe()
                try:
                    os.write(write, SENTINEL)
                    # The pipe stays open: a CLI that read it would hang here.
                    done = subprocess.run(argv, stdin=read, env=self.env(**env), capture_output=True, timeout=60)
                    self.refused(done, b"bb-emit: ")
                    self.assertEqual(os.read(read, 100), SENTINEL)
                finally:
                    os.close(read)
                    os.close(write)

    def test_check_asks_for_nothing(self):
        done = self.run_cli(self.argv("--check", "--print-ids"), secret=b"")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(b"schema      yes", done.stdout)
        ids = json.loads(done.stdout.splitlines()[-1])
        self.assertEqual({ids["id"], ids["idempotency_key"], ids["correlationid"]}, {ids["command_id"]})
        self.assertNotIn(b"secret_handle", done.stdout)

    def test_unusable_secrets(self):
        for secret in (b"", b"\n", b"\r\n", b"x" * 1025, b"x" * 100_000):
            with self.subTest(len(secret)):
                self.refused(self.run_cli(self.argv(), secret=secret), b"invalid_secret")

    def test_no_broker_and_a_broker_without_tls(self):
        self.refused(self.run_cli(self.argv("--port", "1")), b"ingress_unavailable")
        with socket.create_server(("127.0.0.1", 0)) as server:
            child = subprocess.Popen(self.argv("--port", str(server.getsockname()[1])), env=self.env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            child.stdin.write(SENTINEL)
            child.stdin.close()
            child.stdin = None
            peer = server.accept()[0]
            with peer:
                peer.sendall(b'INFO {"headers":true}\r\n')
                received = peer.recv(65536)
            out, err = child.communicate(timeout=60)
        self.assertEqual(received[:1], b"\x16", "something other than a TLS handshake was sent")
        self.refused(subprocess.CompletedProcess([], child.returncode, out, err), b"ingress_unavailable")

    # -- the terminal --

    def terminal(self, argv):
        """Run argv with its own controlling terminal; return (child, master, slave, modes)."""
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)

        def controlling():
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
        before = termios.tcgetattr(slave)
        child = subprocess.Popen(argv, env=self.env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 pass_fds=(slave,), preexec_fn=controlling)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.shown = b""
        while PROMPT not in self.shown:
            self.shown += self.screen(master, 30)
        self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
        return child, master, slave, before

    def screen(self, master, timeout=0.2):
        if not select.select([master], [], [], timeout)[0]:
            if timeout > 1:
                raise AssertionError("nothing was shown")
            return b""
        return os.read(master, 65536)

    def after(self, child, master, slave, before):
        out, err = child.communicate(timeout=60)
        self.assertEqual(termios.tcgetattr(slave), before, "the terminal was not put back")
        self.shown += self.screen(master)
        self.assertNotIn(SENTINEL, self.shown)
        return subprocess.CompletedProcess([], child.returncode, out, err)

    def test_terminal_is_restored_after_a_failure(self):
        started = self.terminal(self.argv("--port", "1", mode="--secret-tty"))
        os.write(started[1], SENTINEL + b"\n")
        self.refused(self.after(*started), b"ingress_unavailable")

    def test_too_long_a_line_does_not_reach_the_shell(self):
        started = self.terminal(self.argv(mode="--secret-tty"))
        os.write(started[1], b"y" * 1100 + b"\n")
        self.refused(self.after(*started), b"invalid_secret")
        self.assertFalse(select.select([started[2]], [], [], 0.1)[0], "typed input was left behind")

    def test_terminal_is_restored_after_every_signal(self):
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGTSTP):
            with self.subTest(number.name):
                started = self.terminal(self.argv(mode="--secret-tty"))
                os.write(started[1], SENTINEL)
                started[0].send_signal(number)
                self.refused(self.after(*started), b"interrupted", 128 + number)

    def test_control_c_typed_at_the_prompt(self):
        started = self.terminal(self.argv(mode="--secret-tty"))
        os.write(started[1], b"\x03")
        self.refused(self.after(*started), b"interrupted", 130)

    def test_no_terminal(self):
        done = subprocess.run(self.argv(mode="--secret-tty"), env=self.env(), stdin=subprocess.DEVNULL, capture_output=True, timeout=60, start_new_session=True)
        self.refused(done, b"no terminal")


class EndToEnd(Case, unittest.IsolatedAsyncioTestCase):
    """The CLI against the live consumer on a private broker with TLS and per-user permissions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        shared = tempfile.TemporaryDirectory()
        cls.addClassCleanup(shared.cleanup)
        cls.binary = server_binary(shared.name)
        if cls.binary is None:
            raise unittest.SkipTest("no nats-server binary or local image")
        cls.cert, cls.key = f"{shared.name}/cert.pem", f"{shared.name}/key.pem"
        try:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
                            "-subj", "/CN=fixture", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", cls.key, "-out", cls.cert],
                           check=True, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            raise unittest.SkipTest("no openssl to make a throwaway certificate") from None

    async def asyncSetUp(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        submit = "bloodbank.ephemeral.consumer.instance.caller.submit"
        config = self.dir / "nats.conf"
        config.write_text(f"""
            listen: "127.0.0.1:{self.port}"
            jetstream {{ store_dir: "{self.dir}/js" }}
            tls {{ cert_file: "{self.cert}", key_file: "{self.key}" }}
            authorization {{ users: [
              {{ user: service, password: "service-password" }}
              {{ user: caller, password: "{PASSWORD}", permissions: {{ publish: ["{submit}", "{SUBJECT}"], subscribe: ["{INBOX}.>"] }} }}
              {{ user: stranger, password: "{PASSWORD}", permissions: {{ publish: ["nothing"], subscribe: ["{INBOX}.>"] }} }}
            ] }}""")
        server = subprocess.Popen([self.binary, "-c", str(config)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        for _ in range(200):
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", self.port), 0.1):
                break
            await asyncio.sleep(0.02)
        self.nc = await nats.connect(f"tls://127.0.0.1:{self.port}", user="service", password="service-password",
                                     tls=ssl.create_default_context(cafile=self.cert), max_reconnect_attempts=0)
        self.js = self.nc.jetstream()
        await self.js.add_stream(config=StreamConfig(name="BLOODBANK_COMMANDS", subjects=["bloodbank.cmd.>", "bloodbank.rpy.>"], storage=StorageType.FILE))
        self.effects, self.outcomes = testkit.Effects(), asyncio.Queue()
        store = journal.Journal(self.dir / "journal.db", "consumer", {"j": testkit.JOURNAL_KEY}, "j")
        live = core.Core("consumer", "instance", "host", {submit: ("caller", lambda reply: reply.startswith(INBOX + "."))},
                         {"signer": ("caller", testkit.SIGNING_KEY)}, store, self.effects.contract(self.schemas),
                         owner=ownership.OwnerLock(self.dir, "consumer"), fence=testkit.fence(), max_age_seconds=60)

        async def executor(callback):
            return await self.js.subscribe(SUBJECT, durable="synthetic", stream="BLOODBANK_COMMANDS", cb=callback, manual_ack=True, config=ConsumerConfig(ack_wait=5))

        async def publish(command_id, _correlation_id, outcome):
            self.outcomes.put_nowait((command_id, outcome))
        self.app = runtime.Runtime(live, self.nc, executor, publish, [lambda: True])
        self.running = False

    async def asyncTearDown(self):
        if self.running:
            await self.app.stop()
        self.app.core.journal.close()
        await self.nc.close()

    async def start(self):
        await self.app.start()
        self.running = True

    def line(self, *extra, **options):
        return self.argv("--port", str(self.port), "--print-ids", *extra, route=self.route_file(ca_file=self.cert, **options.pop("route", {})), **options)

    async def commands(self):
        return (await self.js.stream_info("BLOODBANK_COMMANDS")).state.messages

    async def redeemed(self, done, secret=SENTINEL):
        self.assertEqual(done.returncode, 0, done.stderr)
        ids = json.loads(done.stdout)
        self.assertEqual((ids["stream"], ids["type"]), ("BLOODBANK_COMMANDS", TYPE))
        self.assertEqual(await asyncio.wait_for(self.outcomes.get(), 10), (ids["command_id"], "success"))
        self.assertEqual(self.effects.received, [secret])
        stored = (await self.js.get_msg("BLOODBANK_COMMANDS", ids["seq"])).data
        handle = wire.parse_wire(stored)["data"]["secret_ref"]["secret_handle"].encode()
        for needle in (secret, wire.b64encode(secret).encode()):
            for file in self.dir.rglob("*"):
                if file.is_file():
                    self.assertNotIn(needle, file.read_bytes(), file)
            self.assertNotIn(needle, done.stdout + done.stderr)
        self.assertNotIn(handle, done.stdout + done.stderr)
        return ids

    async def test_stdin(self):
        await self.start()
        correlation = str(uuid.uuid4())
        done = await asyncio.to_thread(self.run_cli, self.line("--correlation", correlation), SENTINEL + b"\n")
        self.assertEqual((await self.redeemed(done))["correlationid"], correlation)
        self.assertEqual(await self.commands(), 1)

    async def test_the_exit_status_survives_a_reader_that_left(self):
        await self.start()

        def run(line, gone, closed=()):
            """gone: streams whose reader has left. closed: descriptors that never existed."""
            read, write = os.pipe()
            os.close(read)
            try:
                streams = {name: write if name in gone else subprocess.PIPE for name in ("stdout", "stderr")}
                return subprocess.run(line, input=SENTINEL, env=self.env(), timeout=60, **streams,
                                      preexec_fn=lambda: [os.close(number) for number in closed])
            finally:
                os.close(write)
        for count, (gone, closed, code) in enumerate(((("stderr",), (), 0), ((), (2,), 0), (("stdout",), (), 3), ((), (1,), 3), (("stdout", "stderr"), (), 3)), 1):
            with self.subTest(gone=gone, closed=closed):
                done = await asyncio.to_thread(run, self.line(), gone, closed)
                self.assertEqual((done.returncode, await self.commands()), (code, count), done.stderr)
                if code == 0:
                    self.assertEqual(json.loads(done.stdout)["seq"], count)
                elif done.stderr is not None:
                    self.assertIn(b"was published, but its ids", done.stderr)
                await asyncio.wait_for(self.outcomes.get(), 10)
        # The command is stored, but the acknowledgement names another stream.
        await self.js.delete_consumer("BLOODBANK_COMMANDS", "synthetic")
        await self.js.delete_stream("BLOODBANK_COMMANDS")
        await self.js.add_stream(config=StreamConfig(name="OTHER", subjects=["bloodbank.cmd.>"], storage=StorageType.FILE))
        done = await asyncio.to_thread(run, self.line(), ("stderr",))
        self.assertEqual((done.returncode, done.stdout), (3, b""))

    async def test_the_longest_binary_secret(self):
        await self.start()
        secret = bytes(range(256)) * 4
        await self.redeemed(await asyncio.to_thread(self.run_cli, self.line(), secret), secret)

    async def test_terminal(self):
        await self.start()

        def type_it():
            started = CommandLine.terminal(self, self.line(mode="--secret-tty"))
            with open(f"/proc/{started[0].pid}/cmdline", "rb") as arguments:
                self.assertNotIn(SENTINEL, arguments.read())
            os.write(started[1], SENTINEL + b"\n")
            return CommandLine.after(self, *started)
        await self.redeemed(await asyncio.to_thread(type_it))
    screen = CommandLine.screen

    async def test_a_reused_command_id_is_dropped(self):
        await self.start()
        cid = str(uuid.uuid4())
        await self.redeemed(await asyncio.to_thread(self.run_cli, self.line("--command-id", cid)))
        again = await asyncio.to_thread(self.run_cli, self.line("--command-id", cid))
        self.assertEqual((again.returncode, again.stdout), (1, b""), again.stderr)
        self.assertEqual((await self.commands(), self.effects.received), (1, [SENTINEL]))

    async def test_nothing_is_published_when_the_consumer_does_not_take_it(self):
        # Nobody listening, a login without the route, a wrong password, an untrusted certificate.
        for route, env in (({}, {}), ({"user": "stranger"}, {}), ({}, {producer.PASSWORD_VARIABLE: "wrong"}), ({"ca_file": None}, {})):
            with self.subTest(route=route, env=sorted(env)):
                done = await asyncio.to_thread(lambda: self.run_cli(self.line(route=route) if "ca_file" not in route else
                                                                    self.argv("--port", str(self.port), route=self.route_file()), **env))
                self.assertEqual((done.returncode, done.stdout), (1, b""), done.stderr)
                self.assertIn(b"ingress_unavailable", done.stderr)
        await self.start()
        self.effects.authorize = lambda *_: False
        done = await asyncio.to_thread(self.run_cli, self.line())
        self.assertEqual(done.returncode, 1)
        self.assertIn(b"ingress_rejected", done.stderr)
        self.assertEqual(await self.commands(), 0)


if __name__ == "__main__":
    unittest.main()
