"""Write the configuration of the broker that secret submissions use, from the consumers' own configurations.

    broker_config.py [--hub URL] [--listen ADDRESS] [--tls DIRECTORY] CONFIG... > ephemeral.conf
    broker_config.py --logins CONFIG... > logins    # the names of the password variables

CONFIG is the file ``service.py`` reads. The result is one nats-server without JetStream, joined to the main broker
as a leaf. It asks for TLS and a login, and each login may do only what its consumer or caller needs. Submissions and
their answers never cross to the main broker, so a login-free client, a stream or a trace there cannot see or forge
one. Commands, replies and JetStream do cross.

The main broker needs a leaf listener, and ``default_js_domain: { "$G": "" }`` so that its JetStream is reachable from
here. Its own clients are not affected.

There is no credential in the file. nats-server reads each login's password from the environment variable the file
names, BB_EPHEMERAL_LOGIN_<USER>. Use letters and digits, a letter first: it would read 12e4 as
a number, and it accepts an empty one, so whatever starts it checks them first (33god-platform/compose.yaml does).
"""
from __future__ import annotations

import argparse
import json
import re
import secrets
import sys

import contract
import program
import service
import wire

STREAM = service.STREAM


class _Unread(dict):
    """Stands in for the credentials: this only needs the configuration to be a valid one."""

    def pop(self, _name, _default=None):
        return wire.b64encode(secrets.token_bytes(32))


def _variable(user):
    return "BB_EPHEMERAL_LOGIN_" + re.sub(r"[^A-Z0-9]", "_", user.upper())


def logins(settings: service.Settings, contracts: contract.Contract) -> dict[str, tuple[list[str], list[str]]]:
    """What each login of one consumer may publish and subscribe to."""
    subject, = contracts.subjects
    consumer, route = settings.consumer, "bloodbank.ephemeral.{}.*.{}.submit"
    found = {settings.user: (
        ["$JS.API.STREAM.LIST", f"$JS.API.CONSUMER.INFO.{STREAM}.{consumer}", f"$JS.API.CONSUMER.DURABLE.CREATE.{STREAM}.{consumer}",
         f"$JS.API.CONSUMER.CREATE.{STREAM}.{consumer}.{subject}", f"$JS.ACK.{STREAM}.{consumer}.>", contracts.reply(subject).subject,
         *(f"{each['inbox']}.>" for each in settings.callers)],
        [f"{settings.inbox}.>", *(route.format(consumer, each["caller"]) for each in settings.callers)])}
    for each in settings.callers:
        # The instance is new at every start, so only that token is a wildcard (docs/contracts/ephemeral-secret-ingress.md).
        found[each["user"]] = ([route.format(consumer, each["caller"]), subject], [f"{each['inbox']}.>"])
    return found


def render(configs, *, hub, listen, tls) -> str:
    users, private = {}, ["bloodbank.ephemeral.>"]
    inboxes, consumers = [], set()
    for values in configs:
        settings = service.Settings(values, _Unread())
        contracts = contract.Contract(program.operations([], None, {}, settings.operations, 1))
        if len(contracts.subjects) != 1:
            raise service.ServiceError("a consumer handles exactly one command type")
        mine = logins(settings, contracts)
        if settings.consumer in consumers or set(map(_variable, mine)) & set(map(_variable, users)) or len(set(map(_variable, mine))) != len(mine):
            raise service.ServiceError("every consumer and caller needs its own name and login")
        consumers.add(settings.consumer)
        users |= mine
        inboxes += [settings.inbox, *(each["inbox"] for each in settings.callers)]
        private += [f"{each['inbox']}.>" for each in settings.callers]
    if any((a + ".").startswith(b + ".") for i, a in enumerate(inboxes) for j, b in enumerate(inboxes) if i != j):
        raise service.ServiceError("one private inbox equals or contains another")
    # JSON strings and arrays are valid here. $NAME, outside quotes, is nats-server's environment variable.
    text = json.dumps
    lines = [
        "# Written by services/ephemeral-ingress/broker_config.py. Do not edit.",
        f"listen: {text(listen)}", 'server_name: "bloodbank-ephemeral"', 'default_js_domain: { "$G": "" }',
        f"tls {{ cert_file: {text(tls + '/cert.pem')}, key_file: {text(tls + '/key.pem')} }}",
        "leafnodes { remotes: [ {",
        f"  url: {text(hub)}",
        "  deny_imports: " + text(private[:1]),
        "  deny_exports: " + text(private),
        "} ] }",
        "authorization { users: ["]
    for user, (publish, subscribe) in users.items():
        lines += [f"  {{ user: {text(user)}, password: ${_variable(user)}, permissions: {{",
                  f"      publish: {text(publish)}", f"      subscribe: {text(subscribe)} }} }}"]
    return "\n".join([*lines, "] }", ""])


def main() -> int:
    parser = argparse.ArgumentParser(description="Write the secret-submission broker's configuration.")
    parser.add_argument("--hub", default="nats-leaf://nats:7422", help="the main broker's leaf listener")
    parser.add_argument("--listen", default="0.0.0.0:4222")
    parser.add_argument("--tls", default="/etc/nats/tls", help="directory with cert.pem and key.pem, as the server sees it")
    parser.add_argument("--logins", action="store_true", help="print the password variables' names instead")
    parser.add_argument("config", nargs="+")
    args = parser.parse_args()
    try:
        configs = []
        for path in args.config:
            with open(path) as file:
                configs.append(json.load(file))
        text = render(configs, hub=args.hub, listen=args.listen, tls=args.tls)
        sys.stdout.write("".join(f"{name}\n" for name in re.findall(r"password: \$(\w+)", text)) if args.logins else text)
    except (service.ServiceError, contract.ContractError, OSError, ValueError) as error:
        fixed = isinstance(error, (service.ServiceError, contract.ContractError))
        print(f"broker configuration refused: {error if fixed else 'a configuration is missing or is not JSON'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
