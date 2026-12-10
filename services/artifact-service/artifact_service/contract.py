"""The artifact-service contract surface: validate a command, build its reply and its fact.

Everything here is pure. The wire rules live in ``services/agent-hooks/core/validate.py`` (the
one source of truth for ``bloodbank.project.artifact.*``); this module reuses them and never
re-implements a rule. Every envelope the service emits (reply, fact) is validated with
``validate_envelope`` before it leaves this module, so a bad envelope fails loudly here instead
of reaching the bus.

No share token ever leaves this module in an envelope: a share location carries
``share_token_sha256`` only (AD-19).
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import sys
import urllib.parse
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

# services/artifact-service/artifact_service/contract.py -> services/agent-hooks (precedent:
# services/artifact-sidecar/sidecar.py).
_HOOKS = Path(__file__).resolve().parents[2] / "agent-hooks"
if str(_HOOKS) not in sys.path:
    sys.path.insert(0, str(_HOOKS))

from core.validate import (  # noqa: E402
    PROJECT_ARTIFACT_CREATE_VIDEO_HOST,
    PROJECT_ARTIFACT_DELETE_TYPE,
    PROJECT_ARTIFACT_DELETED_TYPE,
    PROJECT_ARTIFACT_PUBLISHED_MAX_FILES,
    PROJECT_ARTIFACT_PUBLISHED_NAMESPACE,
    ContractViolation,
    EnvelopeInvalid,
    SchemaUnavailable,
    ValidationUnavailable,
    project_artifact_create_host,
    project_artifact_create_idempotency_key,
    project_artifact_delete_idempotency_key,
    project_artifact_idempotency_key,
    project_artifact_location,
    project_artifact_manifest_sha256,
    project_artifact_published_ids,
    validate_envelope,
)

VIDEO_HOST = PROJECT_ARTIFACT_CREATE_VIDEO_HOST  # kind video/gallery lives on R2 (story 3.1)

__all__ = [
    "VIDEO_HOST",
    "ContractViolation",
    "EnvelopeInvalid",
    "SchemaUnavailable",
    "ValidationUnavailable",
    "CommandView",
    "DeleteView",
    "FileSpec",
    "Recovered",
    "COMMAND_TYPE",
    "FACT_TYPE",
    "DELETE_TYPE",
    "DELETED_TYPE",
    "COMMAND_SUBJECT",
    "DELETE_SUBJECT",
    "REPLY_SUBJECT",
    "DELETE_REPLY_SUBJECT",
    "SERVICE",
    "SERVICE_ACTOR",
    "DEFAULT_PUBLIC_BASE",
    "DEFAULT_VIDEO_BASE",
    "MAX_FACT_FILES",
    "build_delete_reply",
    "deleted_fact_id",
    "build_deleted_fact",
    "build_fact",
    "head_identity",
    "build_reply",
    "cap_files",
    "content_type_for",
    "dumps",
    "entry_url",
    "fact_event_id",
    "head_meta_sha256",
    "iso",
    "parse_time",
    "recover_ids",
    "validate_command",
    "validate_delete",
    "video_object_url",
]

COMMAND_TYPE = "bloodbank.project.artifact.create"
FACT_TYPE = "bloodbank.project.artifact.published"
DELETE_TYPE = PROJECT_ARTIFACT_DELETE_TYPE
DELETED_TYPE = PROJECT_ARTIFACT_DELETED_TYPE
COMMAND_SUBJECT = "bloodbank.cmd.project.artifact.create"
DELETE_SUBJECT = "bloodbank.cmd.project.artifact.delete"
REPLY_SUBJECT = "bloodbank.rpy.project.artifact.create"
DELETE_REPLY_SUBJECT = "bloodbank.rpy.project.artifact.delete"
SERVICE = "artifact-service"
SOURCE = "urn:33god:service:artifact-service"
SERVICE_ACTOR = {
    "type": "service",
    "agent_id": "bloodbank.service.artifact-service",
    "cli": None,
    "provider": None,
    "model": None,
}
DEFAULT_PUBLIC_BASE = "https://s3.delo.sh"
DEFAULT_VIDEO_BASE = "https://v.delo.sh"  # where r2-video pages are served (story 3.2: the entry URL)
MAX_FACT_FILES = PROJECT_ARTIFACT_PUBLISHED_MAX_FILES  # 255
SHARE_PLACEHOLDER = "<share-token>"

_GENERIC_ERRORS = {
    "rejected": "the command was refused",
    "failed": "the command could not be completed; resend it to retry",
}
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_SLUG_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")
_ORDERING_RE = re.compile(r"project:([a-z0-9]([a-z0-9-]*[a-z0-9])?)")
_TEXT_TYPES = frozenset(
    {
        "application/json",
        "application/javascript",
        "application/xml",
        "application/xhtml+xml",
        "application/x-yaml",
        "image/svg+xml",
    }
)
_REPLY_ARTIFACT_STATES = frozenset({"accepted", "published", "duplicate", "superseded"})
_DELETE_ARTIFACT_STATES = frozenset({"deleted", "absent", "superseded"})


# --------------------------------------------------------------------------- helpers


def iso(moment: datetime) -> str:
    """RFC 3339 UTC with a trailing Z (the contract's time format)."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: str) -> datetime:
    """An RFC 3339 string as an aware UTC datetime. Raises ContractViolation when it is not one."""
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        raise ContractViolation(f"not an RFC 3339 date-time: {value!r}") from None


def dumps(envelope: dict) -> str:
    """The one serialization a reply or fact is stored and sent in (compact, sorted keys)."""
    return json.dumps(envelope, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def content_type_for(media_type: str) -> str:
    """Content-Type for a stored object: text types carry charset=utf-8 (bytes stay verbatim)."""
    bare = media_type.split(";")[0].strip().lower()
    if bare.startswith("text/") or bare in _TEXT_TYPES or bare.endswith(("+json", "+xml")):
        return f"{bare}; charset=utf-8"
    return bare


def video_object_url(video_base: str, key: str) -> str:
    """Public URL of an r2-video object key (``<token>/<path>``) under ``video_base``."""
    return f"{video_base.rstrip('/')}/" + "/".join(urllib.parse.quote(p) for p in key.split("/"))


def entry_url(
    public_base: str, view: "CommandView", video_base: str = DEFAULT_VIDEO_BASE
) -> str | None:
    """Deterministic public URL of a minio-projects entry file, or of an r2-video page
    (``<video_base>/<token>/<name>``); ``None`` for minio-share (a share link is a bearer secret
    and never travels) and for minio-private (no URL at all)."""
    if view.host == VIDEO_HOST:
        return f"{video_base.rstrip('/')}/{view.prefix}{urllib.parse.quote(view.name)}"
    if view.host != "minio-projects":
        return None
    parts = [view.slug, view.url_date, view.name, *view.entry.split("/")]
    return f"{public_base.rstrip('/')}/projects/" + "/".join(urllib.parse.quote(p) for p in parts)


def head_meta_sha256(data: dict) -> str:
    """sha256 of the metadata the location head tracks (AD-5): entry, title, every media_type
    and options.index. Same bytes with changed metadata must be applied, not deduped."""
    artifact = data["artifact"]
    options = data.get("options") or {}
    meta = {
        "entry": artifact["entry"],
        "title": artifact.get("title") or None,
        "media_types": sorted([item["path"], item["media_type"]] for item in artifact["files"]),
        "index": options.get("index", True),
    }
    blob = json.dumps(meta, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def cap_files(files: list[dict], entry_path: str | None = None) -> list[dict]:
    """The published fact holds at most 255 files: keep the entry file, then the rest in path
    order, re-sorted by path (same rule as the artifacts client's ``bus.cap_files``)."""
    files = sorted(files, key=lambda f: f["path"])
    if len(files) <= MAX_FACT_FILES:
        return files
    head = [f for f in files if f["path"] == entry_path][:1]
    rest = [f for f in files if f not in head]
    return sorted(head + rest[: MAX_FACT_FILES - len(head)], key=lambda f: f["path"])


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, SHARE_PLACEHOLDER)
    return text


def _uuid_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and _UUID_RE.fullmatch(value) else None


# --------------------------------------------------------------------------- command view


@dataclass(frozen=True)
class FileSpec:
    path: str
    sha256: str
    bytes: int
    media_type: str
    encoding: str | None = None  # inline
    data: str | None = field(default=None, repr=False)  # inline payload: content, never logged
    ref: str | None = None  # "sha256:<hex>" claim check


@dataclass(frozen=True)
class CommandView:
    """What the pipeline needs from a validated command. Never log or persist one whole: it
    holds inline bytes and the share token."""

    command_id: str
    correlation_id: str
    slug: str
    project_name: str
    host: str
    kind: str
    name: str
    title: str | None
    entry: str
    url_date: str | None
    location: str
    artifact_id: str
    idempotency_key: str
    manifest_sha256: str
    meta_sha256: str
    requested_at: datetime
    files: tuple[FileSpec, ...]
    bytes_total: int
    index: bool
    allow_link: tuple[str, ...]
    origin: dict
    actor: dict
    audience: str
    share_token_sha256: str | None
    prefix: str  # storage key prefix, trailing "/" (minio-share: starts with the token; minio-private: <slug>/<name>/)
    share_token: str | None = field(default=None, repr=False)
    video: dict | None = field(default=None, repr=False)  # artifact.video options (r2-video only)
    items: tuple[dict, ...] | None = field(default=None, repr=False)  # artifact.items (kind gallery only)

    @classmethod
    def from_envelope(cls, envelope: dict) -> "CommandView":
        data = envelope["data"]
        artifact = data["artifact"]
        slug = data["project"]["slug"]
        host = project_artifact_create_host(artifact)  # derived from audience and kind, never sent
        token = artifact.get("share_token") if host == "minio-share" else None
        token_sha = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else None
        url_date = artifact.get("url_date")
        wire_location = project_artifact_location(host, slug, url_date, artifact["name"], token_sha)
        artifact_id = str(uuid.uuid5(PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, wire_location))
        # The ordering key (lock, head, watermark, head_seq) names what is physically addressed.
        # For a share that is token + name: the storage prefix has no slug, so `--share-token T`
        # from another project is the same URL and must be ordered against the same head. The wire
        # ids (artifact_id, idempotency_key) keep the AD-5 formula, slug included.
        # The same holds for r2-video (story 3.3): one name is one URL under token authority, so
        # the slug must not split its head and two slugs sending one name serialize on one lock.
        if host == "minio-share":
            location = f"minio-share|{token_sha}|{artifact['name']}"
        elif host == PROJECT_ARTIFACT_CREATE_VIDEO_HOST:
            location = f"{PROJECT_ARTIFACT_CREATE_VIDEO_HOST}|{artifact['name']}"
        else:
            location = wire_location
        if host == "minio-projects":
            prefix = f"{slug}/{url_date}/{artifact['name']}/"
        elif host == PROJECT_ARTIFACT_CREATE_VIDEO_HOST:
            prefix = f"{artifact['video']['token']}/"  # R2 video/<token>/<name>
        elif host == "minio-private":
            prefix = f"{slug}/{artifact['name']}/"  # artifact-private/<slug>/<name>/ (no date)
        else:
            prefix = f"{token}/{artifact['name']}/"
        files = []
        for item in artifact["files"]:
            inline = item.get("inline")
            files.append(
                FileSpec(
                    path=item["path"],
                    sha256=item["sha256"],
                    bytes=item["bytes"],
                    media_type=item["media_type"],
                    encoding=inline["encoding"] if inline else None,
                    data=inline["data"] if inline else None,
                    ref=item.get("ref"),
                )
            )
        options = data.get("options") or {}
        return cls(
            command_id=envelope["command_id"],
            correlation_id=envelope["correlationid"],
            slug=slug,
            project_name=data["project"]["name"],
            host=host,
            kind=artifact["kind"],
            name=artifact["name"],
            title=(artifact.get("video") or {}).get("title") or artifact.get("title"),
            entry=artifact["entry"],
            url_date=url_date,
            location=location,
            artifact_id=artifact_id,
            idempotency_key=envelope["idempotency_key"],
            manifest_sha256=artifact["manifest_sha256"],
            meta_sha256=head_meta_sha256(data),
            requested_at=parse_time(data["origin"]["requested_at"]),
            files=tuple(files),
            bytes_total=sum(f.bytes for f in files),
            index=options.get("index", True),
            allow_link=tuple(options.get("allow_link", ())),
            origin=copy.deepcopy(data["origin"]),
            actor=copy.deepcopy(envelope["actor"]),
            audience=artifact["audience"],
            share_token_sha256=token_sha,
            prefix=prefix,
            share_token=token,
            video=copy.deepcopy(artifact["video"]) if host == VIDEO_HOST else None,
            items=tuple(copy.deepcopy(artifact["items"])) if artifact["kind"] == "gallery" else None,
        )

    @property
    def secrets(self) -> tuple[str, ...]:
        return (self.share_token,) if self.share_token else ()

    def with_identity(self, slug: str, project_name: str, artifact_id: str) -> "CommandView":
        """This command applied to a location that already has an identity (the ledger's head): the
        artifact id, project slug and project name of the fact and reply come from the location, never
        from the project that happens to send. ``idempotency_key`` stays the command's own (a reply
        answers the key it was sent)."""
        return replace(self, slug=slug, project_name=project_name, artifact_id=artifact_id)

    @property
    def dedupe_key(self) -> str:
        """The key the location head compares to answer ``duplicate`` (AD-5).

        page, file, folder and share: the ``idempotency_key``. r2-video (video, gallery): the same
        formula with ``video.token`` left out of the options, besides ``token_source``. The service
        owns the token (story 3.3): a rerun of unchanged content that sent another token (``--new``,
        or a client whose R2 lookup failed and minted one) is the same content at the same name, so
        it must not be built again. The wire ``idempotency_key`` is untouched (it is the command's
        own and the validator recomputes it); this key is service-internal and only ever stored in
        the location head. The token still decides WHERE: the duplicate check reads the stored
        objects under the bound token, whose page names its own URL."""
        if self.host == "minio-share":
            # The same formula as the wire key, over the slug the view NOW carries: a share claimed by
            # its location's first project (``with_identity``) compares equal to that project's head key.
            return project_artifact_idempotency_key(
                self.host, self.slug, None, self.name, self.manifest_sha256, self.share_token_sha256
            )
        if self.host != VIDEO_HOST or self.video is None:
            return self.idempotency_key
        options: dict = {"video": {k: v for k, v in self.video.items() if k not in ("token", "token_source")}}
        if self.kind == "gallery":
            options["items"] = list(self.items or ())
        blob = json.dumps(options, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        options_sha = hashlib.sha256(blob.encode("utf-8")).hexdigest()
        location = project_artifact_location(self.host, self.slug, None, self.name)
        return str(uuid.uuid5(PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, f"{location}|{self.manifest_sha256}|{options_sha}"))


def head_identity(head: dict | None) -> tuple[str, str, str] | None:
    """``(slug, project_name, artifact_id)`` the ledger holds for a location, or None when there is no
    head or it predates the identity columns and could not be recovered (the command's own identity
    then stands, as it always did)."""
    if not head:
        return None
    slug, name, artifact_id = head.get("slug"), head.get("project_name"), head.get("artifact_id")
    if isinstance(slug, str) and isinstance(name, str) and isinstance(artifact_id, str) and slug and name and artifact_id:
        return slug, name, artifact_id
    return None


MAX_URL_CHARS = 2048  # the reply and fact schemas' https_url limit (the command schema has none)


def validate_command(
    envelope: object,
    public_base: str = DEFAULT_PUBLIC_BASE,
    video_base: str = DEFAULT_VIDEO_BASE,
) -> CommandView:
    """Validate an ``artifact.create`` command (stdlib contract + JSON Schema) and return its view.

    Raises ContractViolation / EnvelopeInvalid for a command the contract refuses, and
    ValidationUnavailable when the validator itself cannot run (a transient, not a refusal).
    """
    if not isinstance(envelope, dict):
        raise ContractViolation(f"envelope must be an object, got {type(envelope).__name__}")
    if envelope.get("type") != COMMAND_TYPE or envelope.get("kind") != "command":
        raise ContractViolation(f"not a {COMMAND_TYPE} command")
    try:
        validate_envelope(envelope)
        view = CommandView.from_envelope(envelope)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ContractViolation(f"malformed command ({type(exc).__name__})") from None
    # The entry URL is percent-encoded into the reply and the fact; a path that quotes past the
    # URL limit could never be answered, so it is refused here, before anything is written.
    url = entry_url(public_base, view, video_base)
    if url is not None and len(url) > MAX_URL_CHARS:
        raise ContractViolation(f"the entry URL is longer than {MAX_URL_CHARS} characters")
    return view


@dataclass(frozen=True)
class Recovered:
    """The ids that survive even when a command is refused: enough to answer it."""

    command_id: str
    idempotency_key: str
    slug: str
    correlation_id: str
    actor: dict | None
    secrets: tuple[str, ...]
    type: str = COMMAND_TYPE  # which command it was: the answer goes out in that command's reply shape


def recover_ids(envelope: object) -> Recovered | None:
    """command_id, idempotency_key and slug from a possibly-broken command, or None when any
    of them cannot be recovered (then the command is acked and nothing is answered)."""
    if not isinstance(envelope, dict):
        return None
    command_id = _uuid_or_none(envelope.get("command_id")) or _uuid_or_none(envelope.get("id"))
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    slug = project.get("slug")
    if not (isinstance(slug, str) and len(slug) <= 64 and _SLUG_RE.fullmatch(slug)):
        bucket = _ORDERING_RE.fullmatch(str(envelope.get("ordering_key")))
        slug = bucket.group(1) if bucket and len(bucket.group(1)) <= 64 else None
    key = _uuid_or_none(envelope.get("idempotency_key"))
    if key is None:
        derive = (
            project_artifact_delete_idempotency_key
            if envelope.get("type") == DELETE_TYPE
            else project_artifact_create_idempotency_key
        )
        try:
            key = derive(data)
        except (KeyError, TypeError, AttributeError, ValueError):  # ValueError: lone surrogates
            key = None
    if not (command_id and slug and key):
        return None
    actor = envelope.get("actor")
    if not (
        isinstance(actor, dict)
        and isinstance(actor.get("type"), str)
        and isinstance(actor.get("agent_id"), str)
        and actor["type"]
        and actor["agent_id"]
    ):
        actor = None
    artifact = data.get("artifact") if isinstance(data.get("artifact"), dict) else {}
    token = artifact.get("share_token")
    return Recovered(
        command_id=command_id,
        idempotency_key=key,
        slug=slug,
        correlation_id=_uuid_or_none(envelope.get("correlationid")) or command_id,
        actor=copy.deepcopy(actor) if actor else None,
        secrets=(token,) if isinstance(token, str) and token else (),
        type=DELETE_TYPE if envelope.get("type") == DELETE_TYPE else COMMAND_TYPE,
    )


# --------------------------------------------------------------------------- reply


def _reply_artifact(view: CommandView, public_base: str, video_base: str = DEFAULT_VIDEO_BASE) -> dict:
    artifact = {
        "artifact_id": view.artifact_id,
        "host": view.host,
        "kind": view.kind,
        "name": view.name,
        "file_count": len(view.files),
        "bytes_total": view.bytes_total,
        "manifest_sha256": view.manifest_sha256,
    }
    if view.host == "minio-projects":
        artifact["url_date"] = view.url_date
        artifact["entry_url"] = entry_url(public_base, view)
    elif view.host == VIDEO_HOST:
        artifact["entry_url"] = entry_url(public_base, view, video_base)
    elif view.host == "minio-share":
        artifact["share_token_sha256"] = view.share_token_sha256
    return artifact


def build_reply(
    *,
    command_id: str,
    idempotency_key: str,
    slug: str,
    state: str,
    now: datetime,
    correlation_id: str | None = None,
    actor: dict | None = None,
    view: CommandView | None = None,
    public_base: str = DEFAULT_PUBLIC_BASE,
    event_ids: list[str] | None = None,
    indexes: dict | None = None,
    error: dict | None = None,
    secrets: tuple[str, ...] = (),
    video_base: str = DEFAULT_VIDEO_BASE,
    url_changed: bool = False,
) -> dict:
    """A reply envelope, validated before it is returned.

    ``url_changed`` (story 3.3) says the service kept a different video token than the command
    sent; it is carried only by a reply that has an r2-video artifact.

    A rejected/failed reply whose detailed message fails validation (a path or share link in
    the text) falls back to a generic message instead of raising: the client must still get
    an answer.
    """
    data: dict = {
        "schema_version": 1,
        "command_id": command_id,
        "idempotency_key": idempotency_key,
        "state": state,
    }
    if state in _REPLY_ARTIFACT_STATES:
        if view is None:
            raise ValueError(f"a {state!r} reply needs the command view")
        data["artifact"] = _reply_artifact(view, public_base, video_base)
        if url_changed and view.host == VIDEO_HOST:
            data["url_changed"] = True
    if event_ids:
        data["event_ids"] = list(event_ids)
    if indexes:
        data["indexes"] = dict(indexes)

    base = {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        "source": SOURCE,
        "type": COMMAND_TYPE,
        "subject": "bloodbank.rpy.project.artifact.create",
        "time": iso(now),
        "datacontenttype": "application/json",
        "dataschema": f"apicurio://holyfields/{COMMAND_TYPE}/versions/1",
        "correlationid": correlation_id or command_id,
        "causationid": command_id,
        "producer": SERVICE,
        "service": SERVICE,
        "domain": "project",
        "kind": "reply",
        "schemaref": f"{COMMAND_TYPE}.v1",
        "ordering_key": f"project:{slug}",
    }

    return _finish_reply(base, data, state, actor, error, secrets)


def _finish_reply(
    base: dict, data: dict, state: str, actor: dict | None, error: dict | None, secrets: tuple[str, ...]
) -> dict:
    """Validate a reply under the command's actor, then under the service's; a refused detailed
    error text falls back to a generic one (the client must still get an answer)."""
    attempts: list[tuple[dict, dict | None]] = []
    if error is not None:
        generic = _GENERIC_ERRORS.get(state, _GENERIC_ERRORS["failed"])
        message = _scrub(str(error.get("message") or ""), secrets)[:1000].strip() or generic
        retryable = bool(error.get("retryable", state == "failed"))
        for text in (message, generic):
            for who in (actor, SERVICE_ACTOR) if actor else (SERVICE_ACTOR,):
                attempts.append((who, {"code": error["code"], "message": text, "retryable": retryable}))
    else:
        for who in (actor, SERVICE_ACTOR) if actor else (SERVICE_ACTOR,):
            attempts.append((who, None))

    last: Exception | None = None
    for who, err in attempts:
        envelope = {**base, "actor": copy.deepcopy(who), "data": {**data}}
        if err is not None:
            envelope["data"]["error"] = err
        try:
            validate_envelope(envelope)
            return envelope
        except SchemaUnavailable:
            raise  # the checker's own fault, the same for every actor: transient, never a refusal
        except (ContractViolation, EnvelopeInvalid) as exc:
            last = exc
    assert last is not None
    raise last


# --------------------------------------------------------------------------- fact


def _fact_data(
    view: CommandView,
    published_at: str,
    public_base: str,
    video_base: str = DEFAULT_VIDEO_BASE,
    outputs: list[dict] | None = None,
) -> dict:
    if view.host == VIDEO_HOST:
        if not outputs:
            raise ValueError("an r2-video fact is built over the encoded outputs")
        # What the service wrote and verified, not what the client sent (the source is gone).
        listed = [
            {"path": o["path"], "sha256": o["sha256"], "bytes": o["bytes"], "media_type": o["media_type"]}
            for o in outputs
        ]
        entry_path = view.name
    else:
        listed = [
            {"path": f.path, "sha256": f.sha256, "bytes": f.bytes, "media_type": f.media_type}
            for f in view.files
        ]
        entry_path = view.entry
    files = cap_files(listed, entry_path)
    artifact: dict = {
        "artifact_id": view.artifact_id,
        "name": view.name,
        "kind": view.kind,
        "host": view.host,
    }
    if view.title:
        artifact["title"] = view.title
    if view.host == "minio-projects":
        artifact["url_date"] = view.url_date
        artifact["entry_url"] = entry_url(public_base, view)
    elif view.host == VIDEO_HOST:
        artifact["entry_url"] = entry_url(public_base, view, video_base)
    elif view.host == "minio-share":
        artifact["share_token_sha256"] = view.share_token_sha256
    artifact["files"] = files
    artifact["file_count"] = len(files)
    artifact["bytes_total"] = sum(f["bytes"] for f in files)
    artifact["manifest_sha256"] = project_artifact_manifest_sha256(files)

    origin = {
        "basis": "artifact_service",
        "tool": view.origin["tool"],
        "machine": view.origin["machine"],
    }
    if "agent" in view.origin:
        origin["agent"] = copy.deepcopy(view.origin["agent"])
    origin["published_at"] = published_at
    return {
        "schema_version": 1,
        "project": {"slug": view.slug, "name": view.project_name},
        "artifact": artifact,
        "origin": origin,
    }


def fact_event_id(
    view: CommandView,
    public_base: str = DEFAULT_PUBLIC_BASE,
    video_base: str = DEFAULT_VIDEO_BASE,
    outputs: list[dict] | None = None,
) -> str:
    """The id of the fact this command publishes (== idempotency_key unless the file list is capped;
    for r2-video it covers the OUTPUT manifest, so it is never the idempotency_key)."""
    data = _fact_data(view, "1970-01-01T00:00:00Z", public_base, video_base, outputs)
    return project_artifact_published_ids(data)[1]


def build_fact(
    view: CommandView,
    *,
    now: datetime,
    public_base: str = DEFAULT_PUBLIC_BASE,
    video_base: str = DEFAULT_VIDEO_BASE,
    outputs: list[dict] | None = None,
) -> dict:
    """The ``project.artifact.published`` fact for a command, validated. Its id is the event id
    (``Nats-Msg-Id``); causation is the command. ``outputs`` (``{path, sha256, bytes, media_type}``)
    is the file list of an r2-video fact."""
    data = _fact_data(view, iso(now), public_base, video_base, outputs)
    _, event_id = project_artifact_published_ids(data)
    envelope = {
        "specversion": "1.0",
        "id": event_id,
        "source": SOURCE,
        "type": FACT_TYPE,
        "subject": "bloodbank.evt.project.artifact.published",
        "time": iso(now),
        "datacontenttype": "application/json",
        "dataschema": f"apicurio://holyfields/{FACT_TYPE}/versions/1",
        "correlationid": view.correlation_id,
        "causationid": view.command_id,
        "producer": SERVICE,
        "service": SERVICE,
        "domain": "project",
        "kind": "event",
        "schemaref": f"{FACT_TYPE}.v1",
        "actor": copy.deepcopy(SERVICE_ACTOR),
        "ordering_key": f"project:{view.slug}",
        "data": data,
    }
    validate_envelope(envelope)
    return envelope


# --------------------------------------------------------------------------- delete (story 5.3)


@dataclass(frozen=True)
class DeleteView:
    """What the pipeline needs from a validated ``artifact.delete`` command. Never log or persist
    one whole: it holds the share token."""

    command_id: str
    correlation_id: str
    slug: str
    project_name: str
    host: str
    name: str
    url_date: str | None
    location: str  # the internal ordering location: the same string create's view computes
    wire_location: str  # the AD-5 location the artifact_id and the idempotency_key are made of
    artifact_id: str
    idempotency_key: str
    requested_at: datetime
    origin: dict
    actor: dict
    share_token_sha256: str | None
    prefix: str | None  # storage key prefix of a MinIO host, trailing "/"; None for r2-video
    share_token: str | None = field(default=None, repr=False)

    @classmethod
    def from_envelope(cls, envelope: dict) -> "DeleteView":
        data = envelope["data"]
        artifact = data["artifact"]
        slug = data["project"]["slug"]
        host = artifact["host"]
        name = artifact["name"]
        token = artifact.get("share_token") if host == "minio-share" else None
        token_sha = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else None
        url_date = artifact.get("url_date")
        wire_location = project_artifact_location(host, slug, url_date, name, token_sha)
        artifact_id = str(uuid.uuid5(PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, wire_location))
        # The same ordering location create uses, so a delete and a create of one URL serialize on
        # one lock and compare against one head and one watermark.
        if host == "minio-share":
            location = f"minio-share|{token_sha}|{name}"
            prefix: str | None = f"{token}/{name}/"
        elif host == VIDEO_HOST:
            location = f"{VIDEO_HOST}|{name}"
            prefix = None
        elif host == "minio-projects":
            location = wire_location
            prefix = f"{slug}/{url_date}/{name}/"
        else:
            location = wire_location
            prefix = f"{slug}/{name}/"
        return cls(
            command_id=envelope["command_id"],
            correlation_id=envelope["correlationid"],
            slug=slug,
            project_name=data["project"]["name"],
            host=host,
            name=name,
            url_date=url_date,
            location=location,
            wire_location=wire_location,
            artifact_id=artifact_id,
            idempotency_key=envelope["idempotency_key"],
            requested_at=parse_time(data["origin"]["requested_at"]),
            origin=copy.deepcopy(data["origin"]),
            actor=copy.deepcopy(envelope["actor"]),
            share_token_sha256=token_sha,
            prefix=prefix,
            share_token=token,
        )

    @property
    def secrets(self) -> tuple[str, ...]:
        return (self.share_token,) if self.share_token else ()

    def with_identity(self, slug: str, project_name: str, artifact_id: str) -> "DeleteView":
        """This delete applied to the identity the ledger holds for its location: the deleted fact and
        the reply carry the artifact id of the fact they retire, and the slug that id is made of."""
        wire = project_artifact_location(self.host, slug, self.url_date, self.name, self.share_token_sha256)
        return replace(self, slug=slug, project_name=project_name, artifact_id=artifact_id, wire_location=wire)


def validate_delete(envelope: object) -> DeleteView:
    """Validate an ``artifact.delete`` command (stdlib contract + JSON Schema) and return its view.

    Raises ContractViolation / EnvelopeInvalid for a command the contract refuses, and
    ValidationUnavailable when the validator itself cannot run (a transient, not a refusal).
    """
    if not isinstance(envelope, dict):
        raise ContractViolation(f"envelope must be an object, got {type(envelope).__name__}")
    if envelope.get("type") != DELETE_TYPE or envelope.get("kind") != "command":
        raise ContractViolation(f"not a {DELETE_TYPE} command")
    try:
        validate_envelope(envelope)
        return DeleteView.from_envelope(envelope)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ContractViolation(f"malformed command ({type(exc).__name__})") from None


def build_delete_reply(
    *,
    command_id: str,
    idempotency_key: str,
    slug: str,
    state: str,
    now: datetime,
    correlation_id: str | None = None,
    actor: dict | None = None,
    view: DeleteView | None = None,
    objects_deleted: int = 0,
    event_ids: list[str] | None = None,
    error: dict | None = None,
    secrets: tuple[str, ...] = (),
) -> dict:
    """A delete reply envelope (same type as the command, ``kind reply``), validated before it is
    returned. ``artifact`` is present for deleted, absent and superseded; ``event_ids`` exactly
    for deleted. A refused detailed error text falls back to a generic one."""
    data: dict = {
        "schema_version": 1,
        "command_id": command_id,
        "idempotency_key": idempotency_key,
        "state": state,
    }
    if state in _DELETE_ARTIFACT_STATES:
        if view is None:
            raise ValueError(f"a {state!r} reply needs the command view")
        artifact: dict = {
            "artifact_id": view.artifact_id,
            "host": view.host,
            "name": view.name,
        }
        if view.host == "minio-projects":
            artifact["url_date"] = view.url_date
        elif view.host == "minio-share":
            artifact["share_token_sha256"] = view.share_token_sha256
        artifact["objects_deleted"] = int(objects_deleted)
        data["artifact"] = artifact
    if event_ids:
        data["event_ids"] = list(event_ids)
    base = {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        "source": SOURCE,
        "type": DELETE_TYPE,
        "subject": DELETE_REPLY_SUBJECT,
        "time": iso(now),
        "datacontenttype": "application/json",
        "dataschema": f"apicurio://holyfields/{DELETE_TYPE}/versions/1",
        "correlationid": correlation_id or command_id,
        "causationid": command_id,
        "producer": SERVICE,
        "service": SERVICE,
        "domain": "project",
        "kind": "reply",
        "schemaref": f"{DELETE_TYPE}.v1",
        "ordering_key": f"project:{slug}",
    }
    return _finish_reply(base, data, state, actor, error, secrets)


def deleted_fact_id(idempotency_key: str) -> str:
    """The id of the fact a delete command commits: one command, one fact, deterministic."""
    return str(uuid.uuid5(PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, f"{idempotency_key}|deleted"))


def build_deleted_fact(view: DeleteView, *, now: datetime, objects_deleted: int) -> dict:
    """The ``project.artifact.deleted`` fact for a delete command, validated. Carries no URL, token
    or path; causation is the command."""
    artifact: dict = {"artifact_id": view.artifact_id, "host": view.host, "name": view.name}
    if view.host == "minio-projects":
        artifact["url_date"] = view.url_date
    elif view.host == "minio-share":
        artifact["share_token_sha256"] = view.share_token_sha256
    artifact["objects_deleted"] = int(objects_deleted)
    origin = {"basis": "artifact_service", "tool": view.origin["tool"], "machine": view.origin["machine"]}
    if "agent" in view.origin:
        origin["agent"] = copy.deepcopy(view.origin["agent"])
    origin["deleted_at"] = iso(now)
    envelope = {
        "specversion": "1.0",
        "id": deleted_fact_id(view.idempotency_key),
        "source": SOURCE,
        "type": DELETED_TYPE,
        "subject": "bloodbank.evt.project.artifact.deleted",
        "time": iso(now),
        "datacontenttype": "application/json",
        "dataschema": f"apicurio://holyfields/{DELETED_TYPE}/versions/1",
        "correlationid": view.correlation_id,
        "causationid": view.command_id,
        "producer": SERVICE,
        "service": SERVICE,
        "domain": "project",
        "kind": "event",
        "schemaref": f"{DELETED_TYPE}.v1",
        "actor": copy.deepcopy(SERVICE_ACTOR),
        "ordering_key": f"project:{view.slug}",
        "data": {
            "schema_version": 1,
            "project": {"slug": view.slug, "name": view.project_name},
            "artifact": artifact,
            "origin": origin,
        },
    }
    validate_envelope(envelope)
    return envelope
