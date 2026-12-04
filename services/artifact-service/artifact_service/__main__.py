"""``python3 -m artifact_service run | --status | --dead-letters`` (stdlib only until ``run``).

``run`` needs real storage, which arrives in story 1.4; until then it runs only against the
in-memory fake, behind ``--fake-storage`` / ``ARTIFACT_SERVICE_FAKE_STORAGE=1``, on its own sqlite.

Exit codes of ``run``: 0 clean stop; 1 transient failure (restartable: NATS down, fetch gave up,
consumer update failed); 2 refused to start without the fake-storage flag (permanent); 3 another
durable's filter overlaps ours (permanent). The unit sets ``RestartPreventExitStatus=2 3``.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys

from . import ledger as ledger_mod
from .runtime import OverlapError, Settings

__all__ = ["main"]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="artifact_service", description="artifact-service (I-16)")
    parser.add_argument("command", nargs="?", choices=["run"], help="run the bus runtime")
    parser.add_argument("--status", action="store_true", help="print ledger counts as JSON")
    parser.add_argument("--dead-letters", action="store_true", help="print dead-letter rows as JSON")
    parser.add_argument("--fake-storage", action="store_true", help="use in-memory fake storage (own sqlite)")
    parser.add_argument("--state", help="sqlite state path (default: the ledger, or fake-storage.sqlite3)")
    return parser


def _log_level(name: str | None = None) -> int:
    """The ``LOG_LEVEL`` env as a logging level; an unknown name falls back to INFO."""
    raw = (os.environ.get("LOG_LEVEL", "INFO") if name is None else name).strip().upper()
    return logging.getLevelNamesMapping().get(raw, logging.INFO)


def _print(doc: dict) -> None:
    json.dump(doc, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _report(settings: Settings, args: argparse.Namespace) -> int:
    path = settings.resolved_state_path()
    out: dict = {"path": str(path)}
    if args.status:
        snapshot = ledger_mod.read_snapshot(path)
        out["exists"] = snapshot is not None
        if snapshot is not None:
            out.update(snapshot)
    if args.dead_letters:
        rows = ledger_mod.read_dead_letters(path)
        out["exists"] = rows is not None
        if rows is not None:
            out["dead_letter_rows"] = rows
    _print(out)
    return 0


def _run(settings: Settings) -> int:
    if not settings.fake_storage:
        print(
            "artifact-service: real storage arrives in story 1.4; "
            "run with --fake-storage (or ARTIFACT_SERVICE_FAKE_STORAGE=1) until then",
            file=sys.stderr,
        )
        return 2
    logging.basicConfig(
        level=_log_level(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    from .adapters.nats_bus import Runtime  # the first nats-py import
    from .fake_storage import AllowAllPolicy, MemoryStore, MemoryVerifier
    from .runtime import RuntimeRefused

    store = MemoryStore()
    ledger = ledger_mod.Ledger(settings.resolved_state_path())
    runtime = Runtime(settings, ledger, store, MemoryVerifier(store), AllowAllPolicy())
    try:
        return asyncio.run(runtime.run())
    except RuntimeRefused as exc:
        logging.getLogger("artifact_service").error("%s", exc)
        return 3 if isinstance(exc, OverlapError) else 1
    finally:
        ledger.close()


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "run" and (args.status or args.dead_letters):
        parser.error("'run' cannot be combined with --status or --dead-letters")
    settings = Settings.from_env(fake_storage=args.fake_storage, state=args.state)
    if args.status or args.dead_letters:
        return _report(settings, args)
    if args.command == "run":
        return _run(settings)
    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
