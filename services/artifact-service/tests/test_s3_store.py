"""S3Store over a fake S3 client: headers, bytes, keys, pagination, and pipeline runs (story 1.4).

boto3 is never imported here: the client is a fake, and the anonymous verifier reads the same
fake through an injected opener, so the host/bucket/URL mapping is exercised end to end.
"""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import urllib.error
import urllib.parse
from datetime import timedelta

import pytest

from artifact_service.adapters import s3_store
from artifact_service.adapters.https_verify import HttpsVerifier
from artifact_service.adapters.s3_store import (
    BUCKETS,
    CACHE_CONTROL,
    STAGING_BUCKET,
    RoutingVerifier,
    S3Staging,
    S3Store,
    S3Verifier,
    StorageConfigError,
    make_client,
    staging_key,
)
from artifact_service.ledger import Ledger
from artifact_service.pipeline import MAX_DELIVER, Pipeline, Ports, Refusal, StagedBlobMissing
from conftest import (
    PUBLIC,
    ROOT,
    T0,
    FakeBus,
    FakeDelivery,
    FakePolicy,
    assert_wire_valid,
    make_command,
    manifest_keys,
    raw_bytes,
)

NON_ASCII = {
    "index.html": "<!doctype html><meta charset=utf-8><title>Café</title><p>naïve — 日本語</p>\n",
    "assets/style.css": "body::after{content:'✓'}\n",
}


class FakeClientError(Exception):
    """Shaped like botocore's ClientError: the code is in ``response["Error"]["Code"]``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": "x"}}


class FakeBody(io.BytesIO):
    """A BytesIO standing in for botocore's streaming body."""


class FakeS3:
    """The boto3 calls S3Store makes, with S3's 1000-key paging."""

    def __init__(self, page_size: int = 1000) -> None:
        self.objects: dict[tuple[str, str], dict] = {}
        self.page_size = page_size
        self.calls: list[str] = []
        self.fail_put: Exception | None = None
        self.fail_delete: Exception | None = None
        self.fail_get: Exception | None = None

    def put_object(self, **kw):
        self.calls.append("put")
        if self.fail_put is not None:
            raise self.fail_put
        assert set(kw) == {"Bucket", "Key", "Body", "ContentType", "CacheControl"}
        self.objects[(kw["Bucket"], kw["Key"])] = {
            "Body": bytes(kw["Body"]),
            "ContentType": kw["ContentType"],
            "CacheControl": kw["CacheControl"],
            "LastModified": T0 + timedelta(seconds=len(self.objects)),
        }

    def list_objects_v2(self, **kw):
        self.calls.append("list")
        keys = sorted(k for (b, k) in self.objects if b == kw["Bucket"] and k.startswith(kw["Prefix"]))
        start = int(kw["ContinuationToken"]) if "ContinuationToken" in kw else 0
        page = keys[start : start + self.page_size]
        out: dict = {
            "Contents": [
                {"Key": k, "LastModified": self.objects[(kw["Bucket"], k)].get("LastModified", T0)} for k in page
            ],
            "IsTruncated": start + self.page_size < len(keys),
        }
        if out["IsTruncated"]:
            out["NextContinuationToken"] = str(start + self.page_size)
        return out

    def get_object(self, **kw):
        self.calls.append("get")
        if self.fail_get is not None:
            raise self.fail_get
        assert set(kw) == {"Bucket", "Key"}
        found = self.objects.get((kw["Bucket"], kw["Key"]))
        if found is None:
            raise FakeClientError("NoSuchKey")
        return {"Body": FakeBody(found["Body"])}

    def delete_object(self, **kw):
        self.calls.append("delete")
        if self.fail_delete is not None:
            raise self.fail_delete
        self.objects.pop((kw["Bucket"], kw["Key"]), None)


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200) -> None:
        super().__init__(body)
        self.status = status


class Opener:
    """Serves GETs from a FakeS3 by URL (anonymous: records the request headers it saw)."""

    def __init__(self, s3: FakeS3, base: str = PUBLIC) -> None:
        self.s3 = s3
        self.base = base
        self.requests: list = []
        self.corrupt = False
        self.raises: Exception | None = None
        self.status: int | None = None

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if self.raises is not None:
            raise self.raises
        assert request.get_method() == "GET"
        path = urllib.parse.unquote(request.full_url[len(self.base) + 1 :])
        bucket, _, key = path.partition("/")
        if self.status is not None:
            raise urllib.error.HTTPError(request.full_url, self.status, "x", {}, None)
        found = self.s3.objects.get((bucket, key))
        if found is None:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
        return FakeResponse(b"corrupt" if self.corrupt else found["Body"])


class S3Rig:
    def __init__(self, tmp_path):
        self.s3 = FakeS3()
        self.opener = Opener(self.s3)
        self.store = S3Store(self.s3)
        self.staging = S3Staging(self.s3)
        self.verifier = RoutingVerifier(HttpsVerifier(PUBLIC, opener=self.opener), S3Verifier(self.s3))
        self.bus = FakeBus()
        self.ledger = Ledger(tmp_path / "state" / "state.sqlite3")
        ports = Ports(
            store=self.store,
            verifier=self.verifier,
            bus=self.bus,
            policy=FakePolicy(),
            staging=self.staging,
            clock=lambda: T0,
        )
        self.pipeline = Pipeline(self.ledger, ports, public_base=PUBLIC)

    def deliver(self, env, n=1, headers=None):
        delivery = FakeDelivery(env, n, headers)
        return self.pipeline.handle(delivery), delivery

    def keys(self):
        return sorted(k for (b, k) in self.s3.objects if b == "projects")


@pytest.fixture
def s3rig(tmp_path):
    rig = S3Rig(tmp_path)
    yield rig
    rig.ledger.close()


# ---------------------------------------------------------------- store


def test_put_writes_bytes_verbatim_with_headers():
    s3 = FakeS3()
    store = S3Store(s3)
    html = NON_ASCII["index.html"].encode("utf-8")
    store.put("minio-projects", "bloodbank/2026-12-04/page/index.html", html, "text/html; charset=utf-8")
    store.put("minio-projects", "bloodbank/2026-12-04/page/logo.png", b"\x89PNG\x00\xff", "image/png")
    page = s3.objects[("projects", "bloodbank/2026-12-04/page/index.html")]
    assert page["Body"] == html and not page["Body"].startswith(b"\xef\xbb\xbf")
    assert page["ContentType"] == "text/html; charset=utf-8"
    assert page["CacheControl"] == CACHE_CONTROL == "no-cache, no-transform"
    png = s3.objects[("projects", "bloodbank/2026-12-04/page/logo.png")]
    assert png["ContentType"] == "image/png" and "charset" not in png["ContentType"]
    assert png["Body"] == b"\x89PNG\x00\xff"


def test_cache_control_matches_publish_py():
    publish = ROOT.parents[1].parent / "skillex" / "all-skills" / "artifacts" / "scripts" / "publish.py"
    if not publish.exists():
        pytest.skip("publish.py not present")
    assert f'CACHE_CONTROL = "{CACHE_CONTROL}"' in publish.read_text()


def test_list_follows_every_page():
    s3 = FakeS3(page_size=1000)
    for i in range(2503):
        s3.objects[("projects", f"p/d/n/f{i:05d}.txt")] = {}
    s3.objects[("projects", "p/d/n-other/x")] = {}
    store = S3Store(s3)
    keys = store.list_keys("minio-projects", "p/d/n/")
    assert len(keys) == 2503 and keys == sorted(keys)
    assert s3.calls.count("list") == 3


def test_list_objects_follows_every_page_and_carries_last_modified():
    s3 = FakeS3(page_size=1000)
    for i in range(2503):
        s3.objects[("projects", f"p/d/n/f{i:05d}.txt")] = {"LastModified": T0 + timedelta(seconds=i)}
    s3.objects[("projects", "p/d/n-other/x")] = {}
    rows = S3Store(s3).list_objects("minio-projects", "p/d/n/")
    assert len(rows) == 2503 and [k for k, _ in rows] == sorted(k for k, _ in rows)
    assert rows[0] == ("p/d/n/f00000.txt", T0) and rows[-1][1] == T0 + timedelta(seconds=2502)
    assert s3.calls.count("list") == 3
    with pytest.raises(Refusal):
        S3Store(s3).list_objects("r2-video", "x/")


def test_list_stops_on_a_truncated_page_without_a_token():
    class Odd(FakeS3):
        def list_objects_v2(self, **kw):
            return {"Contents": [{"Key": "a"}], "IsTruncated": True}

    assert S3Store(Odd()).list_keys("minio-projects", "") == ["a"]


def test_the_real_policy_and_hubs_over_the_s3_store_write_hub_pages_with_the_store_headers(tmp_path):
    from artifact_service.hubs import StoreHubs
    from artifact_service.policy import ContentPolicy

    rig = S3Rig(tmp_path)
    try:
        hub_file = "index-0123456789abcdef.html"
        rig.pipeline.ports.policy = ContentPolicy()
        rig.pipeline.ports.hubs = StoreHubs(rig.store, "0123456789abcdef", PUBLIC)
        outcome, _ = rig.deliver(make_command(name="s3-hubs"))
        assert outcome.state == "published"
        (reply,) = rig.bus.reply_docs()
        assert reply["data"]["indexes"]["date_index_url"] == f"{PUBLIC}/projects/bloodbank/2026-12-04/{hub_file}"
        page = rig.s3.objects[("projects", f"bloodbank/2026-12-04/{hub_file}")]
        assert page["ContentType"] == "text/html; charset=utf-8" and page["CacheControl"] == CACHE_CONTROL
        assert b'<a href="s3-hubs/index.html">' in page["Body"]
        assert ("projects", f"bloodbank/{hub_file}") in rig.s3.objects
        refused, _ = rig.deliver(make_command(name="s3-env", files={".env": "A=1\n"}))
        assert refused.state == "rejected" and refused.code == "credential_file"
        assert not [k for k in rig.keys() if k.endswith(".env")]
    finally:
        rig.ledger.close()


def test_delete_removes_the_key():
    s3 = FakeS3()
    s3.objects[("projects", "a/b")] = {}
    S3Store(s3).delete("minio-projects", "a/b")
    assert not s3.objects


@pytest.mark.parametrize("op", ["put", "list", "delete"])
def test_unknown_host_is_a_refusal_and_touches_nothing(op):
    s3 = FakeS3()
    store = S3Store(s3)
    with pytest.raises(Refusal) as info:
        if op == "put":
            store.put("r2-video", "tok/n/index.html", b"x", "text/html")
        elif op == "list":
            store.list_keys("r2-video", "tok/n/")
        else:
            store.delete("r2-video", "tok/n/index.html")
    assert info.value.code == "host_unavailable"
    assert s3.calls == []


def test_share_is_served_as_one_map_entry():
    assert BUCKETS == {"minio-projects": "projects", "minio-share": "share", "minio-private": "artifact-private"}
    s3 = FakeS3()
    store = S3Store(s3)
    store.put("minio-share", "t/n/i.html", b"x", "text/html")
    assert ("share", "t/n/i.html") in s3.objects
    assert store.list_keys("minio-share", "t/n/") == ["t/n/i.html"]
    store.delete("minio-share", "t/n/i.html")
    assert not s3.objects


# ---------------------------------------------------------------- make_client


def test_make_client_without_credentials_fails_before_importing_boto3():
    code = (
        "import sys\n"
        "from artifact_service.adapters.s3_store import make_client, StorageConfigError\n"
        "for env in ({}, {'ARTIFACT_SERVICE_S3_ACCESS_KEY': 'k'}, "
        "{'ARTIFACT_SERVICE_S3_ACCESS_KEY': ' ', 'ARTIFACT_SERVICE_S3_SECRET_KEY': 's'}):\n"
        "    try:\n"
        "        make_client(env)\n"
        "    except StorageConfigError as exc:\n"
        "        assert 'ARTIFACT_SERVICE_S3_ACCESS_KEY' in str(exc) and 'ARTIFACT_SERVICE_S3_SECRET_KEY' in str(exc)\n"
        "    else:\n"
        "        raise SystemExit('no error')\n"
        "assert 'boto3' not in sys.modules\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


def test_make_client_without_boto3_is_a_config_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(StorageConfigError, match="boto3"):
        make_client({s3_store.ACCESS_KEY_ENV: "a", s3_store.SECRET_KEY_ENV: "b"})


def test_make_client_builds_a_path_style_sigv4_client(monkeypatch):
    seen = {}

    class Config:
        def __init__(self, **kw):
            seen["config"] = kw

    class Events:
        @staticmethod
        def register(event, handler):
            seen["events"] = (event, handler)

    class FakeClient:
        meta = type("Meta", (), {"events": Events})()

    client = FakeClient()

    class Boto:
        @staticmethod
        def client(service, **kw):
            seen["client"] = (service, kw)
            return client

    core = type(sys)("botocore")
    cfg = type(sys)("botocore.config")
    cfg.Config = Config
    monkeypatch.setitem(sys.modules, "boto3", Boto)
    monkeypatch.setitem(sys.modules, "botocore", core)
    monkeypatch.setitem(sys.modules, "botocore.config", cfg)
    env = {s3_store.ACCESS_KEY_ENV: "AK", s3_store.SECRET_KEY_ENV: "SK"}
    assert make_client(env) is client
    event, handler = seen["events"]
    assert event == "before-send.s3.PutObject"
    request = type("Req", (), {"headers": {"Expect": "100-continue", "X-Other": "1"}})()
    handler(request)
    assert request.headers == {"X-Other": "1"}  # no 100-continue: a denied put must fail at once
    service, kw = seen["client"]
    assert service == "s3" and kw["endpoint_url"] == "https://s3.delo.sh" and kw["region_name"] == "us-east-1"
    assert seen["config"]["signature_version"] == "s3v4"
    assert seen["config"]["s3"] == {"addressing_style": "path"}
    assert seen["config"]["request_checksum_calculation"] == "when_required"
    assert seen["config"]["connect_timeout"] and seen["config"]["read_timeout"]
    make_client({**env, s3_store.ENDPOINT_ENV: "https://other.example"})
    assert seen["client"][1]["endpoint_url"] == "https://other.example"
    make_client({**env, s3_store.ENDPOINT_ENV: "https://other.example"}, endpoint="https://explicit.example")
    assert seen["client"][1]["endpoint_url"] == "https://explicit.example"


# ---------------------------------------------------------------- pipeline over fake S3


def test_inline_page_lands_in_projects_and_publishes(s3rig):
    env = make_command(files=NON_ASCII)
    outcome, delivery = s3rig.deliver(env)
    assert outcome.state == "published" and delivery.acked == 1
    keys = manifest_keys(env)
    assert s3rig.keys() == keys
    assert keys[0].startswith("bloodbank/2026-12-04/contract-probe-artifact-create/")
    html = s3rig.s3.objects[("projects", "bloodbank/2026-12-04/contract-probe-artifact-create/index.html")]
    css = s3rig.s3.objects[("projects", "bloodbank/2026-12-04/contract-probe-artifact-create/assets/style.css")]
    assert html["ContentType"] == "text/html; charset=utf-8" and css["ContentType"] == "text/css; charset=utf-8"
    assert html["CacheControl"] == css["CacheControl"] == "no-cache, no-transform"
    assert html["Body"] == raw_bytes(NON_ASCII, "index.html") and css["Body"] == raw_bytes(NON_ASCII, "assets/style.css")
    assert not html["Body"].startswith(b"\xef\xbb\xbf")
    # the verifier asked anonymously: no credentials of any kind
    assert s3rig.opener.requests
    for request in s3rig.opener.requests:
        names = {k.lower() for k in dict(request.header_items())}
        assert names <= {"cache-control", "user-agent"} and "authorization" not in names
    assert_wire_valid(s3rig.bus)


def test_verify_mismatch_naks_with_backoff_and_prunes_nothing(s3rig):
    old = make_command(files={"index.html": "<p>old</p>\n", "stale.txt": "stale\n"}, name="keep")
    assert s3rig.deliver(old)[0].state == "published"
    s3rig.opener.corrupt = True
    new = make_command(files={"index.html": "<p>new</p>\n"}, name="keep", requested_at="2026-12-04T17:00:00Z")
    outcome, delivery = s3rig.deliver(new)
    assert outcome.disposition == "nak" and delivery.naks == [1.0] and not delivery.acked
    assert "delete" not in s3rig.s3.calls
    assert any(k.endswith("stale.txt") for k in s3rig.keys())


def test_exhausted_deliveries_answer_failed_with_a_dead_letter(s3rig):
    s3rig.opener.corrupt = True
    env = make_command(files=NON_ASCII)
    outcome, delivery = s3rig.deliver(env, n=MAX_DELIVER)
    assert outcome.state == "failed" and outcome.code == "retries_exhausted"
    assert delivery.acked == 1 and not delivery.naks
    (dead,) = s3rig.ledger.dead_letters()
    assert dead["command_id"] == env["command_id"] and dead["deliveries"] == MAX_DELIVER
    assert "delete" not in s3rig.s3.calls


@pytest.mark.parametrize("failure", ["404", "503", "network"])
def test_verify_404_5xx_and_network_errors_retry(s3rig, failure):
    if failure == "404":
        s3rig.s3.put_object = lambda **kw: None  # the object never lands: GET says 404
    elif failure == "503":
        s3rig.opener.status = 503
    else:
        s3rig.opener.raises = urllib.error.URLError("down")
    outcome, delivery = s3rig.deliver(make_command())
    assert outcome.disposition == "nak" and len(delivery.naks) == 1 and not delivery.acked


def test_a_put_failure_naks_and_sends_no_verify_request(s3rig):
    s3rig.s3.fail_put = OSError("connection reset")
    outcome, delivery = s3rig.deliver(make_command(files=NON_ASCII))
    assert outcome.disposition == "nak" and len(delivery.naks) == 1 and delivery.acked == 0
    assert s3rig.opener.requests == [] and s3rig.s3.objects == {}


def test_republish_with_fewer_files_deletes_the_stale_key_after_verify(s3rig):
    first = make_command(files=NON_ASCII, name="shrink")
    assert s3rig.deliver(first)[0].state == "published"
    assert len(s3rig.keys()) == 2
    second = make_command(files={"index.html": "<p>one file</p>\n"}, name="shrink", requested_at="2026-12-04T17:00:00Z")
    order = []
    real_get, real_delete = s3rig.opener.__call__, s3rig.s3.delete_object
    s3rig.opener.raises = None
    s3rig.verifier._public._opener = lambda req, timeout=None: (order.append("verify"), real_get(req, timeout))[1]
    s3rig.s3.delete_object = lambda **kw: (order.append("delete"), real_delete(**kw))[1]
    outcome, _ = s3rig.deliver(second)
    assert outcome.state == "published"
    assert s3rig.keys() == manifest_keys(second)
    assert order == ["verify", "delete"]


def test_a_delete_error_is_transient(s3rig):
    s3rig.deliver(make_command(files=NON_ASCII, name="shrink"))
    s3rig.s3.fail_delete = OSError("denied")
    second = make_command(files={"index.html": "<p>x</p>\n"}, name="shrink", requested_at="2026-12-04T17:00:00Z")
    outcome, delivery = s3rig.deliver(second)
    assert outcome.disposition == "nak" and len(delivery.naks) == 1


def test_late_resend_is_superseded_and_objects_are_unchanged(s3rig):
    newer = make_command(files={"index.html": "<p>A</p>\n"}, name="late", requested_at="2026-12-04T17:00:00Z")
    assert s3rig.deliver(newer)[0].state == "published"
    before = dict(s3rig.s3.objects)
    older = make_command(files={"index.html": "<p>B</p>\n"}, name="late", requested_at="2026-12-04T15:00:00Z")
    outcome, delivery = s3rig.deliver(older, headers={"Bb-Resend": "1"})
    assert outcome.state == "superseded" and delivery.acked == 1
    assert s3rig.s3.objects == before
    ((_, _), obj), = before.items()
    assert obj["Body"] == b"<p>A</p>\n"


def test_unmapped_host_is_rejected_and_nothing_is_written(s3rig):
    s3rig.pipeline.ports.store = S3Store(s3rig.s3, {"minio-projects": "projects"})  # share not granted
    env = make_command(share=True)
    outcome, delivery = s3rig.deliver(env)
    assert outcome.state == "rejected" and outcome.code == "host_unavailable"
    assert delivery.acked == 1 and not delivery.naks
    assert s3rig.s3.objects == {} and s3rig.s3.calls == []
    assert s3rig.opener.requests == []
    assert_wire_valid(s3rig.bus)


# ---------------------------------------------------------------- share (story 2.3)

TOKEN = "0123456789abcdef" * 2  # a test constant, not a credential
OTHER = "fedcba9876543210" * 2
SHARE_FILES = {"index.html": "<!doctype html><title>Shared</title><p>naïve</p>\n", "assets/a.css": "p{}\n"}


def share_keys(rig):
    return sorted(k for (b, k) in rig.s3.objects if b == "share")


def test_share_is_written_to_the_share_bucket_and_verified_anonymously(s3rig, tmp_path, caplog):
    import logging

    from artifact_service.policy import ContentPolicy

    s3rig.pipeline.ports.policy = ContentPolicy()
    caplog.set_level(logging.DEBUG)
    env = make_command(files=SHARE_FILES, share=True, token=TOKEN, name="shared", allow_link=["grafana.delo.sh"])
    outcome, delivery = s3rig.deliver(env)
    assert outcome.state == "published" and delivery.acked == 1
    assert share_keys(s3rig) == [f"{TOKEN}/shared/assets/a.css", f"{TOKEN}/shared/index.html"]
    assert s3rig.keys() == []  # nothing under projects, no hub pages
    gets = [r.full_url for r in s3rig.opener.requests]
    assert gets and all(u.startswith(f"{PUBLIC}/share/{TOKEN}/shared/") for u in gets)
    sha = hashlib.sha256(TOKEN.encode()).hexdigest()
    reply = s3rig.bus.reply_docs()[-1]
    assert reply["data"]["artifact"]["share_token_sha256"] == sha and "entry_url" not in reply["data"]["artifact"]
    # same token + same bytes (a new command id) is a duplicate; the objects are untouched
    before = dict(s3rig.s3.objects)
    again, _ = s3rig.deliver(make_command(files=SHARE_FILES, share=True, token=TOKEN, name="shared",
                                          allow_link=["grafana.delo.sh"]))
    assert again.state == "duplicate" and s3rig.s3.objects == before
    # a new token is a new artifact at a new prefix; the old share is untouched
    other, _ = s3rig.deliver(make_command(files=SHARE_FILES, share=True, token=OTHER, name="shared"))
    assert other.state == "published"
    assert len(share_keys(s3rig)) == 4
    assert set(before) <= set(s3rig.s3.objects)
    docs = s3rig.bus.reply_docs()
    assert docs[-1]["data"]["artifact"]["artifact_id"] != docs[0]["data"]["artifact"]["artifact_id"]
    # the token is in no reply, no fact, no sqlite byte (db, wal, shm) and no log record
    s3rig.ledger.close()
    wire = "".join(p.decode() for p, _ in s3rig.bus.replies) + json.dumps(s3rig.bus.fact_docs())
    disk = b"".join(f.read_bytes() for f in (tmp_path / "state").iterdir() if f.is_file())
    logs = "\n".join(r.getMessage() for r in caplog.records)
    for secret in (TOKEN, OTHER):
        assert secret not in wire and secret.encode() not in disk and secret not in logs
    assert_wire_valid(s3rig.bus)


def test_an_internal_link_in_a_share_writes_nothing_through_s3(s3rig):
    from artifact_service.policy import ContentPolicy

    s3rig.pipeline.ports.policy = ContentPolicy()
    env = make_command(files={"index.html": "<a href='http://192.168.1.5/'>x</a>\n"}, share=True, token=TOKEN)
    outcome, _ = s3rig.deliver(env)
    assert outcome.state == "rejected" and outcome.code == "internal_link"
    assert s3rig.s3.objects == {} and s3rig.s3.calls == [] and s3rig.opener.requests == []


# ---------------------------------------------------------------- misc


def test_digest_of_a_stored_body_equals_the_declared_sha256(s3rig):
    env = make_command(files=NON_ASCII)
    s3rig.deliver(env)
    for spec in env["data"]["artifact"]["files"]:
        stored = s3rig.s3.objects[("projects", f"bloodbank/2026-12-04/contract-probe-artifact-create/{spec['path']}")]
        assert hashlib.sha256(stored["Body"]).hexdigest() == spec["sha256"]


# ---------------------------------------------------------------- staging (story 2.1)

SHA = hashlib.sha256(b"x").hexdigest()


def _stage(s3, data: bytes) -> str:
    digest = hashlib.sha256(data).hexdigest()
    s3.objects[(STAGING_BUCKET, staging_key(digest))] = {"Body": data}
    return digest


def test_staging_key_is_sha256_slash_hex_and_rejects_anything_else():
    assert STAGING_BUCKET == "artifact-staging"
    assert staging_key(SHA) == f"sha256/{SHA}"
    for bad in ("", "abc", SHA.upper(), SHA[:-1], SHA + "0", "g" * 64, "../" + SHA[3:], None):
        with pytest.raises(ValueError):
            staging_key(bad)  # type: ignore[arg-type]


def test_staging_fetch_reads_the_blob_and_closes_the_body():
    s3 = FakeS3()
    data = b"\x00\xff" * 1024
    digest = _stage(s3, data)
    closed = []

    class Tracking(FakeBody):
        def close(self):
            closed.append(True)
            super().close()

    real = s3.get_object
    s3.get_object = lambda **kw: {"Body": Tracking(real(**kw)["Body"].getvalue())}
    assert S3Staging(s3).fetch(digest) == data
    assert closed == [True]
    assert s3.calls == ["get"]


def test_staging_only_ever_reads_the_staging_bucket():
    s3 = FakeS3()
    digest = _stage(s3, b"blob")
    seen = []
    real = s3.get_object
    s3.get_object = lambda **kw: (seen.append(dict(kw)), real(**kw))[1]
    S3Staging(s3).fetch(digest)
    assert seen == [{"Bucket": "artifact-staging", "Key": f"sha256/{digest}"}]
    assert s3.calls == ["get"]  # no put, no delete, no list


def test_staging_a_read_that_fails_mid_stream_propagates_and_still_closes_the_body():
    s3 = FakeS3()
    closed = []

    class Truncated(FakeBody):
        def read(self, *a):
            raise OSError("read timed out")

        def close(self):
            closed.append(True)
            super().close()

    s3.get_object = lambda **kw: {"Body": Truncated(b"partial")}
    with pytest.raises(OSError, match="timed out"):
        S3Staging(s3).fetch(SHA)
    assert closed == [True]


@pytest.mark.parametrize("code", ["NoSuchKey", "NotFound", "404"])
def test_staging_missing_object_is_staged_blob_missing(code):
    s3 = FakeS3()
    s3.fail_get = FakeClientError(code)
    with pytest.raises(StagedBlobMissing):
        S3Staging(s3).fetch(SHA)


@pytest.mark.parametrize("failure", [FakeClientError("AccessDenied"), FakeClientError("InternalError"), OSError("timeout")])
def test_staging_other_errors_propagate_as_transient(failure):
    s3 = FakeS3()
    s3.fail_get = failure
    with pytest.raises(type(failure)):
        S3Staging(s3).fetch(SHA)


def test_staging_a_bare_exception_without_a_response_is_not_missing():
    s3 = FakeS3()
    s3.fail_get = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        S3Staging(s3).fetch(SHA)


def test_a_3_mib_ref_publishes_through_the_real_adapters(s3rig):
    big = bytes(range(256)) * (3 * 1024 * 4)  # 3 MiB
    files = {"index.html": "<p>big</p>\n", "blob.bin": big}
    env = make_command(files=files, refs={"blob.bin"})
    _stage(s3rig.s3, big)
    outcome, delivery = s3rig.deliver(env)
    assert outcome.state == "published" and delivery.acked == 1
    stored = s3rig.s3.objects[("projects", "bloodbank/2026-12-04/contract-probe-artifact-create/blob.bin")]
    assert hashlib.sha256(stored["Body"]).hexdigest() == hashlib.sha256(big).hexdigest()
    assert len(stored["Body"]) == 3 * 1024 * 1024
    assert s3rig.keys()[0].startswith("bloodbank/")
    # the staging blob is only ever read: still there, never rewritten or deleted
    assert (STAGING_BUCKET, staging_key(hashlib.sha256(big).hexdigest())) in s3rig.s3.objects
    assert "delete" not in s3rig.s3.calls
    assert_wire_valid(s3rig.bus)


def test_a_mixed_inline_and_ref_command_lands_both_files(s3rig):
    files = {"index.html": "<p>mixed</p>\n", "blob.bin": b"B" * 4096}
    env = make_command(files=files, refs={"blob.bin"})
    _stage(s3rig.s3, files["blob.bin"])
    assert s3rig.deliver(env)[0].state == "published"
    assert s3rig.keys() == manifest_keys(env)


def test_a_wrong_staged_blob_is_rejected_and_nothing_is_written(s3rig):
    files = {"index.html": "<p>x</p>\n", "blob.bin": b"B" * 4096}
    env = make_command(files=files, refs={"blob.bin"})
    s3rig.s3.objects[(STAGING_BUCKET, staging_key(hashlib.sha256(files["blob.bin"]).hexdigest()))] = {
        "Body": b"swapped"
    }
    outcome, delivery = s3rig.deliver(env)
    assert outcome.state == "rejected" and outcome.code == "digest_mismatch" and delivery.acked == 1
    assert s3rig.keys() == [] and "put" not in s3rig.s3.calls
    assert s3rig.ledger.row(env["command_id"])["final"] == 1


def test_a_missing_staged_blob_is_failed_retryable_and_a_restage_resend_publishes(s3rig):
    files = {"index.html": "<p>x</p>\n", "blob.bin": b"B" * 4096}
    env = make_command(files=files, refs={"blob.bin"})
    outcome, delivery = s3rig.deliver(env)
    assert outcome.state == "failed" and outcome.code == "staged_blob_missing" and delivery.acked == 1
    (reply,) = s3rig.bus.reply_docs()
    assert reply["data"]["error"]["retryable"] is True
    assert s3rig.keys() == [] and "put" not in s3rig.s3.calls
    assert s3rig.ledger.row(env["command_id"])["final"] == 0
    _stage(s3rig.s3, files["blob.bin"])
    assert s3rig.deliver(env, n=2)[0].state == "published"
    assert s3rig.ledger.row(env["command_id"])["final"] == 1


def test_a_vanishing_blob_through_the_adapter_writes_nothing(s3rig):
    files = {"a.bin": b"A" * 2048, "b.bin": b"B" * 2048, "index.html": "<p>x</p>\n"}
    env = make_command(files=files, refs={"a.bin", "b.bin"})
    _stage(s3rig.s3, files["a.bin"])
    gone = _stage(s3rig.s3, files["b.bin"])
    real = s3rig.s3.get_object

    def get(**kw):
        out = real(**kw)
        s3rig.s3.objects.pop((STAGING_BUCKET, staging_key(gone)), None)  # expires after the first read
        return out

    s3rig.s3.get_object = get
    outcome, _ = s3rig.deliver(env)
    assert outcome.state == "failed" and outcome.code == "staged_blob_missing"
    assert "put" not in s3rig.s3.calls and s3rig.keys() == []
    assert s3rig.ledger.row(env["command_id"])["final"] == 0


def test_an_access_denied_read_naks_with_backoff(s3rig):
    files = {"index.html": "<p>x</p>\n", "blob.bin": b"B" * 4096}
    env = make_command(files=files, refs={"blob.bin"})
    s3rig.s3.fail_get = FakeClientError("AccessDenied")
    outcome, delivery = s3rig.deliver(env)
    assert outcome.disposition == "nak" and delivery.naks == [1.0] and not delivery.acked
    assert s3rig.keys() == []


# ---------------------------------------------------------------- private (story 5.1)

PRIVATE_FILES = {"index.html": "<!doctype html><title>Captured</title><p>naïve</p>\n", "assets/a.css": "p{}\n"}


def private_keys(rig):
    return sorted(k for (b, k) in rig.s3.objects if b == "artifact-private")


def test_private_is_written_to_artifact_private_and_verified_with_an_authenticated_get(s3rig):
    env = make_command(files=PRIVATE_FILES, private=True, name="captured")
    outcome, delivery = s3rig.deliver(env)
    assert outcome.state == "published" and delivery.acked == 1
    assert private_keys(s3rig) == ["bloodbank/captured/assets/a.css", "bloodbank/captured/index.html"]
    assert s3rig.keys() == [] and share_keys(s3rig) == []  # nothing under projects (no hubs) or share
    assert s3rig.opener.requests == []  # the anonymous verifier was never asked
    assert s3rig.s3.calls.count("get") >= 2  # the authenticated read-back, once per file
    reply = s3rig.bus.reply_docs()[-1]
    assert reply["data"]["artifact"]["host"] == "minio-private"
    wire = json.dumps(s3rig.bus.reply_docs()) + json.dumps(s3rig.bus.fact_docs())
    assert "entry_url" not in wire and "share_token_sha256" not in wire and "url_date" not in wire
    assert "artifact-private" not in wire and "s3.delo.sh" not in wire.replace(PUBLIC, "")
    # the same bytes again: duplicate, the head re-verified by an authenticated GET, nothing rewritten
    before, gets = dict(s3rig.s3.objects), s3rig.s3.calls.count("get")
    again, _ = s3rig.deliver(make_command(files=PRIVATE_FILES, private=True, name="captured"))
    assert again.state == "duplicate" and s3rig.s3.objects == before
    assert s3rig.s3.calls.count("get") > gets and s3rig.opener.requests == []
    assert_wire_valid(s3rig.bus)


def test_private_republish_with_other_bytes_supersedes_and_prunes_stale_objects(s3rig):
    s3rig.deliver(make_command(files=PRIVATE_FILES, private=True, name="captured"))
    s3rig.s3.objects[("artifact-private", "bloodbank/captured/old.txt")] = {"Body": b"x"}
    s3rig.s3.objects[("artifact-private", "bloodbank/captured-2/keep.txt")] = {"Body": b"x"}
    nxt = make_command(files={"index.html": "<p>v2</p>\n"}, private=True, name="captured", requested_at="2026-12-04T17:00:00Z")
    assert s3rig.deliver(nxt)[0].state == "published"
    assert private_keys(s3rig) == ["bloodbank/captured-2/keep.txt", "bloodbank/captured/index.html"]


def test_s3_verifier_hashes_the_body_and_closes_it():
    s3 = FakeS3()
    S3Store(s3).put("minio-private", "bloodbank/n/a.html", b"hello", "text/html")
    bodies = []
    real = s3.get_object

    def spy(**kw):
        out = real(**kw)
        bodies.append(out["Body"])
        return out

    s3.get_object = spy
    verifier = S3Verifier(s3)
    assert verifier.sha256("minio-private", "bloodbank/n/a.html") == hashlib.sha256(b"hello").hexdigest()
    assert bodies[0].closed
    assert s3.calls[-1] == "get"


@pytest.mark.parametrize("code", ["NoSuchKey", "NotFound", "404"])
def test_s3_verifier_missing_key_is_none(code):
    s3 = FakeS3()
    s3.fail_get = FakeClientError(code)
    assert S3Verifier(s3).sha256("minio-private", "bloodbank/n/a.html") is None


@pytest.mark.parametrize("code", ["AccessDenied", "InternalError", "SlowDown"])
def test_s3_verifier_other_errors_raise_for_a_transient_retry(code):
    s3 = FakeS3()
    s3.fail_get = FakeClientError(code)
    with pytest.raises(FakeClientError):
        S3Verifier(s3).sha256("minio-private", "bloodbank/n/a.html")
    s3.fail_get = ConnectionError("reset")
    with pytest.raises(ConnectionError):
        S3Verifier(s3).sha256("minio-private", "bloodbank/n/a.html")


def test_s3_verifier_refuses_a_host_with_no_bucket_and_asks_nothing():
    s3 = FakeS3()
    with pytest.raises(Refusal) as info:
        S3Verifier(s3).sha256("r2-video", "tok/n/a.html")
    assert info.value.code == "host_unavailable" and s3.calls == []


def test_the_anonymous_verifier_is_never_asked_about_the_private_host():
    rec = []

    def opener(request, timeout=None):
        rec.append(request)
        raise AssertionError("an anonymous GET went out for a private host")

    with pytest.raises(Refusal) as info:
        HttpsVerifier(PUBLIC, opener=opener).sha256("minio-private", "bloodbank/n/a.html")
    assert info.value.code == "host_unavailable" and rec == []
    assert "minio-private" not in HttpsVerifier(PUBLIC, opener=opener)._buckets


def test_the_router_sends_each_host_to_the_verifier_that_can_read_it():
    calls = []

    class Fake:
        def __init__(self, name):
            self.name = name

        def sha256(self, host, key):
            calls.append((self.name, host))
            return None

    router = RoutingVerifier(Fake("https"), Fake("s3"))
    for host in ("minio-projects", "minio-share", "minio-private"):
        router.sha256(host, "k")
    assert calls == [("https", "minio-projects"), ("https", "minio-share"), ("s3", "minio-private")]
