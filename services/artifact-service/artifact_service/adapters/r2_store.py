"""The one R2 writer (story 3.3): the ``VideoSink`` over bucket ``video``, and the Cloudflare cache purge.

Layout is the legacy ``video.py`` one, so nothing already published moves: bucket ``video``, page
key ``<token>/<name>``, media key ``<token>/<name>-<sha10>.<ext>``, no key prefix. Every object is
put with ``ContentType``, ``CacheControl``, ``ContentDisposition: inline`` and the sha256 of its
bytes as object metadata, so the pipeline's duplicate check and post-write verify answer from a
``head_object`` and never read a multi-GB video back.

Credentials come from the environment (the unit's ``op run`` resolves them from ``op://`` refs) and
live only in the boto3 client and the purge object: never in ``Settings``, logs or errors. boto3 is
imported lazily and only here; tests drive the sink with a fake client.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from .s3_store import StorageConfigError, _error_code

__all__ = [
    "BUCKET",
    "CF_PURGE_TOKEN_ENV",
    "CF_ZONE_ID_ENV",
    "MULTIPART_BYTES",
    "PURGE_BATCH",
    "R2_ACCESS_KEY_ENV",
    "R2_ENDPOINT_ENV",
    "R2_SECRET_KEY_ENV",
    "CloudflarePurge",
    "PurgeError",
    "R2VideoSink",
    "make_r2_client",
    "purge_from_env",
]

BUCKET = "video"
R2_ACCESS_KEY_ENV = "ARTIFACT_SERVICE_R2_ACCESS_KEY"
R2_SECRET_KEY_ENV = "ARTIFACT_SERVICE_R2_SECRET_KEY"
R2_ENDPOINT_ENV = "ARTIFACT_SERVICE_R2_ENDPOINT"
CF_PURGE_TOKEN_ENV = "ARTIFACT_SERVICE_CF_PURGE_TOKEN"
CF_ZONE_ID_ENV = "ARTIFACT_SERVICE_CF_ZONE_ID"

PART_BYTES = 64 * 1024 * 1024  # the multipart threshold and part size (legacy video.py's TransferConfig)
MULTIPART_BYTES = PART_BYTES  # at or above this a put is multipart
PURGE_BATCH = 30  # the Cloudflare API takes at most 30 URLs per purge_cache call
PURGE_API = "https://api.cloudflare.com/client/v4/zones/{zone}/purge_cache"
USER_AGENT = "artifact-service/1"  # Cloudflare answers the default urllib agent with error 1010

_MISSING_CODES = frozenset({"NoSuchKey", "NotFound", "404"})
_TOKEN = re.compile(r"[0-9a-f]{16,64}")


class PurgeError(Exception):
    """A Cloudflare purge call failed (the message never carries the token or the zone)."""


# --------------------------------------------------------------------------- sink


class R2VideoSink:
    """``VideoSink`` over an S3 client pointed at R2 (boto3 in production, a fake in tests)."""

    def __init__(self, client: Any, bucket: str = BUCKET, transfer_config: Any = None) -> None:
        self._client = client
        self.bucket = bucket
        self._transfer_config = transfer_config

    def _transfer(self) -> Any:
        if self._transfer_config is None:
            from boto3.s3.transfer import TransferConfig  # noqa: PLC0415  (lazy: only a big file needs it)

            self._transfer_config = TransferConfig(
                multipart_threshold=PART_BYTES, multipart_chunksize=PART_BYTES, max_concurrency=4
            )
        return self._transfer_config

    def put_file(self, key: str, path: Path, content_type: str, cache_control: str, sha256: str) -> None:
        extra = {
            "ContentType": content_type,
            "CacheControl": cache_control,
            "ContentDisposition": "inline",
            "Metadata": {"sha256": sha256},
        }
        path = Path(path)
        if path.stat().st_size >= MULTIPART_BYTES:
            self._client.upload_file(str(path), self.bucket, key, ExtraArgs=extra, Config=self._transfer())
        else:
            self._client.put_object(Bucket=self.bucket, Key=key, Body=path.read_bytes(), **extra)

    def _list(self, prefix: str) -> list[dict]:
        items: list[dict] = []
        token: str | None = None
        while True:
            args: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                args["ContinuationToken"] = token
            page = self._client.list_objects_v2(**args)
            items.extend(page.get("Contents") or [])
            if not page.get("IsTruncated"):
                return items
            token = page.get("NextContinuationToken")
            if not token:
                return items

    def list_keys(self, prefix: str) -> list[str]:
        return sorted(item["Key"] for item in self._list(prefix))

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self.bucket, Key=key)

    def sha256(self, key: str) -> str | None:
        """The sha256 stored with the object (``x-amz-meta-sha256``), None when the object is
        missing or was written without one. Never reads the bytes back."""
        try:
            head = self._client.head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if _error_code(exc) in _MISSING_CODES:
                return None
            raise
        meta = head.get("Metadata") or {}
        found = meta.get("sha256")
        return found if isinstance(found, str) and found else None

    def find_token(self, name: str) -> str | None:
        """The token of the page ``<token>/<name>``; the newest ``LastModified`` when several tokens
        hold one (a bucket-wide listing: the name is the key's suffix, so there is no prefix to use)."""
        hits = []
        for item in self._list(""):
            token, _, rest = item["Key"].partition("/")
            if rest == name and _TOKEN.fullmatch(token):
                hits.append((item["LastModified"], token))
        return max(hits)[1] if hits else None

    def find_tokens(self, name: str) -> list[str]:
        """Every token whose ``<token>/<name>`` page exists, oldest first (the same bucket-wide listing
        as ``find_token``). A delete takes all of them down: a name left behind under an older token
        would still be served."""
        hits = []
        for item in self._list(""):
            token, _, rest = item["Key"].partition("/")
            if rest == name and _TOKEN.fullmatch(token):
                hits.append((item["LastModified"], token))
        return [token for _, token in sorted(hits)]


# --------------------------------------------------------------------------- purge


class CloudflarePurge:
    """Evicts URLs from Cloudflare's edge: a page is cached for 60 s and media for a year, so a
    republished page or a pruned video keeps being served from cache until it is purged."""

    def __init__(
        self,
        zone_id: str,
        token: str,
        opener: Callable[..., Any] = urllib.request.urlopen,
        timeout: float = 30,
    ) -> None:
        self._zone = zone_id
        self._token = token
        self._opener = opener
        self._timeout = timeout

    def purge(self, urls: list[str]) -> None:
        """Purge ``urls`` in calls of at most 30. Every batch is tried; the call raises
        ``PurgeError`` when any raised or answered ``success`` other than true. An empty list
        makes no call."""
        urls = list(urls)
        failed = 0
        for start in range(0, len(urls), PURGE_BATCH):
            if not self._one(urls[start : start + PURGE_BATCH]):
                failed += 1
        if failed:
            raise PurgeError(f"cache purge failed for {failed} of {-(-len(urls) // PURGE_BATCH)} calls")

    def _one(self, batch: list[str]) -> bool:
        request = urllib.request.Request(
            PURGE_API.format(zone=self._zone),
            data=json.dumps({"files": batch}).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with self._opener(request, timeout=self._timeout) as response:
                doc = json.load(response)
        except (urllib.error.URLError, OSError, ValueError, TimeoutError):
            return False
        return isinstance(doc, dict) and doc.get("success") is True


# --------------------------------------------------------------------------- env factories


def _env(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def make_r2_client(env: Mapping[str, str]) -> Any | None:
    """A boto3 client for R2 from the environment. None when none of the three R2 variables is set
    (video is then not wired); ``StorageConfigError`` when only some are, or boto3 is missing.
    The variables are checked first, so an unset environment never imports boto3."""
    names = (R2_ACCESS_KEY_ENV, R2_SECRET_KEY_ENV, R2_ENDPOINT_ENV)
    values = [_env(env, n) for n in names]
    if not any(values):
        return None
    if not all(values):
        missing = ", ".join(n for n, v in zip(names, values) if not v)
        raise StorageConfigError(f"R2 is partly configured: {missing} not set")
    try:
        import boto3  # noqa: PLC0415  (lazy: tests and --status never need it)
        from botocore.config import Config  # noqa: PLC0415
    except ImportError as exc:
        raise StorageConfigError(f"boto3 is not installed ({exc.name})") from None
    access, secret, endpoint = values
    config = Config(
        region_name="auto",
        signature_version="s3v4",
        retries={"max_attempts": 5, "mode": "standard"},
        connect_timeout=10,
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
    )
    return boto3.client(
        "s3", endpoint_url=endpoint, aws_access_key_id=access, aws_secret_access_key=secret, config=config
    )


def purge_from_env(env: Mapping[str, str]) -> CloudflarePurge | None:
    """The purger from the environment: None when neither variable is set, ``StorageConfigError``
    when only one is."""
    token, zone = _env(env, CF_PURGE_TOKEN_ENV), _env(env, CF_ZONE_ID_ENV)
    if not token and not zone:
        return None
    if not token or not zone:
        missing = CF_PURGE_TOKEN_ENV if not token else CF_ZONE_ID_ENV
        raise StorageConfigError(f"the Cloudflare purge is partly configured: {missing} not set")
    return CloudflarePurge(zone, token)
