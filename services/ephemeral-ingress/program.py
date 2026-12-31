"""An adapter is a program in any language, run once for each question or effect.

    PROGRAM [ARG...] authorize    exit 0: allowed, 1: not allowed
    PROGRAM [ARG...] perform      exit 0: done

Its standard input is one line of JSON, {"operation", "caller", "scope", "settings"}
("caller" only for authorize), and for ``perform`` the secret's bytes after that line,
up to the end of the input. Only the exit code comes back: its output is discarded,
because nothing here could promise that it never quotes the secret. Any other exit
code, a signal or a timeout is a failure.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess

import contract

AUTHORIZE_SECONDS = 5
# What a pipe holds: a program that never reads its input cannot hold up the writer.
INPUT_BYTES = 65536
log = logging.getLogger("bloodbank.ephemeral")


class ProgramError(RuntimeError):
    """The text is fixed: never the input, never what the program said."""


def _run(step, argv, spawn, call, seconds, secret=b""):
    line = json.dumps(call).encode("ascii") + b"\n"
    if len(line) + len(secret) > INPUT_BYTES:
        raise ProgramError("the program's input is too large")
    # Its own session, so that a timeout also ends what the program started.
    child = spawn([*argv, step], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True)
    try:
        try:
            child.stdin.write(line)
            if secret:
                child.stdin.write(secret)  # from the caller's buffer, which is wiped afterwards
        except BrokenPipeError:
            pass  # it ended without reading everything; its exit code says what that means
        child.stdin.close()
        return child.wait(seconds)
    except subprocess.TimeoutExpired:
        raise ProgramError("the program did not finish in time") from None
    finally:
        if child.returncode is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def operations(argv, spawn, settings, schemas, seconds) -> list[contract.Operation]:
    """``schemas`` maps each operation the program performs to its command schema."""
    def operation(name, schema):
        def authorize(caller, scope):
            code = _run("authorize", argv, spawn, {"operation": name, "caller": caller, "scope": scope, "settings": settings}, AUTHORIZE_SECONDS)
            if code not in (0, 1):
                log.warning("the adapter could not decide: exit code %d", code)
                raise ProgramError("the program could not decide")
            return code == 0

        def perform(scope, secret):
            code = _run("perform", argv, spawn, {"operation": name, "scope": scope, "settings": settings}, seconds, secret)
            if code != 0:
                log.warning("the adapter failed: exit code %d", code)
                raise ProgramError("the program failed")
        return contract.Operation(name, schema, authorize, perform)
    return [operation(*each) for each in schemas.items()]
