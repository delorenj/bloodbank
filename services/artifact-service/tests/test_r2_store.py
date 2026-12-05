"""Story 3.3: the R2 video sink, the Cloudflare purge and the env factories, over a fake S3 client.

boto3 is never needed here: the client is a fake, and the factory tests either stop before the
import or inject stand-in modules."""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import types
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest

from artifact_service.adapters import r2_store
from artifact_service.adapters.r2_store import (
    BUCKET,
    CF_PURGE_TOKEN_ENV,
    CF_ZONE_ID_ENV,
    PURGE_BATCH,
    R2_ACCESS_KEY_ENV,
    R2_ENDPOINT_ENV,
    R2_SECRET_KEY_ENV,
    CloudflarePurge,
    PurgeError,
    R2VideoSink,
    make_r2_client,
    purge_from_env,
)
from artifact_service.adapters.s3_store import StorageConfigError
from conftest import ROOT

T0 = datetime(2026, 12, 4, 16, 0, 0, tzinfo=timezone.utc)
TOKEN_A = "a" * 16
TOKEN_B = "b" * 32


class FakeClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": "x"}}


class FakeR2:
    """The boto3 calls R2VideoSink makes; paging like S3 (1000 keys, here ``page_size``)."""

    def __init__(self, page_size=1000):
        self.objects: dict[tuple[str, str], dict] = {}
        self.page_size = page_size
        self.calls: list[str] = []
        self.uploads: list[dict] = []
        self.fail_head: Exception | None = None

    def put_object(self, **kw):
        self.calls.append("put_object")
        assert set(kw) == {"Bucket", "Key", "Body", "ContentType", "CacheControl", "ContentDisposition", "Metadata"}
        self.objects[(kw["Bucket"], kw["Key"])] = {
            "Body": bytes(kw["Body"]),
            "Metadata": dict(kw["Metadata"]),
            "ContentType": kw["ContentType"],
            "CacheControl": kw["CacheControl"],
            "ContentDisposition": kw["ContentDisposition"],
            "LastModified": T0 + timedelta(seconds=len(self.objects)),
        }

    def upload_file(self, filename, bucket, key, ExtraArgs=None, Config=None):
        self.calls.append("upload_file")
        self.uploads.append({"filename": filename, "bucket": bucket, "key": key, "extra": ExtraArgs, "config": Config})
        self.objects[(bucket, key)] = {
            "Body": open(filename, "rb").read(),
            "Metadata": dict(ExtraArgs["Metadata"]),
            "ContentType": ExtraArgs["ContentType"],
            "CacheControl": ExtraArgs["CacheControl"],
            "ContentDisposition": ExtraArgs["ContentDisposition"],
            "LastModified": T0 + timedelta(seconds=len(self.objects)),
        }

    def head_object(self, Bucket, Key):
        self.calls.append("head_object")
        if self.fail_head is not None:
            raise self.fail_head
        found = self.objects.get((Bucket, Key))
        if found is None:
            raise FakeClientError("404")
        return {"Metadata": found["Metadata"], "ContentLength": len(found["Body"])}

    def get_object(self, **kw):  # the sink must never read bytes back
        raise AssertionError("the R2 sink read an object body")

    def list_objects_v2(self, **kw):
        self.calls.append("list")
        keys = sorted(k for (b, k) in self.objects if b == kw["Bucket"] and k.startswith(kw["Prefix"]))
        start = int(kw["ContinuationToken"]) if "ContinuationToken" in kw else 0
        page = keys[start : start + self.page_size]
        out = {
            "Contents": [{"Key": k, "LastModified": self.objects[(kw["Bucket"], k)]["LastModified"]} for k in page],
            "IsTruncated": start + self.page_size < len(keys),
        }
        if out["IsTruncated"]:
            out["NextContinuationToken"] = str(start + self.page_size)
        return out

    def delete_object(self, Bucket, Key):
        self.calls.append("delete_object")
        self.objects.pop((Bucket, Key), None)


@pytest.fixture
def r2():
    return FakeR2()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- sink


def test_put_file_sets_every_header_and_the_sha256_metadata(tmp_path, r2):
    f = tmp_path / "v.mp4"
    f.write_bytes(b"MP4-BYTES")
    R2VideoSink(r2).put_file(f"{TOKEN_A}/clip-0123456789.mp4", f, "video/mp4", "public, max-age=31536000, immutable", sha(b"MP4-BYTES"))
    obj = r2.objects[(BUCKET, f"{TOKEN_A}/clip-0123456789.mp4")]
    assert BUCKET == "video"
    assert obj["Body"] == b"MP4-BYTES"
    assert obj["ContentType"] == "video/mp4"
    assert obj["CacheControl"] == "public, max-age=31536000, immutable"
    assert obj["ContentDisposition"] == "inline"
    assert obj["Metadata"] == {"sha256": sha(b"MP4-BYTES")}
    assert r2.calls == ["put_object"]  # no key prefix: the key is exactly <token>/<name>-<sha10>.<ext>


def test_a_big_file_goes_multipart_with_the_transfer_config(tmp_path, r2, monkeypatch):
    monkeypatch.setattr(r2_store, "MULTIPART_BYTES", 8)
    sentinel = object()
    sink = R2VideoSink(r2, transfer_config=sentinel)
    big = tmp_path / "big.mp4"
    big.write_bytes(b"0123456789")
    small = tmp_path / "small.jpg"
    small.write_bytes(b"1234567")
    sink.put_file(f"{TOKEN_A}/big.mp4", big, "video/mp4", "c", sha(b"0123456789"))
    sink.put_file(f"{TOKEN_A}/small.jpg", small, "image/jpeg", "c", sha(b"1234567"))
    assert r2.calls == ["upload_file", "put_object"]
    (up,) = r2.uploads
    assert up["config"] is sentinel and up["bucket"] == BUCKET and up["key"] == f"{TOKEN_A}/big.mp4"
    assert up["extra"]["Metadata"] == {"sha256": sha(b"0123456789")} and up["extra"]["ContentDisposition"] == "inline"


def test_the_default_transfer_config_is_64_mib_parts_with_four_workers(tmp_path, r2, monkeypatch):
    seen = {}

    class TransferConfig:
        def __init__(self, **kw):
            seen.update(kw)

    boto3 = types.ModuleType("boto3")
    boto3.s3 = types.ModuleType("boto3.s3")
    boto3.s3.transfer = types.ModuleType("boto3.s3.transfer")
    boto3.s3.transfer.TransferConfig = TransferConfig
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setitem(sys.modules, "boto3.s3", boto3.s3)
    monkeypatch.setitem(sys.modules, "boto3.s3.transfer", boto3.s3.transfer)
    monkeypatch.setattr(r2_store, "MULTIPART_BYTES", 4)
    f = tmp_path / "big.mp4"
    f.write_bytes(b"123456")
    R2VideoSink(r2).put_file(f"{TOKEN_A}/big.mp4", f, "video/mp4", "c", sha(b"123456"))
    assert seen == {"multipart_threshold": 64 * 1024 * 1024, "multipart_chunksize": 64 * 1024 * 1024, "max_concurrency": 4}


def test_sha256_answers_from_head_metadata_and_never_reads_the_body(tmp_path, r2):
    sink = R2VideoSink(r2)
    f = tmp_path / "p"
    f.write_bytes(b"<html>")
    sink.put_file(f"{TOKEN_A}/p", f, "text/html", "c", sha(b"<html>"))
    r2.calls.clear()
    assert sink.sha256(f"{TOKEN_A}/p") == sha(b"<html>")
    assert r2.calls == ["head_object"]  # FakeR2.get_object would have failed the test


def test_sha256_of_a_missing_object_is_none_and_an_object_without_metadata_too(r2):
    sink = R2VideoSink(r2)
    assert sink.sha256(f"{TOKEN_A}/nope") is None
    r2.objects[(BUCKET, f"{TOKEN_A}/legacy")] = {"Body": b"x", "Metadata": {}, "LastModified": T0}
    assert sink.sha256(f"{TOKEN_A}/legacy") is None  # unverifiable: the pipeline puts it again


def test_sha256_lets_other_errors_through_as_transient(r2):
    r2.fail_head = FakeClientError("AccessDenied")
    with pytest.raises(FakeClientError):
        R2VideoSink(r2).sha256(f"{TOKEN_A}/p")
    r2.fail_head = OSError("reset")
    with pytest.raises(OSError):
        R2VideoSink(r2).sha256(f"{TOKEN_A}/p")


def test_list_keys_pages_and_delete_removes(tmp_path):
    r2 = FakeR2(page_size=2)
    sink = R2VideoSink(r2)
    f = tmp_path / "x"
    f.write_bytes(b"x")
    for name in ("a", "b", "c", "d", "e"):
        sink.put_file(f"{TOKEN_A}/{name}", f, "text/plain", "c", sha(b"x"))
    sink.put_file(f"{TOKEN_B}/a", f, "text/plain", "c", sha(b"x"))
    assert sink.list_keys(f"{TOKEN_A}/") == [f"{TOKEN_A}/{n}" for n in "abcde"]
    assert r2.calls.count("list") == 3
    sink.delete(f"{TOKEN_A}/c")
    assert sink.list_keys(f"{TOKEN_A}/") == [f"{TOKEN_A}/{n}" for n in "abde"]


def test_find_token_picks_the_newest_page_for_the_name_across_pages(tmp_path):
    r2 = FakeR2(page_size=2)
    sink = R2VideoSink(r2)
    f = tmp_path / "x"
    f.write_bytes(b"x")
    sink.put_file(f"{TOKEN_A}/clip", f, "text/html", "c", sha(b"x"))  # oldest page for `clip`
    sink.put_file(f"{TOKEN_A}/other", f, "text/html", "c", sha(b"x"))
    sink.put_file(f"{TOKEN_A}/clip-0123456789.mp4", f, "video/mp4", "c", sha(b"x"))  # media is not a page
    sink.put_file(f"{TOKEN_B}/clip", f, "text/html", "c", sha(b"x"))  # newest page for `clip`
    sink.put_file("not-a-token/clip", f, "text/html", "c", sha(b"x"))
    sink.put_file(f"{TOKEN_B}/sub/clip", f, "text/html", "c", sha(b"x"))
    assert sink.find_token("clip") == TOKEN_B
    assert sink.find_token("other") == TOKEN_A
    assert sink.find_token("absent") is None
    assert sink.find_token("clip-0123456789.mp4") == TOKEN_A  # an exact key match, whatever the suffix
    assert r2.calls.count("list") >= 3  # paged through the whole bucket


def test_find_tokens_returns_every_token_holding_the_name_oldest_first(tmp_path):
    r2 = FakeR2(page_size=2)
    sink = R2VideoSink(r2)
    f = tmp_path / "x"
    f.write_bytes(b"x")
    sink.put_file(f"{TOKEN_A}/clip", f, "text/html", "c", sha(b"x"))  # oldest page for `clip`
    sink.put_file(f"{TOKEN_A}/clip-sibling", f, "text/html", "c", sha(b"x"))  # a sibling name never matches
    sink.put_file(f"{TOKEN_B}/clip", f, "text/html", "c", sha(b"x"))  # newest page for `clip`
    sink.put_file("not-a-token/clip", f, "text/html", "c", sha(b"x"))  # a non-token prefix is ignored
    sink.put_file(f"{TOKEN_B}/sub/clip", f, "text/html", "c", sha(b"x"))  # not a page at the token root
    assert sink.find_tokens("clip") == [TOKEN_A, TOKEN_B]
    assert sink.find_tokens("clip-sibling") == [TOKEN_A]
    assert sink.find_tokens("absent") == []
    assert r2.calls.count("list") >= 3  # paged through the whole bucket


def test_find_token_accepts_names_with_dots_and_underscores(tmp_path, r2):
    sink = R2VideoSink(r2)
    f = tmp_path / "x"
    f.write_bytes(b"x")
    sink.put_file(f"{TOKEN_A}/my_clip.v2", f, "text/html", "c", sha(b"x"))
    assert sink.find_token("my_clip.v2") == TOKEN_A


# ---------------------------------------------------------------- purge


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class PurgeOpener:
    def __init__(self, answers=None):
        self.requests = []
        self.answers = list(answers or [])

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else {"success": True}
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, bytes):
            return Resp(answer)
        return Resp(json.dumps(answer).encode())


def bodies(opener):
    return [json.loads(r.data)["files"] for r in opener.requests]


def test_purge_posts_at_most_30_urls_per_call_with_a_bearer_token():
    opener = PurgeOpener()
    urls = [f"https://v.delo.sh/{TOKEN_A}/n{i}" for i in range(65)]
    CloudflarePurge("zone123", "tok-secret", opener=opener).purge(urls)
    assert [len(b) for b in bodies(opener)] == [30, 30, 5] and PURGE_BATCH == 30
    assert sum(bodies(opener), []) == urls
    first = opener.requests[0]
    assert first.full_url == "https://api.cloudflare.com/client/v4/zones/zone123/purge_cache"
    assert first.get_method() == "POST"
    assert first.get_header("Authorization") == "Bearer tok-secret"
    assert first.get_header("Content-type") == "application/json"


def test_purge_of_an_empty_list_makes_no_call():
    opener = PurgeOpener()
    CloudflarePurge("z", "t", opener=opener).purge([])
    assert opener.requests == []


@pytest.mark.parametrize(
    "answer",
    [{"success": False}, {"errors": []}, {"success": "true"}, b"not json", [1, 2], urllib.error.URLError("down"),
     urllib.error.HTTPError("u", 403, "no", {}, None), TimeoutError("slow"), OSError("reset")],
)
def test_purge_fails_when_the_call_raises_or_success_is_not_true(answer):
    opener = PurgeOpener([answer])
    with pytest.raises(PurgeError) as info:
        CloudflarePurge("zoneid", "tok-secret", opener=opener).purge(["https://v.delo.sh/x"])
    assert "tok-secret" not in str(info.value) and "zoneid" not in str(info.value)


def test_purge_tries_every_batch_before_it_reports_a_failure():
    opener = PurgeOpener([{"success": False}, {"success": True}, {"success": True}])
    with pytest.raises(PurgeError, match="1 of 3"):
        CloudflarePurge("z", "t", opener=opener).purge([f"https://v.delo.sh/{i}" for i in range(61)])
    assert len(opener.requests) == 3


# ---------------------------------------------------------------- env factories

R2_ENV = {R2_ACCESS_KEY_ENV: "ak", R2_SECRET_KEY_ENV: "sk", R2_ENDPOINT_ENV: "https://acct.r2.cloudflarestorage.com"}
CF_ENV = {CF_PURGE_TOKEN_ENV: "cf-token", CF_ZONE_ID_ENV: "zone"}


def test_an_unset_r2_environment_yields_none_without_importing_boto3():
    code = (
        "import sys; sys.path.insert(0, '.'); "
        "from artifact_service.adapters.r2_store import make_r2_client, purge_from_env; "
        "assert make_r2_client({}) is None and purge_from_env({}) is None; "
        "assert make_r2_client({'ARTIFACT_SERVICE_R2_ACCESS_KEY': '  '}) is None; "
        "assert 'boto3' not in sys.modules and 'botocore' not in sys.modules"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("missing", [R2_ACCESS_KEY_ENV, R2_SECRET_KEY_ENV, R2_ENDPOINT_ENV])
def test_a_partial_r2_environment_is_a_config_error_naming_only_the_missing_variable(missing):
    env = {k: v for k, v in R2_ENV.items() if k != missing}
    with pytest.raises(StorageConfigError) as info:
        make_r2_client(env)
    assert missing in str(info.value)
    assert "sk" not in str(info.value)
    assert "https://acct" not in str(info.value)


def test_a_complete_r2_environment_without_boto3_is_a_config_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(StorageConfigError, match="boto3 is not installed"):
        make_r2_client(R2_ENV)


def test_a_complete_r2_environment_builds_the_client_the_legacy_writer_builds(monkeypatch):
    made = {}

    class Config:
        def __init__(self, **kw):
            made["config"] = kw

    boto3 = types.ModuleType("boto3")
    boto3.client = lambda service, **kw: (made.update(service=service, kwargs=kw), "CLIENT")[1]
    botocore = types.ModuleType("botocore")
    botocore.config = types.ModuleType("botocore.config")
    botocore.config.Config = Config
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setitem(sys.modules, "botocore", botocore)
    monkeypatch.setitem(sys.modules, "botocore.config", botocore.config)
    assert make_r2_client(R2_ENV) == "CLIENT"
    assert made["service"] == "s3"
    assert made["kwargs"]["endpoint_url"] == R2_ENV[R2_ENDPOINT_ENV]
    assert made["kwargs"]["aws_access_key_id"] == "ak" and made["kwargs"]["aws_secret_access_key"] == "sk"
    config = made["config"]
    assert config["region_name"] == "auto" and config["signature_version"] == "s3v4"
    assert config["retries"] == {"max_attempts": 5, "mode": "standard"}
    assert config["request_checksum_calculation"] == "when_required"
    assert config["response_checksum_validation"] == "when_required"


def test_purge_from_env_needs_both_values_or_neither():
    assert purge_from_env({}) is None
    purger = purge_from_env(CF_ENV)
    assert isinstance(purger, CloudflarePurge)
    assert "cf-token" not in repr(purger)
    for missing in (CF_PURGE_TOKEN_ENV, CF_ZONE_ID_ENV):
        with pytest.raises(StorageConfigError) as info:
            purge_from_env({k: v for k, v in CF_ENV.items() if k != missing})
        assert missing in str(info.value) and "cf-token" not in str(info.value)
