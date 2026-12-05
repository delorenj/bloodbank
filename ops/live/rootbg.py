"""Break-glass MinIO root for the proofs that still need `mc admin` or a root-bypass probe.

Since story 5.5 the `delo` alias is `agent-general`, not root. A proof that needs root builds an ephemeral
MC_HOST_rootbg in a CHILD environment from the root item ("DeLoDrive (MinIO)") in DeLoSecrets. It is never written to
an mc config file and never put on a command line.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import urllib.parse

ROOT_ITEM = "hwatizsoschtnq5oleume6kdpu"
ALIAS = "rootbg"


def _op_read(ref: str) -> str:
    r = subprocess.run(["op", "read", ref], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def root_user() -> str:
    """The root key name, from the vault."""
    return _op_read(f"op://DeLoSecrets/{ROOT_ITEM}/username")


def root_env() -> dict | None:
    user = root_user()
    password = _op_read(f"op://DeLoSecrets/{ROOT_ITEM}/password")
    if not user or not password:
        return None
    env = dict(os.environ)
    quote = lambda v: urllib.parse.quote(v, safe="")  # noqa: E731
    env["MC_HOST_" + ALIAS] = f"https://{quote(user)}:{quote(password)}@s3.delo.sh"
    return env


def mc(args: list | str, stdin: bytes | None = None, timeout: int = 120, text: bool = False) -> subprocess.CompletedProcess:
    """Run `mc <args>` with the break-glass alias in the child environment. A failed vault read is a failed command."""
    argv = shlex.split(args) if isinstance(args, str) else list(args)
    env = root_env()
    if env is None:
        return subprocess.CompletedProcess(["mc"] + argv, 1, b"" if not text else "", b"break-glass root unavailable" if not text else "break-glass root unavailable")
    return subprocess.run(["mc"] + argv, input=stdin, capture_output=True, env=env, timeout=timeout, text=text)
