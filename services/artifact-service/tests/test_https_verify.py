"""HttpsVerifier: anonymous GET, sha256 of the body, 404 is None, anything else raises (story 1.4)."""
from __future__ import annotations

import hashlib
import io
import urllib.error

import pytest

from artifact_service.adapters.https_verify import HttpsVerifier
from artifact_service.pipeline import Refusal

BASE = "https://s3.delo.sh"


class Resp(io.BytesIO):
    def __init__(self, body=b"", status=200):
        super().__init__(body)
        self.status = status


class Recorder:
    def __init__(self, response=None, error=None):
        self.response, self.error = response, error
        self.requests, self.timeouts = [], []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        return self.response


def test_200_returns_the_sha256_of_the_body():
    body = "café ✓\n".encode("utf-8")
    rec = Recorder(Resp(body))
    got = HttpsVerifier(BASE, opener=rec).sha256("minio-projects", "bloodbank/2026-12-04/n/index.html")
    assert got == hashlib.sha256(body).hexdigest()


def test_a_large_body_is_hashed_in_chunks():
    body = b"x" * (3 * (1 << 16) + 17)

    class Counting(Resp):
        reads = 0

        def read(self, n=-1):
            Counting.reads += 1
            assert n > 0, "must read in bounded chunks"
            return super().read(n)

    got = HttpsVerifier(BASE, opener=Recorder(Counting(body))).sha256("minio-projects", "k")
    assert got == hashlib.sha256(body).hexdigest() and Counting.reads >= 4


def test_404_is_none_from_an_http_error_and_from_a_status():
    err = urllib.error.HTTPError(f"{BASE}/projects/k", 404, "Not Found", {}, None)
    assert HttpsVerifier(BASE, opener=Recorder(error=err)).sha256("minio-projects", "k") is None
    assert HttpsVerifier(BASE, opener=Recorder(Resp(b"", 404))).sha256("minio-projects", "k") is None


@pytest.mark.parametrize("code", [403, 500, 502, 503])
def test_other_http_errors_raise(code):
    err = urllib.error.HTTPError(f"{BASE}/projects/k", code, "x", {}, None)
    with pytest.raises(urllib.error.HTTPError):
        HttpsVerifier(BASE, opener=Recorder(error=err)).sha256("minio-projects", "k")


def test_network_errors_raise():
    with pytest.raises(urllib.error.URLError):
        HttpsVerifier(BASE, opener=Recorder(error=urllib.error.URLError("down"))).sha256("minio-projects", "k")


def test_a_non_200_status_raises():
    with pytest.raises(RuntimeError):
        HttpsVerifier(BASE, opener=Recorder(Resp(b"x", 206))).sha256("minio-projects", "k")


def test_url_quotes_each_key_and_maps_the_bucket():
    rec = Recorder(Resp(b"x"))
    v = HttpsVerifier(BASE + "/", opener=rec, timeout=7)
    v.sha256("minio-projects", "my proj/2026-12-04/na me/a b/c#d?e.html")
    (request,) = rec.requests
    assert request.full_url == f"{BASE}/projects/my%20proj/2026-12-04/na%20me/a%20b/c%23d%3Fe.html"
    assert rec.timeouts == [7]


def test_the_request_is_anonymous_and_uncached():
    rec = Recorder(Resp(b"x"))
    HttpsVerifier(BASE, opener=rec).sha256("minio-projects", "k")
    (request,) = rec.requests
    headers = {k.lower(): v for k, v in request.header_items()}
    assert headers == {"cache-control": "no-cache"}
    assert request.get_method() == "GET"


def test_an_unmapped_host_is_a_refusal_and_sends_nothing():
    rec = Recorder(Resp(b"x"))
    with pytest.raises(Refusal) as info:
        HttpsVerifier(BASE, opener=rec).sha256("r2-video", "tok/n/index.html")
    assert info.value.code == "host_unavailable" and rec.requests == []


def test_share_url_is_the_share_bucket_with_the_token_path():
    rec = Recorder(Resp(b"x"))
    HttpsVerifier(BASE, opener=rec).sha256("minio-share", "0123456789abcdef0123456789abcdef/n/a b.html")
    (request,) = rec.requests
    assert request.full_url == f"{BASE}/share/0123456789abcdef0123456789abcdef/n/a%20b.html"


# ---------------------------------------------------------------- the video check (story 3.3)

from artifact_service.adapters.https_verify import HttpsVideoCheck, VideoCheckError  # noqa: E402

VIDEO_URL = "https://v.delo.sh/" + "a" * 16 + "/clip"


class HeadResp(Resp):
    def __init__(self, length=None, status=200):
        super().__init__(b"", status)
        self.headers = {} if length is None else {"Content-Length": str(length)}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ContextResp(Resp):
    headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_the_page_is_read_in_full_with_no_cache_and_hashed():
    body = b"<html>player</html>"
    rec = Recorder(ContextResp(body))
    HttpsVideoCheck(opener=rec).check(VIDEO_URL, hashlib.sha256(body).hexdigest(), len(body), full=True)
    (request,) = rec.requests
    assert request.get_method() == "GET" and request.full_url == VIDEO_URL
    assert request.get_header("Cache-control") == "no-cache"
    assert request.get_header("Authorization") is None  # anonymous


@pytest.mark.parametrize("served", [b"<html>other</html>", b"<html>player</html> and more"])
def test_a_page_that_differs_from_what_was_written_is_refused(served):
    body = b"<html>player</html>"
    with pytest.raises(VideoCheckError):
        HttpsVideoCheck(opener=Recorder(ContextResp(served))).check(
            VIDEO_URL, hashlib.sha256(body).hexdigest(), len(body), full=True
        )


def test_media_is_a_head_whose_content_length_equals_the_bytes_written():
    rec = Recorder(HeadResp(length=123_456))
    HttpsVideoCheck(opener=rec).check(VIDEO_URL + ".mp4", "0" * 64, 123_456, full=False)
    assert rec.requests[0].get_method() == "HEAD"
    for bad in (HeadResp(length=123_455), HeadResp(length=None), HeadResp(length=123_456, status=206)):
        with pytest.raises(VideoCheckError):
            HttpsVideoCheck(opener=Recorder(bad)).check(VIDEO_URL + ".mp4", "0" * 64, 123_456, full=False)


@pytest.mark.parametrize("full", [True, False])
def test_a_missing_or_failing_object_is_refused(full):
    for code in (404, 500, 403):
        err = urllib.error.HTTPError(VIDEO_URL, code, "x", {}, None)
        with pytest.raises(VideoCheckError, match=str(code)):
            HttpsVideoCheck(opener=Recorder(error=err)).check(VIDEO_URL, "0" * 64, 1, full=full)


def test_a_network_error_propagates_as_a_transient():
    with pytest.raises(urllib.error.URLError):
        HttpsVideoCheck(opener=Recorder(error=urllib.error.URLError("down"))).check(VIDEO_URL, "0" * 64, 1, full=True)
