"""Anonymous https ``Verifier`` (story 1.4): reads an object back the way a consumer would.

Stdlib only. It GETs ``<public_base>/<bucket>/<percent-encoded key>`` with no credentials and
``Cache-Control: no-cache``. 200 returns the sha256 of the body (hashed in chunks), 404 returns
None, and anything else raises, which the pipeline treats as transient.
"""
from __future__ import annotations

import hashlib
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping

from ..pipeline import Refusal
from .s3_store import BUCKETS, PUBLIC_HOSTS

__all__ = ["HttpsVerifier", "HttpsVideoCheck", "VideoCheckError"]

_CHUNK = 1 << 16


class HttpsVerifier:
    def __init__(
        self,
        public_base: str,
        buckets: Mapping[str, str] | None = None,
        opener: Callable[..., Any] = urllib.request.urlopen,
        timeout: float = 30,
    ) -> None:
        self._base = public_base.rstrip("/")
        # Only hosts a consumer can read anonymously: minio-private has no anonymous grant, so a
        # direct ask about it is refused here instead of sending a GET that can only answer 403.
        self._buckets = (
            {host: bucket for host, bucket in BUCKETS.items() if host in PUBLIC_HOSTS}
            if buckets is None
            else dict(buckets)
        )
        self._opener = opener
        self._timeout = timeout

    def url(self, host: str, key: str) -> str:
        try:
            bucket = self._buckets[host]
        except KeyError:
            raise Refusal("host_unavailable", f"storage for host {host!r} is not available") from None
        return f"{self._base}/{bucket}/{urllib.parse.quote(key)}"

    def sha256(self, host: str, key: str) -> str | None:
        request = urllib.request.Request(self.url(host, key), headers={"Cache-Control": "no-cache"}, method="GET")
        try:
            response = self._opener(request, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        with response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if status == 404:
                return None
            if status != 200:
                raise RuntimeError(f"unexpected status {status} verifying an object")
            digest = hashlib.sha256()
            while True:
                chunk = response.read(_CHUNK)
                if not chunk:
                    return digest.hexdigest()
                digest.update(chunk)


class VideoCheckError(Exception):
    """The public https read did not return what the service wrote (the pipeline naks and retries)."""


class HttpsVideoCheck:
    """The anonymous https check for a video object (AD-10, story 3.3): the page is read in full
    and hashed (it is small and it is what players load); media is not downloaded, a HEAD must be
    200 with ``Content-Length`` equal to the bytes written. Sent with ``Cache-Control: no-cache``,
    and never any credential. Anything but a match raises ``VideoCheckError``."""

    def __init__(
        self,
        opener: Callable[..., Any] = urllib.request.urlopen,
        timeout: float = 60,
    ) -> None:
        self._opener = opener
        self._timeout = timeout

    def check(self, url: str, sha256: str, size: int, full: bool) -> None:
        headers = {"Cache-Control": "no-cache", "User-Agent": "artifact-service/1"}
        request = urllib.request.Request(url, headers=headers, method="GET" if full else "HEAD")
        try:
            response = self._opener(request, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            raise VideoCheckError(f"public check: HTTP {exc.code}") from None
        with response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if status != 200:
                raise VideoCheckError(f"public check: HTTP {status}")
            if not full:
                length = response.headers.get("Content-Length") if getattr(response, "headers", None) else None
                if length is None or str(length).strip() != str(int(size)):
                    raise VideoCheckError("public check: Content-Length differs from the bytes written")
                return
            digest = hashlib.sha256()
            total = 0
            while True:
                chunk = response.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
        if digest.hexdigest() != sha256 or total != int(size):
            raise VideoCheckError("public check: the served bytes differ from the bytes written")
