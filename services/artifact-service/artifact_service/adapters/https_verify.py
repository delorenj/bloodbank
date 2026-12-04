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
from .s3_store import BUCKETS

__all__ = ["HttpsVerifier"]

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
        self._buckets = dict(BUCKETS if buckets is None else buckets)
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
