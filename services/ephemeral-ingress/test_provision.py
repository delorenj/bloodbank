import base64
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import unittest
from unittest import mock

import broker_config
import provision
import service

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "ops/systemd/ephemeral-ingress/mobile-deploy-hub-pair.json"
# A vault in a directory: `op item create` from standard input, and `op read`.
OP = """#!/usr/bin/env python3
import json, os, pathlib, sys
vault = pathlib.Path(os.environ["FAKE_VAULT"])
if sys.argv[1] == "read":
    sys.stdout.write((vault / sys.argv[-1].split("/")[3]).read_text())
else:
    item, name = json.load(sys.stdin), f"item{len(list(vault.iterdir()))}"
    (vault / name).write_text(item["fields"][0]["value"])
    print(json.dumps({"id": name}))
"""


@unittest.skipIf(shutil.which("openssl") is None, "no openssl")
class Provision(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.vault, self.dir = root / "vault", root / "deployment"
        for each in (self.vault, self.dir, root / "bin"):
            each.mkdir()
        (root / "bin/op").write_text(OP)
        (root / "bin/op").chmod(0o755)
        patch = mock.patch.dict(os.environ, PATH=f"{root}/bin:{os.environ['PATH']}", FAKE_VAULT=str(self.vault))
        patch.start()
        self.addCleanup(patch.stop)
        shutil.copy(CONFIG, self.dir)

    def environment(self, name):
        return {key: (self.vault / reference.split("/")[3]).read_text() for key, reference in provision.references(self.dir / name).items()}

    def test_everything_a_deployment_reads_is_made_once(self):
        self.assertEqual(len(provision.provision(self.dir)), 7)
        before = {path.name: path.read_text() for path in self.dir.iterdir()}
        self.assertEqual(provision.provision(self.dir), [])
        self.assertEqual({path.name: path.read_text() for path in self.dir.iterdir()}, before)
        for value in (path.read_text() for path in self.vault.iterdir()):
            self.assertFalse(any(value in text for text in before.values()))

        settings = service.Settings(json.loads(CONFIG.read_text()), self.environment("mobile-deploy-hub-pair.env.op"))
        broker = self.environment("broker.env.op")
        logins = broker_config.render([json.loads(CONFIG.read_text())], hub="nats-leaf://hub:1", listen="a:1", tls="/t")
        self.assertEqual({name for name in broker if name != provision.TLS_KEY}, {line.split("$")[1].split(",")[0] for line in logins.splitlines() if "password: $" in line})
        self.assertEqual(settings.password, broker["BB_EPHEMERAL_LOGIN_MOBILE_DEPLOY_HUB_PAIR"])
        for name in broker:
            if name != provision.TLS_KEY:
                self.assertRegex(broker[name], r"\A[A-Za-z][A-Za-z0-9]{31,}\Z")
        for each in settings.callers:
            mine = self.environment(f"mobile-deploy-hub-pair.caller-{each['caller']}.env.op")
            self.assertEqual(provision.wire.b64decode(mine["BB_EPHEMERAL_SIGNING_KEY"], length=32), each["key"])
            self.assertEqual(mine["BB_EPHEMERAL_NATS_PASSWORD"], broker[broker_config._variable(each["user"])])

    def test_the_certificate_passes_a_strict_client_and_matches_its_key(self):
        provision.provision(self.dir)
        key = self.dir.parent / "key.pem"
        key.write_bytes(base64.b64decode(self.environment("broker.env.op")[provision.TLS_KEY]))
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(self.dir / "broker.crt", key)
        client = ssl.create_default_context(cafile=self.dir / "broker.crt")
        client.verify_flags |= ssl.VERIFY_X509_STRICT
        for name in ("127.0.0.1", "localhost", "bloodbank-nats-ephemeral"):
            there, back = ssl.MemoryBIO(), ssl.MemoryBIO()
            ends = [client.wrap_bio(back, there, server_hostname=name), server.wrap_bio(there, back, server_side=True)]
            for _ in range(4):
                for end in list(ends):
                    try:
                        end.do_handshake()
                        ends.remove(end)
                    except ssl.SSLWantReadError:
                        pass
            self.assertEqual(ends, [], name)

    def test_a_failing_vault_stops_it_without_quoting_the_value(self):
        (Path(os.environ["PATH"].split(":")[0]) / "op").write_text("#!/bin/sh\ncat >&2\nexit 1\n")
        done = subprocess.run(["python3", provision.__file__, str(self.dir)], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (1, "", "provisioning stopped: op item failed\n"))


if __name__ == "__main__":
    unittest.main()
