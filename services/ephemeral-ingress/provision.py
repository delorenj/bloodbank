"""Make what a deployment still misses: its credentials, the broker's certificate and the files `op run` reads.

    provision.py DIRECTORY

DIRECTORY holds one ``service.py`` configuration per consumer (*.json). Every password and key they name, and the
broker's TLS key, is one item in DeLoSecrets. It is made here, piped to ``op`` and never printed or written to a file.
DIRECTORY gets only references and the public certificate:

    broker.env.op                       the logins and the TLS key, for `docker compose`
    broker.crt                          what every client checks the broker against (``ca_file``)
    <consumer>.env.op                   for the consumer's service
    <consumer>.caller-<caller>.env.op   for that caller's `bb-emit`

What already has a reference is left alone, so it is safe to run again after adding a consumer or a caller. To replace
a credential, delete its line from broker.env.op or <consumer>.env.op (for the certificate, the line of
BB_EPHEMERAL_TLS_KEY) and run it again; then recreate the broker and restart the consumers.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
import secrets
import string
import subprocess
import sys

import broker_config
import contract
import secret_producer
import service
import wire

TLS_KEY = "BB_EPHEMERAL_TLS_KEY"
NAMES = "DNS:bloodbank-nats-ephemeral,DNS:localhost,IP:127.0.0.1"
VAULT = "DeLoSecrets"


class ProvisionError(RuntimeError):
    pass


def _op(*argv, text=None) -> str:
    done = subprocess.run(["op", *argv], input=text, capture_output=True, text=True, timeout=120)
    if done.returncode:
        raise ProvisionError(f"op {argv[0]} failed")  # its own text could quote the input
    return done.stdout


def password() -> str:
    """A letter first, then letters and digits: nats-server would read 12e4 as a number."""
    return secrets.choice(string.ascii_letters) + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(47))


def key() -> str:
    return wire.b64encode(secrets.token_bytes(32))


def certificate() -> tuple[str, str]:
    """The public certificate, and its key as one line of base64. Ten years: nothing else signs or renews it."""
    done = subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-noenc", "-days", "3650",
                           "-subj", "/CN=bloodbank-nats-ephemeral", "-addext", f"subjectAltName={NAMES}", "-addext", "keyUsage=critical,digitalSignature,keyCertSign",
                           "-keyout", "-", "-out", "-"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    private, mark, public = done.stdout.partition("-----BEGIN CERTIFICATE-----")
    if done.returncode or not mark or "PRIVATE KEY" not in private:
        raise ProvisionError("openssl made no certificate")
    return mark + public, base64.b64encode(private.encode()).decode()


def store(name: str, value: str) -> str:
    """One item holding one value. Its reference comes back only once the value has been read through it."""
    item = {"title": f"Bloodbank ephemeral ingress {name}", "category": "API_CREDENTIAL", "fields": [
        {"id": "credential", "type": "CONCEALED", "label": "credential", "value": value},
        {"id": "notesPlain", "type": "STRING", "purpose": "NOTES", "label": "notesPlain",
         "value": "Made by bloodbank services/ephemeral-ingress/provision.py, whose first lines say how to replace it."}]}
    reference = f"op://{VAULT}/{json.loads(_op('item', 'create', '--vault', VAULT, '--format', 'json', text=json.dumps(item)))['id']}/credential"
    if _op("read", "--no-newline", reference) != value:
        raise ProvisionError(f"{name} did not read back")
    return reference


def references(path: Path) -> dict[str, str]:
    lines = path.read_text().splitlines() if path.exists() else []
    return dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))


def _write(path: Path, found: dict[str, str]) -> None:
    path.write_text("# References only, for `op run --env-file`. Written by services/ephemeral-ingress/provision.py.\n"
                    + "".join(f"{name}={reference}\n" for name, reference in found.items()))


def provision(directory: Path) -> list[str]:
    """Returns the names it made a credential for."""
    made, broker = [], directory / "broker.env.op"

    def ensure(path, name, make):
        found = references(path)
        if name not in found:
            _write(path, found | {name: store(name, make())})
            made.append(name)
        return references(path)[name]

    configs = [json.loads(path.read_text()) for path in sorted(directory.glob("*.json"))]
    broker_config.render(configs, hub="", listen="", tls="")  # refuses a set of configurations that could not run
    if TLS_KEY not in references(broker):
        public, private = certificate()
        ensure(broker, TLS_KEY, lambda: private)
        (directory / "broker.crt").write_text(public)
    for config in configs:
        consumer = config["consumer"]
        own = directory / f"{consumer}.env.op"
        logins = {user: ensure(broker, broker_config._variable(user), password)
                  for user in (config["broker"]["user"], *(each["user"] for each in config["callers"]))}
        for name in (*config["journal"]["keys"].values(), *(each["key_env"] for each in config["callers"])):
            ensure(own, name, key)
        _write(own, references(own) | {config["broker"]["password_env"]: logins[config["broker"]["user"]]})
        for each in config["callers"]:
            _write(directory / f"{consumer}.caller-{each['caller']}.env.op",
                   {secret_producer.KEY_VARIABLE: references(own)[each["key_env"]], secret_producer.PASSWORD_VARIABLE: logins[each["user"]]})
    return made


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: provision.py DIRECTORY", file=sys.stderr)
        return 2
    try:
        made = provision(Path(sys.argv[1]))
    except (ProvisionError, service.ServiceError, contract.ContractError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        fixed = isinstance(error, (ProvisionError, service.ServiceError, contract.ContractError))
        print(f"provisioning stopped: {error if fixed else type(error).__name__}", file=sys.stderr)
        return 1
    print("\n".join(f"made {name}" for name in made) or "nothing was missing")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
