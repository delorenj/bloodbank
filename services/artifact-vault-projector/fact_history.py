"""Sink-agnostic reader of recorded `project.artifact.published` facts.

A backfill for ANY artifact destination reads the same history the same way:
the facts exactly as they were received (verbatim envelopes), either from
Candystore's `raw` column (SELECT only) or from a JSONL file, reduced to the
newest fact per `artifact_id`. Nothing here knows about the vault: a later sink
(another durable, another destination) imports this module unchanged.

Why Candystore and not a JetStream replay: BLOODBANK_EVENTS keeps 7 days, and
re-emitting history onto the bus would fan out to every consumer.

Stdlib only. Never writes anywhere.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

PUBLISHED_TYPE = "bloodbank.project.artifact.published"
DEFAULT_PSQL = "docker exec -i candystore-postgres psql -U candystore -d candystore"
PSQL_ENV = "ARTIFACT_VAULT_FACTS_PSQL"
# The first published fact was recorded on 2026-11-14 (I-16); nothing earlier exists. The bound keeps the
# query on idx_events_type_time instead of walking the 43 GB events table (DW-37).
ERA_START = "2026-11-10"
# One SELECT, nothing interpolated: the type and the bound are constants of this module.
PUBLISHED_SQL = (
    f"select raw::text from events where type = '{PUBLISHED_TYPE}' and time >= '{ERA_START}' order by time, id"
)
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
QUERY_TIMEOUT_S = 300


class FactSourceError(RuntimeError):
    """The fact history could not be read (the caller exits 2, never reads it as empty)."""


def _parse_lines(lines) -> tuple[list[dict[str, Any]], int]:
    envelopes: list[dict[str, Any]] = []
    unreadable = 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            unreadable += 1
            continue
        if isinstance(doc, dict):
            envelopes.append(doc)
        else:
            unreadable += 1
    return envelopes, unreadable


def psql_prefix_from_env() -> list[str]:
    prefix = shlex.split(os.environ.get(PSQL_ENV, DEFAULT_PSQL))
    if prefix and prefix[0] == "docker" and not shutil.which("docker"):
        prefix[0] = "/usr/bin/docker"  # a stripped executor PATH
    return prefix


def read_candystore(
    psql_prefix: list[str] | str | None = None,
    run: Callable[..., Any] = subprocess.run,
    sql: str = PUBLISHED_SQL,
) -> tuple[list[dict[str, Any]], int]:
    """Every recorded published fact (verbatim `raw`), oldest first, and how many lines were unreadable."""
    if psql_prefix is None:
        prefix = psql_prefix_from_env()
    elif isinstance(psql_prefix, str):
        prefix = shlex.split(psql_prefix)
    else:
        prefix = list(psql_prefix)
    if not prefix:
        raise FactSourceError(f"{PSQL_ENV} is empty")
    try:
        proc = run([*prefix, "-At", "-v", "ON_ERROR_STOP=1", "-c", sql],
                   capture_output=True, text=True, timeout=QUERY_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FactSourceError(f"candystore query failed: {type(exc).__name__}: {exc}") from exc
    if proc.returncode != 0:
        raise FactSourceError(f"candystore query exited {proc.returncode}: {(proc.stderr or '').strip()[:200]}")
    return _parse_lines((proc.stdout or "").splitlines())


def read_jsonl(path: str | Path) -> tuple[list[dict[str, Any]], int]:
    """Facts from a JSONL file (one envelope per line)."""
    try:
        with open(path, encoding="utf-8") as handle:
            return _parse_lines(handle)
    except (OSError, UnicodeDecodeError) as exc:
        raise FactSourceError(f"cannot read facts file {path}: {exc}") from exc


def _fact_time(envelope: dict[str, Any]) -> datetime:
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
    origin = data.get("origin") if isinstance(data.get("origin"), dict) else {}
    for value in (envelope.get("time"), origin.get("published_at")):
        if isinstance(value, str) and value:
            text = value[:-1] + "+00:00" if value.endswith("Z") else value
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                continue
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


def artifact_id_of(envelope: dict[str, Any]) -> str | None:
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
    artifact = data.get("artifact") if isinstance(data.get("artifact"), dict) else {}
    value = artifact.get("artifact_id")
    return value if isinstance(value, str) and value else None


def newest_per_artifact(
    envelopes: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(newest, superseded): the newest fact of every artifact_id, oldest first,
    and every older fact of the same artifact_id.

    artifact_id is the LOCATION (host|project|url_date|name), and storage only
    holds the newest bytes of a location, so an older fact would describe bytes
    that no longer exist. Newest is by fact time (else origin.published_at),
    stable on ties (later in the source wins); a repeated event id is dropped.
    A fact with no artifact_id is its own group, so a malformed one still
    reaches the sink's validator.
    """
    seen_ids: set[str] = set()
    unique: list[dict[str, Any]] = []
    for env in envelopes:
        event_id = env.get("id")
        if isinstance(event_id, str):
            if event_id in seen_ids:
                continue
            seen_ids.add(event_id)
        unique.append(env)
    ordered = sorted(unique, key=_fact_time)  # stable
    latest: dict[str, dict[str, Any]] = {}
    superseded: list[dict[str, Any]] = []
    for env in ordered:
        event_id = env.get("id")
        group = artifact_id_of(env) or (f"event:{event_id}" if isinstance(event_id, str) else f"object:{id(env)}")
        previous = latest.get(group)
        if previous is not None:
            superseded.append(previous)
        latest[group] = env
    newest_ids = {id(env) for env in latest.values()}
    return [env for env in ordered if id(env) in newest_ids], superseded


def artifact_sql(artifact_id: str) -> str:
    """The published facts of ONE artifact_id, time-bounded. The id is checked against the uuid shape first, so
    nothing but [0-9a-f-] is ever interpolated."""
    if not isinstance(artifact_id, str) or not _UUID_RE.match(artifact_id):
        raise FactSourceError(f"not an artifact_id: {artifact_id!r}")
    return (
        f"select raw::text from events where type = '{PUBLISHED_TYPE}' and time >= '{ERA_START}' "
        f"and raw->'data'->'artifact'->>'artifact_id' = '{artifact_id}' order by time, id"
    )


def sha_history(envelopes: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """{manifest path: {sha256: bytes}} over every revision of the given facts (one artifact, or all of them for a
    sink that groups them itself). A file without a sha256 (an etag-only entry) cannot be matched and is skipped."""
    out: dict[str, dict[str, int]] = {}
    for env in envelopes:
        data = env.get("data") if isinstance(env.get("data"), dict) else {}
        artifact = data.get("artifact") if isinstance(data.get("artifact"), dict) else {}
        for item in artifact.get("files") or []:
            if not isinstance(item, dict):
                continue
            path, sha = item.get("path"), item.get("sha256")
            if isinstance(path, str) and isinstance(sha, str) and len(sha) == 64:
                out.setdefault(path, {})[sha] = int(item.get("bytes") or 0)
    return out


def artifact_shas(
    artifact_id: str,
    psql_prefix: list[str] | str | None = None,
    run: Callable[..., Any] = subprocess.run,
) -> dict[str, dict[str, int]]:
    """Every sha256 this artifact's facts ever listed per manifest path (one bounded Candystore SELECT)."""
    facts, _unreadable = read_candystore(psql_prefix, run, artifact_sql(artifact_id))
    return sha_history([f for f in facts if artifact_id_of(f) == artifact_id])
