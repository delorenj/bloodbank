"""Synthetic fixtures shared by the tests. Never a registered command."""
import copy
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import uuid

import containment
import contract
import wire

SIGNING_KEY = bytes(range(32))
JOURNAL_KEY = bytes(range(32, 64))
SECRET = b"synthetic-test-input"
TYPE = "bloodbank.fixture.fixture.execute"
SUBJECT = "bloodbank.cmd.fixture.fixture.execute"
SCOPE = {"operation": "wireless_pair", "resource": {"kind": "android_adb_pairing_service", "id": "adb-fixture"},
         "parameters": {"address": "fixture.local", "port": 37000}}
FIXTURE = json.loads((contract.ROOT / "scripts/fixtures/bb87-future-command.schema.json").read_text())


def schema_tree(directory, document=FIXTURE):
    """The real schema tree plus one synthetic registered command."""
    root = Path(directory) / "schemas"
    shutil.copytree(contract.ROOT / "schemas", root)
    target = root / "bloodbank/fixture/future.json"
    target.parent.mkdir()
    target.write_text(json.dumps(document))
    return root


def fence(consumer="consumer"):
    """Stands in for the proof, which only holds inside the real service."""
    value = object.__new__(containment.Fence)
    value.consumer, value.pid = consumer, os.getpid()
    return value


class Effects:
    """The trusted side of the synthetic operation."""
    def __init__(self):
        self.received = []

    def authorize(self, caller, scope):
        return caller == "caller" and scope == SCOPE

    def perform(self, scope, secret):
        self.received.append(bytes(secret))

    def contract(self, root):
        # Late-bound, so a test can replace either method.
        return contract.Contract([contract.Operation(
            "wireless_pair", FIXTURE["$id"], lambda *a: self.authorize(*a), lambda *a: self.perform(*a))], schemas=root)


def request(scope=SCOPE, instance="instance", secret=SECRET):
    cid = str(uuid.uuid4())
    return cid, bytearray(wire.canonical({
        "version": wire.VERSION, "command_id": cid, "consumer": "consumer", "instance": instance, "host": "host",
        "scope": scope, "secret_b64": wire.b64encode(secret)}))


def sign(envelope):
    envelope = copy.deepcopy(envelope)
    envelope["ephemeralproof"].pop("mac", None)
    envelope["ephemeralproof"]["mac"] = wire.b64encode(wire._digest(SIGNING_KEY, wire.COMMAND_DOMAIN, envelope))
    return envelope


def command(cid, handle, *, idem=None, instance="instance", when=None):
    return sign({
        "specversion": "1.0", "type": TYPE, "subject": SUBJECT, "source": "urn:synthetic:caller",
        "time": when or dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "correlationid": str(uuid.uuid4()), "producer": "fixture", "service": "fixture", "domain": "fixture",
        "kind": "command", "delivery": "single_consumer", "actor": {"type": "service", "agent_id": "fixture"},
        "id": cid, "command_id": cid, "idempotency_key": idem or cid,
        "data": {"scope": copy.deepcopy(SCOPE), "secret_ref": {
            "version": wire.VERSION, "consumer": "consumer", "instance": instance, "host": "host", "secret_handle": handle}},
        "ephemeralproof": {"version": wire.VERSION, "key_id": "signer"}})
