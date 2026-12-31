"""``python3 -m artifact_service run | retire-hubs [--apply] | --status | --dead-letters`` (stdlib only until ``run``).

``run`` stores to MinIO (story 1.4) with credentials from ``ARTIFACT_SERVICE_S3_ACCESS_KEY`` /
``ARTIFACT_SERVICE_S3_SECRET_KEY`` (``op run`` resolves them from ``op://`` refs), refuses credential
files and key material (story 1.5 policy) and rewrites the day and project hubs with the token in
``ARTIFACT_SERVICE_HUB_TOKEN``. The in-memory fake stays behind ``--fake-storage`` /
``ARTIFACT_SERVICE_FAKE_STORAGE=1``, on its own sqlite; without a hub token it runs with no hubs.

``retire-hubs`` finishes a hub token rotation: every hub page still under another token is rewritten
under the current one and the old page deleted (dry run without ``--apply``; prints counts, never a token).

Exit codes of ``run``: 0 clean stop; 1 transient failure (restartable: NATS down, fetch gave up,
consumer update failed); 2 storage not configured: S3 credentials or the hub token missing or
malformed (permanent); 3 another durable's filter overlaps ours (permanent). The unit sets
``RestartPreventExitStatus=2 3``.

Video (story 3.3) is served only with R2 (``ARTIFACT_SERVICE_R2_ACCESS_KEY`` / ``_SECRET_KEY`` /
``_ENDPOINT``) AND the Cloudflare purge (``ARTIFACT_SERVICE_CF_PURGE_TOKEN`` / ``_ZONE_ID``) all set,
on real storage. Without them, or with only part of them (an error is logged), ``kind: video`` answers
``kind_not_served`` and page, file and folder keep serving: a missing video credential never exits 2.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from typing import Any, Callable, Mapping, NamedTuple

from . import hubs as hubs_mod
from . import ledger as ledger_mod
from . import logscrub
from .runtime import OverlapError, Settings

__all__ = ["main"]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="artifact_service", description="artifact-service (I-16)")
    parser.add_argument("command", nargs="?", choices=["run", "retire-hubs"],
                        help="run the bus runtime, or finish a hub token rotation")
    parser.add_argument("--apply", action="store_true", help="retire-hubs: write and delete (default: dry run)")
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


class VideoPorts(NamedTuple):
    """The four ports that make kind ``video`` served (``Pipeline`` needs all of them)."""

    video: Any
    encoder: Any
    purger: Any
    video_check: Any


def build_video_ports(
    settings: Settings,
    env: Mapping[str, str],
    client_factory: Callable[[Mapping[str, str]], Any] | None = None,
) -> VideoPorts | None:
    """The video sink (R2), encoder, purger and public check, or None when video is not wired
    (one log line says why). Never raises for configuration: a partial R2/purge set is the same
    unwired state with an error log, so page/file keep serving."""
    from .adapters.https_verify import HttpsVideoCheck
    from .adapters.r2_store import R2VideoSink, make_r2_client, purge_from_env
    from .adapters.s3_store import StorageConfigError
    from .video import SubprocessRunner, VideoEncoder

    log = logging.getLogger("artifact_service")
    if settings.fake_storage:
        log.info("video=off (fake storage)")
        return None
    try:
        client = (client_factory or make_r2_client)(env)
        purger = purge_from_env(env)
    except StorageConfigError as exc:
        log.error("video=off: %s; kind video answers kind_not_served", exc)
        return None
    if client is None and purger is None:
        log.info("video=off (R2 and the Cloudflare purge are not configured)")
        return None
    if client is None or purger is None:
        absent = "R2" if client is None else "the Cloudflare purge"
        log.error("video=off: %s is not configured but the other half is; kind video answers kind_not_served", absent)
        return None
    encoder = VideoEncoder(settings.resolved_video_work_root(), runner=SubprocessRunner())
    sink = R2VideoSink(client)
    log.info("video=on bucket=%s base=%s", sink.bucket, settings.video_base)
    return VideoPorts(sink, encoder, purger, HttpsVideoCheck())


def _run(settings: Settings) -> int:
    from .adapters import s3_store  # boto3-free until make_client has checked the credentials

    client = None
    if not settings.fake_storage:
        try:
            client = s3_store.make_client(os.environ, endpoint=settings.s3_endpoint)
        except s3_store.StorageConfigError as exc:
            print(f"artifact-service: storage not configured: {exc}", file=sys.stderr)
            return 2
    # The hub token: required with real storage, optional with the fake (then: no hubs). Checked
    # before NATS or the ledger is touched; the value never enters Settings, logs or errors.
    raw_token = os.environ.get(hubs_mod.HUB_TOKEN_ENV, "")
    hub_token = None
    if client is not None or raw_token.strip():
        try:
            hub_token = hubs_mod.check_token(raw_token)
        except hubs_mod.HubConfigError as exc:
            print(f"artifact-service: storage not configured: {exc}", file=sys.stderr)
            return 2
    logging.basicConfig(
        level=_log_level(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logscrub.install(os.environ)
    from .adapters.nats_bus import Runtime  # the first nats-py import
    from .fake_storage import MemoryStore, MemoryVerifier
    from .policy import ContentPolicy
    from .runtime import RuntimeRefused

    staging = None
    if client is None:
        store = MemoryStore()
        verifier = MemoryVerifier(store)
    else:
        from .adapters.https_verify import HttpsVerifier

        store = s3_store.S3Store(client)
        staging = s3_store.S3Staging(client)
        # minio-private has no anonymous read: it is verified by the service's own credential.
        verifier = s3_store.RoutingVerifier(
            HttpsVerifier(settings.public_base), s3_store.S3Verifier(client)
        )
    hubs = hubs_mod.StoreHubs(store, hub_token, settings.public_base) if hub_token else None
    ledger = ledger_mod.Ledger(settings.resolved_state_path())
    logging.getLogger("artifact_service").info(
        "staging=%s", staging.bucket if staging is not None else "off"
    )
    video = build_video_ports(settings, os.environ)
    runtime = Runtime(
        settings,
        ledger,
        store,
        verifier,
        ContentPolicy(),
        hubs=hubs,
        staging=staging,
        **(video._asdict() if video is not None else {}),
    )
    try:
        return asyncio.run(runtime.run())
    except RuntimeRefused as exc:
        logging.getLogger("artifact_service").error("%s", exc)
        return 3 if isinstance(exc, OverlapError) else 1
    finally:
        ledger.close()


def _retire_hubs(settings: Settings, apply: bool) -> int:
    from .adapters import s3_store

    try:
        store = s3_store.S3Store(s3_store.make_client(os.environ, endpoint=settings.s3_endpoint))
        hubs = hubs_mod.StoreHubs(store, os.environ.get(hubs_mod.HUB_TOKEN_ENV, ""), settings.public_base)
    except (s3_store.StorageConfigError, hubs_mod.HubConfigError) as exc:
        print(f"artifact-service: storage not configured: {exc}", file=sys.stderr)
        return 2
    _print(hubs.retire_stale(apply))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command and (args.status or args.dead_letters):
        parser.error(f"'{args.command}' cannot be combined with --status or --dead-letters")
    settings = Settings.from_env(fake_storage=args.fake_storage, state=args.state)
    if args.status or args.dead_letters:
        return _report(settings, args)
    if args.command == "run":
        return _run(settings)
    if args.command == "retire-hubs":
        return _retire_hubs(settings, args.apply)
    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
