"""S3 (MinIO) ``Store`` adapter (story 1.4). The only module that imports boto3, and only lazily.

Each pipeline *host* maps to a bucket (``minio-projects`` -> ``projects``). The adapter writes
the materialized bytes verbatim with ``Content-Type`` and ``Cache-Control``; it adds no BOM
(boto3 can carry ``charset`` in Content-Type, unlike ``mc --attr``, so the stored sha256 equals
the sent one). A host with no bucket entry is a permanent ``Refusal`` (``host_unavailable``):
retrying a write the credential can never make would burn every delivery.

A ``minio-private`` object (bucket ``artifact-private``, story 5.1) has no anonymous read, so it
is verified with ``S3Verifier``: an authenticated ``get_object`` by the service's own credential.
``RoutingVerifier`` sends each host to the verifier that can read it.

Credentials come from the environment (resolved by ``op run`` from ``op://`` refs) and live only
in the boto3 client; they are never put in ``Settings``, logs or errors.
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from ..pipeline import Refusal, StagedBlobMissing

__all__ = [
    "ACCESS_KEY_ENV",
    "BUCKETS",
    "CACHE_CONTROL",
    "DEFAULT_ENDPOINT",
    "ENDPOINT_ENV",
    "SECRET_KEY_ENV",
    "STAGING_BUCKET",
    "PRIVATE_HOST",
    "PUBLIC_HOSTS",
    "RoutingVerifier",
    "S3Staging",
    "S3Store",
    "S3Verifier",
    "StorageConfigError",
    "make_client",
    "staging_key",
]

ACCESS_KEY_ENV = "ARTIFACT_SERVICE_S3_ACCESS_KEY"
SECRET_KEY_ENV = "ARTIFACT_SERVICE_S3_SECRET_KEY"
ENDPOINT_ENV = "ARTIFACT_SERVICE_S3_ENDPOINT"
DEFAULT_ENDPOINT = "https://s3.delo.sh"

# Same value as publish.py's CACHE_CONTROL: no-transform stops Cloudflare rewriting HTML.
CACHE_CONTROL = "no-cache, no-transform"

# Host -> bucket. A host is served only when its bucket is here AND the credential is granted on it
# (``artifact-service-projects-rw``, ``artifact-service-share-rw``, ``artifact-service-private-rw``; the
# ``share`` bucket stays anonymous GetObject-only, no list, and ``artifact-private`` has NO anonymous
# grant at all). A missing share key is an anonymous 404, so HttpsVerifier reuses the public part.
BUCKETS: dict[str, str] = {
    "minio-projects": "projects",
    "minio-share": "share",
    "minio-private": "artifact-private",
}
PRIVATE_HOST = "minio-private"
# The hosts a consumer can read anonymously: the only ones HttpsVerifier serves.
PUBLIC_HOSTS = frozenset({"minio-projects", "minio-share"})

# The private claim-check bucket (story 2.1): producers stage a blob at ``sha256/<hex>`` and send
# a ``ref``. Unversioned, ILM expiry 10 days; the service only reads it and never deletes.
STAGING_BUCKET = "artifact-staging"

_HEX = frozenset("0123456789abcdef")
_MISSING_CODES = frozenset({"NoSuchKey", "NotFound", "404"})


class StorageConfigError(Exception):
    """Real storage is not configured (missing credentials, boto3 not installed). Permanent."""


class S3Store:
    """``Store`` port over an S3 client (boto3 in production, a fake in tests)."""

    def __init__(self, client: Any, buckets: Mapping[str, str] | None = None) -> None:
        self._client = client
        self._buckets = dict(BUCKETS if buckets is None else buckets)

    def _bucket(self, host: str) -> str:
        try:
            return self._buckets[host]
        except KeyError:
            raise Refusal("host_unavailable", f"storage for host {host!r} is not available") from None

    def put(self, host: str, key: str, data: bytes, content_type: str) -> None:
        self._client.put_object(
            Bucket=self._bucket(host),
            Key=key,
            Body=bytes(data),
            ContentType=content_type,
            CacheControl=CACHE_CONTROL,
        )

    def _list(self, host: str, prefix: str) -> list[dict]:
        bucket = self._bucket(host)
        items: list[dict] = []
        token: str | None = None
        while True:
            args: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
            if token:
                args["ContinuationToken"] = token
            page = self._client.list_objects_v2(**args)
            items.extend(page.get("Contents") or [])
            if not page.get("IsTruncated"):
                return items
            token = page.get("NextContinuationToken")
            if not token:
                return items

    def list_keys(self, host: str, prefix: str) -> list[str]:
        return sorted(item["Key"] for item in self._list(host, prefix))

    def list_objects(self, host: str, prefix: str) -> list[tuple[str, datetime]]:
        """``(key, LastModified)`` under ``prefix``, in key order: what the hub writer lists."""
        return sorted((item["Key"], item["LastModified"]) for item in self._list(host, prefix))

    def delete(self, host: str, key: str) -> None:
        self._client.delete_object(Bucket=self._bucket(host), Key=key)


class S3Verifier:
    """Authenticated read-back for a host with no anonymous access (``minio-private``).

    Streams ``get_object`` through sha256 and closes the body. A missing key returns ``None``
    (the pipeline then writes, or answers not-duplicate); any other error (AccessDenied, a
    connection reset, a 5xx) propagates and the pipeline treats it as transient.
    """

    def __init__(self, client: Any, buckets: Mapping[str, str] | None = None) -> None:
        self._client = client
        self._buckets = dict(BUCKETS if buckets is None else buckets)

    def sha256(self, host: str, key: str) -> str | None:
        try:
            bucket = self._buckets[host]
        except KeyError:
            raise Refusal("host_unavailable", f"storage for host {host!r} is not available") from None
        try:
            response = self._client.get_object(Bucket=bucket, Key=key)
        except Exception as exc:
            if _error_code(exc) in _MISSING_CODES:
                return None
            raise
        body = response["Body"]
        digest = hashlib.sha256()
        try:
            while chunk := body.read(1 << 20):
                digest.update(chunk)
        finally:
            close = getattr(body, "close", None)
            if close is not None:
                close()
        return digest.hexdigest()


class RoutingVerifier:
    """One ``Verifier`` over two: a host a consumer can read anonymously goes to the https
    verifier (it proves the public URL serves the bytes); every other host (``minio-private``)
    goes to the authenticated one. The anonymous verifier is never asked about a private host."""

    def __init__(self, public: Any, private: Any, public_hosts: Any = PUBLIC_HOSTS) -> None:
        self._public = public
        self._private = private
        self._public_hosts = frozenset(public_hosts)

    def sha256(self, host: str, key: str) -> str | None:
        return (self._public if host in self._public_hosts else self._private).sha256(host, key)


def staging_key(sha256: str) -> str:
    """The object key of a staged blob: ``sha256/<64 lowercase hex>``."""
    if not isinstance(sha256, str) or len(sha256) != 64 or not set(sha256) <= _HEX:
        raise ValueError("a staging key needs a 64-character lowercase hex sha256")
    return f"sha256/{sha256}"


class S3Staging:
    """``Staging`` port over an S3 client: reads ``artifact-staging/sha256/<hex>``.

    Read-only by design (the credential has no write grant there). A missing object raises
    ``StagedBlobMissing`` (the client re-stages and resends); any other error propagates and the
    pipeline treats it as transient. The error code is duck-typed from ``exc.response`` so
    botocore is never imported here.
    """

    def __init__(self, client: Any, bucket: str = STAGING_BUCKET) -> None:
        self._client = client
        self.bucket = bucket

    def fetch(self, sha256: str) -> bytes:
        key = staging_key(sha256)
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if _error_code(exc) in _MISSING_CODES:
                raise StagedBlobMissing(f"no staged blob at {self.bucket}/{key}") from None
            raise
        body = response["Body"]
        try:
            return bytes(body.read())
        finally:
            close = getattr(body, "close", None)
            if close is not None:
                close()

    def fetch_to(self, sha256: str, dest: Path) -> None:
        """Stream a staged blob to ``dest`` in 1 MiB reads: a multi-GB video source never sits in
        memory. A missing object raises ``StagedBlobMissing`` exactly as ``fetch`` does; a failed
        download leaves no partial ``dest`` behind."""
        key = staging_key(sha256)
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if _error_code(exc) in _MISSING_CODES:
                raise StagedBlobMissing(f"no staged blob at {self.bucket}/{key}") from None
            raise
        body = response["Body"]
        try:
            with dest.open("wb") as out:
                while chunk := body.read(1 << 20):
                    out.write(chunk)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        finally:
            close = getattr(body, "close", None)
            if close is not None:
                close()


def _error_code(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    if not isinstance(response, Mapping):
        return ""
    error = response.get("Error")
    if not isinstance(error, Mapping):
        return ""
    return str(error.get("Code") or "")


def make_client(env: Mapping[str, str], endpoint: str | None = None) -> Any:
    """A boto3 S3 client from the environment. Credentials are checked first, so a missing one
    fails before boto3 is imported. ``endpoint`` (from ``Settings.s3_endpoint``) wins over the env."""
    access = (env.get(ACCESS_KEY_ENV) or "").strip()
    secret = (env.get(SECRET_KEY_ENV) or "").strip()
    if not access or not secret:
        raise StorageConfigError(
            f"real storage needs {ACCESS_KEY_ENV} and {SECRET_KEY_ENV} "
            "(op:// refs in ops/systemd/artifact-service/artifact-service.env.op, resolved by `op run`); "
            "or run with --fake-storage"
        )
    try:
        import boto3  # noqa: PLC0415  (lazy: tests and --status never need it)
        from botocore.config import Config  # noqa: PLC0415
    except ImportError as exc:
        raise StorageConfigError(f"boto3 is not installed ({exc.name})") from None
    endpoint = (endpoint or env.get(ENDPOINT_ENV) or "").strip() or DEFAULT_ENDPOINT
    config = Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},
        retries={"max_attempts": 3, "mode": "standard"},
        connect_timeout=5,
        read_timeout=30,
        request_checksum_calculation="when_required",
    )
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access,
        aws_secret_access_key=secret,
        region_name="us-east-1",
        config=config,
    )
    # boto3 sends `Expect: 100-continue` on PutObject. Behind Cloudflare a DENIED put never gets
    # its 100 or its 403, so the call hung until the read timeout, three times over. Without the
    # header an AccessDenied comes back at once (the story 1.4 scope proof found this).
    client.meta.events.register("before-send.s3.PutObject", _drop_expect_header)
    return client


def _drop_expect_header(request: Any, **_: Any) -> None:
    request.headers.pop("Expect", None)
