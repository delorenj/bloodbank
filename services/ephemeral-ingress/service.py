"""Owner program for any consumer: its broker login, its callers and its replies.

    supervisor.py CONSUMER LOCK_DIRECTORY -- python3 service.py CONFIG PROGRAM [ARG...]

CONFIG is one JSON file without a credential in it: it names the environment
variables that hold them. PROGRAM is the consumer's own adapter, in any language
(see ``program``). Everything else is the same for every consumer, so an adapter
never touches the broker.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import sys
import uuid

import nats.errors
from nats.aio.client import Client
from nats.js.api import AckPolicy, ConsumerConfig

import containment
import contract
import core
import journal
import memory
import ownership
import program
import runtime
import supervisor
import wire

STREAM = "BLOODBANK_COMMANDS"
WATCH_SECONDS = 2
STREAMS_FILE = contract.ROOT / "compose/nats/streams.json"
_LITERAL = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\Z", re.ASCII)
log = logging.getLogger("bloodbank.ephemeral")


class ServiceError(RuntimeError):
    """Refused to start. The text is fixed and never quotes the configuration."""


class Broker(Client):
    """nats-py sends its login in the clear to a server that does not ask for TLS."""

    def encrypted(self) -> bool:
        return isinstance(self._transport._io_writer.get_extra_info("ssl_object"), (ssl.SSLObject, ssl.SSLSocket))

    def _connect_command(self) -> bytes:
        if not self.encrypted():
            raise ServiceError("the broker connection is not encrypted")
        return super()._connect_command()


def _exact(value, *names):
    if type(value) is not dict or set(value) != set(names):
        raise ServiceError("the configuration needs exactly the documented fields")
    return [value[name] for name in names]


def _credential(environ, name, *, key=False):
    """Take it out of the environment: a child process needs none of them."""
    value = environ.pop(name, None) if type(name) is str else None
    if not value:
        raise ServiceError("a credential named in the configuration is not in the environment")
    if not key:
        return value
    try:
        return wire.b64decode(value, length=32)
    except wire.WireError:
        raise ServiceError("a key must be 32 bytes as unpadded base64url") from None


class Settings:
    def __init__(self, values, environ=os.environ):
        (self.consumer, self.host, broker, keys, callers, state, self.operations, self.operation_seconds, self.adapter) = _exact(
            values, "consumer", "host", "broker", "journal", "callers", "state", "operations", "operation_seconds", "settings")
        self.url, self.user, password, self.inbox, self.ca_file = _exact(broker, "url", "user", "password_env", "inbox", "ca_file")
        self.journal_active, journal_keys = _exact(keys, "active", "keys")
        if type(callers) is not list or not callers or type(journal_keys) is not dict:
            raise ServiceError("at least one caller and one journal key required")
        self.callers = [dict(zip(("caller", "key_id", "key_env", "inbox", "user"), _exact(each, "caller", "key_id", "key_env", "inbox", "user"))) for each in callers]
        tokens = [self.consumer, self.host, *(each[name] for each in self.callers for name in ("caller", "key_id"))]
        inboxes = [self.inbox, *(each["inbox"] for each in self.callers)]
        users = [self.user, *(each["user"] for each in self.callers)]
        if (not all(wire.token(each) for each in tokens)
                or not all(type(each) is str and _LITERAL.match(each) for each in inboxes)
                or not all(type(each) is str and each and each.isprintable() for each in users)
                or type(self.url) is not str or not self.url.startswith("tls://")
                or not (self.ca_file is None or type(self.ca_file) is str and os.path.isabs(self.ca_file))
                or type(state) is not str or not os.path.isabs(state)
                or type(self.operation_seconds) is not int or not 1 <= self.operation_seconds <= 600
                or type(self.operations) is not dict or not all(type(each) is str for each in self.operations.values())
                or type(self.adapter) is not dict):
            raise ServiceError("the configuration has an invalid value")
        self.state = Path(state)
        self.password = _credential(environ, password)
        self.journal_keys = {version: _credential(environ, name, key=True) for version, name in journal_keys.items()}
        for each in self.callers:
            each["key"] = _credential(environ, each.pop("key_env"), key=True)
        secrets = [*self.journal_keys.values(), *(each["key"] for each in self.callers)]
        # A shared login, inbox or key would let one caller pass for another.
        for group in (inboxes, users, secrets, *([each[name] for each in self.callers] for name in ("caller", "key_id"))):
            if len(set(group)) != len(group):
                raise ServiceError("every caller needs its own name, login, inbox and key")
        if any(a != b and a.startswith(b + ".") for a in inboxes for b in inboxes):
            raise ServiceError("one private inbox contains another")

    @classmethod
    def load(cls, path, environ=os.environ):
        try:
            return cls(json.loads(Path(path).read_text()), environ)
        except (OSError, ValueError):
            raise ServiceError("the configuration is missing or is not JSON") from None


def staleness(consumer, streams=STREAMS_FILE) -> int:
    """The bound this consumer declared (docs/command-staleness.md); undeclared is refused."""
    try:
        stream = next(each for each in json.loads(Path(streams).read_text())["streams"] if each["name"] == STREAM)
        bound = stream["retention_audit"]["staleness"][consumer]["bound_s"]
    except (OSError, ValueError, KeyError, StopIteration):
        bound = None
    if type(bound) is not int:
        raise ServiceError("this consumer declares no staleness bound in streams.json")
    return bound


def private_directory(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ServiceError("the state directory must be private to this user")
    return path


class Service:
    """One consumer over one broker connection. The caller holds the lock and the fence."""

    def __init__(self, settings: Settings, operations, *, owner, fence, schemas=contract.ROOT / "schemas", streams=STREAMS_FILE):
        self.settings, self.instance = settings, uuid.uuid4().hex
        self.contract = contract.Contract(operations, schemas=schemas)
        if len(self.contract.subjects) != 1:
            raise ServiceError("a consumer handles exactly one command type")
        self.subject, = self.contract.subjects
        self.reply = self.contract.reply(self.subject)
        bound = staleness(settings.consumer, streams)
        state = private_directory(settings.state)
        self.routes = private_directory(state / "routes")
        self.journal = journal.Journal(state / "journal.db", settings.consumer, settings.journal_keys, settings.journal_active)
        self.core = core.Core(
            settings.consumer, self.instance, settings.host,
            {self._route(each): (each["caller"], lambda reply, prefix=each["inbox"] + ".": reply.startswith(prefix)) for each in settings.callers},
            {each["key_id"]: (each["caller"], each["key"]) for each in settings.callers},
            self.journal, self.contract, owner=owner, fence=fence, max_age_seconds=bound)
        self.broker = Broker()

    def _route(self, caller):
        return f"bloodbank.ephemeral.{self.settings.consumer}.{self.instance}.{caller['caller']}.submit"

    async def _connect(self):
        async def trouble(error):
            log.warning("ephemeral broker connection: %s", type(error).__name__)  # its text may quote a payload
        settings = self.settings
        # No reconnecting: a new connection is a new owner, checked from the start.
        await self.broker.connect(settings.url, user=settings.user, password=settings.password, inbox_prefix=settings.inbox,
                                  tls=ssl.create_default_context(cafile=settings.ca_file), allow_reconnect=False, max_reconnect_attempts=1, reconnect_time_wait=1, connect_timeout=5,
                                  name=f"ephemeral-{settings.consumer}", error_cb=trouble)
        self.js = self.broker.jetstream()

    async def _topology(self) -> bool:
        """Ask the broker, not the repository, which subjects are stored."""
        found, page = [], await self.js.streams_info()
        while page:
            found += page
            page = await self.js.streams_info(offset=len(found))
        manifest = {"streams": [{"subjects": each.config.subjects} for each in found]}
        try:
            contract.guard.topology(manifest, [self.settings.inbox, *(each["inbox"] for each in self.settings.callers)])
        except contract.guard.GuardError:
            return False
        return True

    async def _watch(self):
        """Return once JetStream cannot be reached or a stream would store the private subjects. This connection can
        outlive both: behind a leaf it stays up while the main broker is gone."""
        try:
            while await self._topology():
                await asyncio.sleep(WATCH_SECONDS)
            log.warning("a stream now stores the private subjects")
        except (OSError, nats.errors.Error, asyncio.TimeoutError):
            log.warning("JetStream is unreachable")

    async def _execute(self, callback):
        wait = self.settings.operation_seconds + 30
        subscription = await self.js.subscribe(self.subject, durable=self.settings.consumer, stream=STREAM, cb=callback, manual_ack=True,
                                               config=ConsumerConfig(ack_wait=wait, ack_policy=AckPolicy.EXPLICIT))
        # A durable made earlier keeps its own settings, whatever was asked for here.
        live = (await subscription.consumer_info()).config
        if (live.filter_subject, live.ack_policy) != (self.subject, AckPolicy.EXPLICIT) or live.ack_wait < wait or live.max_deliver not in (None, -1) \
                or not live.deliver_subject.startswith(self.settings.inbox + "."):
            raise ServiceError("the durable consumer has other settings")
        return subscription

    async def _publish(self, command_id, correlation_id, outcome):
        if command_id is None:
            return  # nobody to answer
        envelope = self.reply.envelope(command_id, correlation_id, outcome)
        await self.js.publish(self.reply.subject, wire.canonical(envelope), timeout=5, stream=STREAM, headers={"Nats-Msg-Id": envelope["id"]})

    def _announce(self):
        """Tell each caller which instance to submit to: its ``bb-emit --secret-route`` file, without credentials."""
        for each in self.settings.callers:
            route = {"consumer": self.settings.consumer, "instance": self.instance, "host": self.settings.host, "ca_file": self.settings.ca_file,
                     **{name: each[name] for name in ("caller", "key_id", "inbox", "user")}}
            path = self.routes / (each["caller"] + ".json")
            draft = path.with_suffix(".new")
            draft.write_text(json.dumps(route) + "\n")
            draft.chmod(0o600)
            draft.replace(path)

    async def run(self, announced=lambda: None) -> bool:
        """True if it was asked to stop, False if the broker or the lock went away."""
        try:
            try:
                await self._connect()
                encrypted, separate = self.broker.encrypted(), await self._topology()
            except (OSError, nats.errors.Error, asyncio.TimeoutError):
                raise ServiceError("the broker is unavailable or refused this login") from None
            app = runtime.Runtime(self.core, self.broker, self._execute, self._publish, [lambda: encrypted, lambda: separate])
            watch = asyncio.create_task(self._watch())
            try:
                serving = asyncio.create_task(app.serve(lambda: self.broker.is_connected and not watch.done()))
                await app.decided.wait()
                if app.stopping is None:
                    self._announce()
                    announced()
                return await serving
            finally:
                watch.cancel()
        finally:
            for each in self.settings.callers:
                (self.routes / (each["caller"] + ".json")).unlink(missing_ok=True)
            with contextlib.suppress(Exception):
                await self.broker.close()
            self.journal.close()


def main(config, *argv) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(name)s: %(message)s")
    logging.getLogger("nats").setLevel(logging.CRITICAL)
    os.umask(0o077)
    try:
        memory.refuse_dumps()
        settings = Settings.load(config)
        owner, fence = supervisor.adopt(settings.consumer)
        if not fence.swapless():
            raise ServiceError("the service needs MemorySwapMax=0")  # the adapter's memory is not locked as this process's is
        if shutil.which(argv[0]) is None:
            raise ServiceError("the adapter is not a program")
        operations = program.operations(argv, owner.spawn, settings.adapter, settings.operations, settings.operation_seconds)
        service = Service(settings, operations, owner=owner, fence=fence)
        return 0 if asyncio.run(service.run()) else 1
    except (ServiceError, contract.ContractError, ownership.OwnershipError, containment.ContainmentError, memory.MemoryProtectionError, runtime.RuntimeUnavailable) as error:
        print(f"ephemeral service refused: {error}", file=sys.stderr)
        return 75


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("usage: service.py CONFIG PROGRAM [ARG...]", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(main(*sys.argv[1:]))
