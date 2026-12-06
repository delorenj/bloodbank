"""The nats-py adapter against a stub ``nats`` module: no real NATS, no nats-py needed."""
from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import json
import re
import sys
import threading
import time
import types
from types import SimpleNamespace

import pytest

from artifact_service import runtime
from artifact_service.runtime import OverlapError, RuntimeRefused, Settings, consumer_config
from conftest import FakeDelivery

INFO = f"$JS.API.CONSUMER.INFO.{runtime.STREAM}.{runtime.DURABLE}"
CREATE = f"$JS.API.CONSUMER.DURABLE.CREATE.{runtime.STREAM}.{runtime.DURABLE}"


class StubTimeout(Exception):
    pass


@pytest.fixture
def nb(monkeypatch):
    """artifact_service.adapters.nats_bus imported over a stub ``nats`` package."""
    stub = types.ModuleType("nats")
    errors = types.ModuleType("nats.errors")
    errors.TimeoutError = StubTimeout
    stub.errors = errors
    monkeypatch.setitem(sys.modules, "nats", stub)
    monkeypatch.setitem(sys.modules, "nats.errors", errors)
    monkeypatch.delitem(sys.modules, "artifact_service.adapters.nats_bus", raising=False)
    module = importlib.import_module("artifact_service.adapters.nats_bus")
    yield module
    sys.modules.pop("artifact_service.adapters.nats_bus", None)
    import artifact_service.adapters as pkg

    if hasattr(pkg, "nats_bus"):
        delattr(pkg, "nats_bus")


@pytest.fixture
def loop_thread():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


class StubConn:
    """``request`` answers from a script of {subject: dict} and records every call."""

    def __init__(self, script):
        self.script = script
        self.calls: list[tuple[str, dict | None]] = []

    async def request(self, subject, payload=b"", timeout=None):
        self.calls.append((subject, json.loads(payload) if payload else None))
        return SimpleNamespace(data=json.dumps(self.script[subject]).encode())

    def subjects(self):
        return [s for s, _ in self.calls]


def clean_jsz(monkeypatch, nb):
    doc = json.loads((__import__("pathlib").Path(__file__).parent / "fixtures" / "jsz_commands.json").read_text())
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: doc)


# ---------------------------------------------------------------- ensure_consumer


def test_ensure_consumer_creates_when_info_is_404(nb, monkeypatch):
    clean_jsz(monkeypatch, nb)
    nc = StubConn({INFO: {"error": {"code": 404}}, CREATE: {"config": {}}})
    assert asyncio.run(nb.ensure_consumer(nc, Settings())) == "create"
    assert nc.subjects() == [INFO, CREATE]
    body = nc.calls[1][1]
    assert body["action"] == "create" and body["stream_name"] == runtime.STREAM
    assert body["config"] == consumer_config()


def test_ensure_consumer_updates_a_drifted_durable(nb, monkeypatch):
    clean_jsz(monkeypatch, nb)
    drifted = consumer_config() | {"ack_wait": 30 * 1_000_000_000}
    nc = StubConn({INFO: {"config": drifted}, CREATE: {"config": {}}})
    assert asyncio.run(nb.ensure_consumer(nc, Settings())) == "update"
    assert nc.subjects() == [INFO, CREATE] and nc.calls[1][1]["action"] == "update"


def test_ensure_consumer_updates_the_live_single_filter_durable_to_two_filters(nb, monkeypatch):
    """The durable that ran before story 5.3 has a plain ``filter_subject``: it is drift, and the
    update carries both subjects as ``filter_subjects`` (no plain filter alongside)."""
    clean_jsz(monkeypatch, nb)
    legacy = {k: v for k, v in consumer_config().items() if k != "filter_subjects"}
    legacy["filter_subject"] = "bloodbank.cmd.project.artifact.create"
    nc = StubConn({INFO: {"config": legacy}, CREATE: {"config": {}}})
    assert asyncio.run(nb.ensure_consumer(nc, Settings())) == "update"
    sent = nc.calls[1][1]
    assert sent["action"] == "update"
    assert sent["config"]["filter_subjects"] == [
        "bloodbank.cmd.project.artifact.create",
        "bloodbank.cmd.project.artifact.delete",
    ]
    assert "filter_subject" not in sent["config"]


def test_ensure_consumer_binds_an_identical_durable_without_a_create_call(nb, monkeypatch):
    clean_jsz(monkeypatch, nb)
    nc = StubConn({INFO: {"config": consumer_config()}})
    assert asyncio.run(nb.ensure_consumer(nc, Settings())) == "bind"
    assert nc.subjects() == [INFO]


def test_ensure_consumer_refuses_a_non_404_info_error(nb, monkeypatch):
    clean_jsz(monkeypatch, nb)
    nc = StubConn({INFO: {"error": {"code": 503, "description": "jetstream unavailable"}}})
    with pytest.raises(RuntimeRefused):
        asyncio.run(nb.ensure_consumer(nc, Settings()))
    assert nc.subjects() == [INFO]


# ---------------------------------------------------------------- bus, delivery, bridge


def test_jsbus_publishes_reply_and_fact_with_the_envelope_id_as_msg_id(nb, loop_thread):
    sent = []

    class Js:
        async def publish(self, subject, payload, timeout=None, headers=None):
            sent.append((subject, payload, headers))

    bus = nb.JsBus(Js(), loop_thread)
    reply = {"id": "11111111-1111-4111-8111-111111111111"}
    fact = {"id": "22222222-2222-5222-8222-222222222222"}
    bus.publish_reply(json.dumps(reply).encode(), reply["id"])
    bus.publish_fact(json.dumps(fact).encode(), fact["id"])
    assert sent[0][0] == "bloodbank.rpy.project.artifact.create"
    assert sent[0][2] == {"Nats-Msg-Id": reply["id"]}
    assert sent[1][0] == "bloodbank.evt.project.artifact.published"
    assert sent[1][2] == {"Nats-Msg-Id": fact["id"]}


def test_jsbus_publishes_on_the_envelopes_own_subject(nb, loop_thread):
    sent = []

    class Js:
        async def publish(self, subject, payload, timeout=None, headers=None):
            sent.append((subject, headers))

    bus = nb.JsBus(Js(), loop_thread)
    bus.publish_reply(b"{}", "r1", subject="bloodbank.rpy.project.artifact.delete")
    bus.publish_fact(b"{}", "f1", subject="bloodbank.evt.project.artifact.deleted")
    bus.publish_reply(b"{}", "r2", subject=None)  # no subject: the create default
    bus.publish_fact(b"{}", "f2")
    assert [s for s, _ in sent] == [
        "bloodbank.rpy.project.artifact.delete",
        "bloodbank.evt.project.artifact.deleted",
        "bloodbank.rpy.project.artifact.create",
        "bloodbank.evt.project.artifact.published",
    ]
    assert [h["Nats-Msg-Id"] for _, h in sent] == ["r1", "f1", "r2", "f2"]


def test_jsdelivery_nak_passes_the_delay_through(nb, loop_thread):
    naks = []

    class Msg:
        data = b"{}"
        headers = {"Bb-Resend": "1"}
        metadata = SimpleNamespace(num_delivered=3)

        async def nak(self, delay=None):
            naks.append(delay)

    delivery = nb.JsDelivery(Msg(), loop_thread)
    assert delivery.num_delivered == 3 and delivery.headers == {"Bb-Resend": "1"}
    delivery.nak(7.5)
    assert naks == [7.5]


def test_bridge_cancels_the_coroutine_on_timeout(nb, loop_thread, monkeypatch):
    monkeypatch.setattr(nb, "BRIDGE_TIMEOUT_S", 0.05)
    cancelled = threading.Event()

    async def forever():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with pytest.raises(concurrent.futures.TimeoutError):
        nb._bridge(loop_thread, forever())
    assert cancelled.wait(5)


# ---------------------------------------------------------------- run loop


def _runtime(
    nb, tmp_path, sub, *, stream_state=None, published=None, hubs=None, policy=None, staging=None,
    settings_kw=None, **runtime_kw,
):
    from artifact_service.fake_storage import AllowAllPolicy, MemoryStore, MemoryVerifier
    from artifact_service.ledger import Ledger

    class Js:
        bound: list = []  # (durable, stream) of every pull_subscribe_bind

        async def pull_subscribe_bind(self, durable, stream=None, **k):
            self.bound.append((durable, stream))
            return sub

        async def pull_subscribe(self, *a, **k):  # the old single-subject path must not come back
            raise AssertionError("the runtime must bind the durable, not derive a filter from a subject")

        async def stream_info(self, name):
            if stream_state is None:
                raise RuntimeError("no stream info in the stub")
            return SimpleNamespace(state=SimpleNamespace(**stream_state))

        async def publish(self, subject, payload, timeout=None, headers=None):
            if published is None:
                raise RuntimeError("no publish in the stub")
            published.append((subject, json.loads(payload), headers))

    class Nc:
        closed = False

        def jetstream(self):
            return Js()

        async def request(self, subject, payload=b"", timeout=None):
            return SimpleNamespace(data=json.dumps({"config": consumer_config()}).encode())

        async def flush(self, timeout=None):
            pass

        async def close(self):
            Nc.closed = True

    async def connect(*a, **k):
        return Nc()

    nb.nats.connect = connect
    settings = Settings(fake_storage=True, textfile=tmp_path / "artifact-service.prom", **(settings_kw or {}))
    store = MemoryStore()
    ledger = Ledger(tmp_path / "s.sqlite3")
    policy = policy or AllowAllPolicy()
    runtime_ = nb.Runtime(
        settings, ledger, store, MemoryVerifier(store), policy, hubs=hubs, staging=staging, **runtime_kw
    )
    return runtime_, ledger, settings


def test_fetch_that_keeps_failing_exits_after_15_in_a_row(nb, tmp_path, monkeypatch):
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: (_ for _ in ()).throw(OSError("monitor down")))
    monkeypatch.setattr(nb, "FETCH_RETRY_S", 0)
    attempts = []

    class Sub:
        async def fetch(self, n, timeout=None):
            attempts.append(n)
            raise RuntimeError("consumer deleted")

    shut = []

    class RecordingLanes(runtime.Lanes):
        def shutdown(self):
            shut.append(True)
            return super().shutdown()

    monkeypatch.setattr(nb, "Lanes", RecordingLanes)
    rt, ledger, settings = _runtime(nb, tmp_path, Sub())
    try:
        with pytest.raises(RuntimeRefused, match="15 times in a row"):
            asyncio.run(rt.run())
    finally:
        ledger.close()
    assert len(attempts) == 15
    assert shut == [True]  # the lanes wind down before the connection closes
    assert settings.textfile.exists()  # only a CLEAN stop removes it


def test_the_runtime_sweeps_an_unrescued_failed_row_to_abandoned_at_start(nb, tmp_path, monkeypatch):
    """DW-22: the service itself gives a retryable failed row nobody resent for 14 days its terminal fate."""
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: (_ for _ in ()).throw(OSError("monitor down")))
    monkeypatch.setattr(nb, "FETCH_RETRY_S", 0)

    class Sub:
        async def fetch(self, n, timeout=None):
            raise RuntimeError("consumer deleted")

    rt, ledger, _settings = _runtime(nb, tmp_path, Sub())
    try:
        for command_id, when in (("old", "2020-01-01T00:00:00Z"), ("young", "2999-01-01T00:00:00Z")):
            ledger.commit(command_id=command_id, idempotency_key="k", artifact_id="a", state="failed",
                          final=False, reply_json="{}", now=when)
        with pytest.raises(RuntimeRefused):
            asyncio.run(rt.run())
        assert ledger.row("old")["state"] == "abandoned" and ledger.row("old")["final"] == 1
        assert ledger.row("young")["state"] == "failed" and ledger.row("young")["final"] == 0
    finally:
        ledger.close()


def test_a_failing_orphan_sweep_never_stops_the_runtime(nb, tmp_path):
    rt, ledger, _settings = _runtime(nb, tmp_path, object())
    try:
        class Boom:
            def sweep_orphans(self):
                raise RuntimeError("db locked")

        rt.pipeline = Boom()
        rt._sweep_orphans()  # logged, not raised
    finally:
        ledger.close()


def test_an_empty_batch_resets_the_failure_count(nb, tmp_path, monkeypatch):
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: (_ for _ in ()).throw(OSError("monitor down")))
    monkeypatch.setattr(nb, "FETCH_RETRY_S", 0)
    script = ["fail"] * 14 + ["empty"] + ["fail"] * 14

    class Sub:
        calls = 0

        async def fetch(self, n, timeout=None):
            Sub.calls += 1
            step = script.pop(0) if script else None
            if step == "empty":
                raise StubTimeout()
            if step == "fail":
                raise RuntimeError("blip")
            rt.stop()
            return []

    rt, ledger, settings = _runtime(nb, tmp_path, Sub())
    try:
        assert asyncio.run(rt.run()) == 0  # 14 + 14 failures never reach 15 consecutive
    finally:
        ledger.close()
    assert Sub.calls == 30
    assert not settings.textfile.exists()  # clean stop removed the textfile


def test_runtime_forwards_staging_to_the_pipeline_ports(nb, tmp_path, monkeypatch):
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: (_ for _ in ()).throw(OSError("monitor down")))
    staging = object()

    class Sub:
        async def fetch(self, n, timeout=None):
            rt.stop()
            return []

    for given in (staging, None):
        rt, ledger, _ = _runtime(nb, tmp_path, Sub(), staging=given)
        try:
            assert asyncio.run(rt.run()) == 0
        finally:
            ledger.close()
        assert rt.pipeline.ports.staging is given


def test_runtime_forwards_the_video_ports_and_the_video_base_to_the_pipeline(nb, tmp_path, monkeypatch):
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: (_ for _ in ()).throw(OSError("monitor down")))
    ports = dict(video=object(), encoder=object(), purger=object(), video_check=object())
    current = []

    class Sub:
        async def fetch(self, n, timeout=None):
            current[-1].stop()
            return []

    def run(**kw):
        rt, ledger, _ = _runtime(nb, tmp_path, Sub(), **kw)
        current.append(rt)
        try:
            assert asyncio.run(rt.run()) == 0
        finally:
            ledger.close()
        return rt.pipeline

    wired = run(settings_kw={"video_base": "https://videos.example.test"}, **ports)
    got = wired.ports
    assert (got.video, got.encoder, got.purger, got.video_check) == tuple(ports.values())
    assert wired.video_base == "https://videos.example.test"
    # an unwired unit passes none of them: kind video is then kind_not_served
    bare = run()
    assert (bare.ports.video, bare.ports.encoder, bare.ports.purger, bare.ports.video_check) == (None,) * 4
    assert bare.video_base == "https://v.delo.sh"


def test_a_bare_asyncio_timeout_is_an_empty_batch_too(nb, tmp_path, monkeypatch):
    """nats-py's batch fetch raises asyncio.TimeoutError (not its own subclass) when the server's
    408 lands just before the client deadline: that is an idle service, not a fetch failure."""
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: (_ for _ in ()).throw(OSError("monitor down")))
    monkeypatch.setattr(nb, "FETCH_RETRY_S", 0)
    script = ["fail"] * 14 + ["bare"] + ["fail"] * 14

    class Sub:
        calls = 0

        async def fetch(self, n, timeout=None):
            Sub.calls += 1
            step = script.pop(0) if script else None
            if step == "bare":
                raise asyncio.TimeoutError()
            if step == "fail":
                raise RuntimeError("blip")
            rt.stop()
            return []

    rt, ledger, settings = _runtime(nb, tmp_path, Sub())
    try:
        assert asyncio.run(rt.run()) == 0
    finally:
        ledger.close()
    assert Sub.calls == 30


class StubMsg:
    """A JetStream message: records ack / nak / in_progress."""

    def __init__(self, data: bytes, num_delivered: int = 1):
        self.data = data
        self.headers = None
        self.metadata = SimpleNamespace(num_delivered=num_delivered)
        self.acks = 0
        self.naks: list = []
        self.progress = 0
        self.acked = threading.Event()

    async def ack(self):
        self.acks += 1
        self.acked.set()

    async def nak(self, delay=None):
        self.naks.append(delay)

    async def in_progress(self):
        self.progress += 1


def _command_bytes(name: str) -> bytes:
    from datetime import datetime, timezone

    from conftest import make_command

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return json.dumps(make_command(name=name, requested_at=now)).encode()


def test_run_loop_takes_a_fetched_command_to_published_and_writes_metrics(nb, tmp_path, monkeypatch):
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: (_ for _ in ()).throw(OSError("monitor down")))
    published: list = []
    msg = StubMsg(_command_bytes("run-loop-e2e"))
    seen_textfile: list[str] = []

    class Sub:
        calls = 0

        async def fetch(self, n, timeout=None):
            Sub.calls += 1
            if Sub.calls == 1:
                seen_textfile.append(settings.textfile.read_text())
                return [msg]
            await asyncio.to_thread(msg.acked.wait, 10)
            rt.stop()
            return []

    rt, ledger, settings = _runtime(
        nb, tmp_path, Sub(), stream_state={"bytes": 4242, "messages": 7}, published=published
    )
    try:
        assert asyncio.run(rt.run()) == 0
        counts = ledger.counts()
    finally:
        ledger.close()

    assert msg.acks == 1 and msg.naks == []
    replies = [doc for subject, doc, _ in published if subject == runtime.REPLY_SUBJECT]
    facts = [doc for subject, doc, _ in published if subject == runtime.FACT_SUBJECT]
    assert [r["data"]["state"] for r in replies] == ["published"]
    assert [f["id"] for f in facts] == replies[0]["data"]["event_ids"][:1]  # drained by the loop
    assert all(h == {"Nats-Msg-Id": doc["id"]} for _, doc, h in published)
    assert counts["ledger"] == {"published": 1} and counts["outbox_pending"] == 0
    text = seen_textfile[0]
    assert "artifact_service_stream_bytes 4242" in text
    assert "artifact_service_stream_messages 7" in text
    assert "artifact_service_outbox_pending 0" in text and "artifact_service_dead_letters 0" in text
    assert "artifact_service_fake_storage 1" in text
    assert not settings.textfile.exists()  # clean stop


def _drive(nb, tmp_path, monkeypatch, payloads, *, answered, hubs_for=None, policy=None, published=None):
    """Run the loop over a script of messages (one per fetch); returns (runtime, ledger, last textfile)."""
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: (_ for _ in ()).throw(OSError("monitor down")))
    monkeypatch.setattr(nb, "METRICS_EVERY_S", 0)  # rewrite the textfile on every loop pass
    msgs = [StubMsg(p) for p in payloads]
    seen: dict = {}

    class Sub:
        calls = 0

        async def fetch(self, n, timeout=None):
            if Sub.calls < len(msgs):
                msg = msgs[Sub.calls]
                Sub.calls += 1
                return [msg]
            Sub.calls += 1
            deadline = time.monotonic() + 10
            while sum(rt.stats.snapshot()["commands"].values()) < answered and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            if Sub.calls > len(msgs) + 1:  # one loop pass after the last record rewrote the textfile
                seen["text"] = settings.textfile.read_text()
                rt.stop()
            return []

    rt, ledger, settings = _runtime(nb, tmp_path, Sub(), published=published if published is not None else [])
    if hubs_for is not None:
        rt._hubs = hubs_for(rt._store)
    if policy is not None:
        rt._policy = policy
    try:
        assert asyncio.run(rt.run()) == 0
    finally:
        ledger.close()
    return rt, seen["text"], msgs


def test_command_counters_cover_answered_commands_only_and_never_a_replay(nb, tmp_path, monkeypatch):
    from conftest import make_command

    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    first = make_command(name="count-a", requested_at=now)
    same_content = make_command(name="count-a", requested_at=now)  # new command id: duplicate
    bad = json.loads(json.dumps(first))
    bad["command_id"] = bad["id"] = bad["correlationid"] = "00000000-0000-4000-8000-000000000001"
    bad["data"]["artifact"]["kind"] = "nonsense"  # fails the contract: rejected before validation
    payloads = [json.dumps(x).encode() for x in (first, same_content, first, bad)]  # 3rd = replay of 1st
    rt, text, msgs = _drive(nb, tmp_path, monkeypatch, payloads, answered=3)
    assert all(m.acks == 1 for m in msgs)
    assert (
        'artifact_service_commands_total{state="published",kind="page",host="minio-projects"} 1' in text
    )
    assert 'artifact_service_commands_total{state="duplicate",kind="page",host="minio-projects"} 1' in text
    assert 'artifact_service_commands_total{state="rejected",kind="unknown",host="unknown"} 1' in text
    assert text.count("artifact_service_commands_total{") == 3  # the replay added nothing
    assert 'artifact_service_command_seconds_count{kind="page"} 2' in text
    assert 'artifact_service_command_seconds_count{kind="unknown"} 1' in text
    assert re.search(r"^artifact_service_last_success_timestamp \d+(\.\d+)?$", text, re.M)
    labels = set(re.findall(r"[{,](\w+)=", text))
    assert labels == {"state", "kind", "host"}
    assert first["command_id"] not in text and "count-a" not in text  # never an id, a slug or a name


def test_last_success_is_seeded_from_the_ledger_at_start(nb, tmp_path, monkeypatch):
    seeded: list = []
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: (_ for _ in ()).throw(OSError("monitor down")))
    textfiles: list[str] = []

    class Sub:
        async def fetch(self, n, timeout=None):
            textfiles.append(settings.textfile.read_text())
            rt.stop()
            return []

    rt, ledger, settings = _runtime(nb, tmp_path, Sub())
    ledger.commit(
        command_id="c1", idempotency_key="k1", artifact_id=None, state="published", final=True,
        reply_json="{}", now="2026-12-04T16:00:00Z",
    )
    ledger.commit(
        command_id="c2", idempotency_key="k2", artifact_id=None, state="rejected", final=True,
        reply_json="{}", now="2026-12-04T17:00:00Z",
    )
    try:
        assert asyncio.run(rt.run()) == 0
    finally:
        ledger.close()
    assert "artifact_service_last_success_timestamp 1796400000" in textfiles[0]  # 16:00Z, not the 17:00 rejection
    assert "artifact_service_commands_total" not in textfiles[0]  # nothing answered by this process yet


def test_the_runtime_passes_policy_and_hubs_to_the_pipeline(nb, tmp_path, monkeypatch):
    from artifact_service.hubs import StoreHubs
    from artifact_service.policy import ContentPolicy
    from conftest import make_command

    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ok = make_command(name="wired-ok", requested_at=now)
    bad = make_command(name="wired-bad", requested_at=now, files={".env": "SECRET=1\n"})
    published: list = []
    rt, text, _ = _drive(
        nb,
        tmp_path,
        monkeypatch,
        [json.dumps(ok).encode(), json.dumps(bad).encode()],
        answered=2,
        hubs_for=lambda store: StoreHubs(store, "0123456789abcdef", "https://s3.delo.sh"),
        policy=ContentPolicy(),
        published=published,
    )
    replies = [doc for subject, doc, _ in published if subject == runtime.REPLY_SUBJECT]
    # The fast lane runs both commands at once, so replies arrive in either order: match by command.
    by_command = {r["data"]["command_id"]: r["data"] for r in replies}
    assert len(replies) == 2 and set(by_command) == {ok["command_id"], bad["command_id"]}
    assert by_command[ok["command_id"]]["state"] == "published"
    assert by_command[ok["command_id"]]["indexes"]["project_index_url"].endswith(
        "/projects/bloodbank/index-0123456789abcdef.html"
    )
    assert by_command[bad["command_id"]]["state"] == "rejected"
    assert by_command[bad["command_id"]]["error"]["code"] == "credential_file"
    keys = [k for (_, k) in rt._store._objects]
    assert not any(k.endswith(".env") for k in keys)
    assert 'state="rejected",kind="page",host="minio-projects"' in text


def test_stop_naks_a_delivery_that_never_started(nb, tmp_path, monkeypatch):
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: (_ for _ in ()).throw(OSError("monitor down")))
    monkeypatch.setattr(runtime, "LANE_SIZES", {"fast": 1, "heavy": 1})
    first, second = StubMsg(_command_bytes("held-a")), StubMsg(_command_bytes("held-b"))
    release = threading.Event()
    loops: list = []

    class Sub:
        async def fetch(self, n, timeout=None):
            assert n == 2 and not loops  # the lanes are full after this batch: no second fetch
            loops.append(asyncio.get_running_loop())
            return [first, second]  # both pages: one runs, one queues behind it

    rt, ledger, _ = _runtime(nb, tmp_path, Sub(), published=[])

    def held(delivery):
        loops[0].call_soon_threadsafe(rt.stop)  # stop while this one runs and the other waits
        threading.Timer(1.5, release.set).start()  # outlasts the loop's 0.5 s full-lanes sleep
        release.wait(10)

    rt._handle = held
    try:
        assert asyncio.run(rt.run()) == 0
    finally:
        ledger.close()
    assert first.naks == []
    assert second.naks == [0]  # never started: naked for immediate redelivery


def test_jsdelivery_ack_and_a_throttled_progress(nb, loop_thread):
    now = [100.0]
    msg = StubMsg(b"{}")
    delivery = nb.JsDelivery(msg, loop_thread, runtime.ProgressThrottle(15.0, clock=lambda: now[0]))
    delivery.ack()
    assert msg.acks == 1
    for _ in range(3):
        delivery.progress()
    assert msg.progress == 1  # one +WPI per interval, however often the pipeline asks
    now[0] += 15.0
    delivery.progress()
    assert msg.progress == 2


def test_jsdelivery_swallows_a_failed_progress(nb, loop_thread):
    class Broken(StubMsg):
        async def in_progress(self):
            raise RuntimeError("connection lost")

    nb.JsDelivery(Broken(b"{}"), loop_thread).progress()  # must not raise


def test_ensure_consumer_refuses_an_overlap_without_creating(nb, monkeypatch):
    doc = json.loads((__import__("pathlib").Path(__file__).parent / "fixtures" / "jsz_commands.json").read_text())
    stream = doc["account_details"][0]["stream_detail"][0]
    stream["consumer_detail"][0]["config"]["filter_subject"] = "bloodbank.cmd.project.>"
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: doc)
    for info in ({"error": {"code": 404}}, {"config": consumer_config()}):
        nc = StubConn({INFO: info})
        with pytest.raises(OverlapError, match="bloodbank-hermes-gateway"):
            asyncio.run(nb.ensure_consumer(nc, Settings()))
        assert nc.subjects() == [INFO]  # no CREATE went out


def test_ensure_consumer_refuses_to_create_when_jsz_is_down(nb, monkeypatch):
    monkeypatch.setattr(nb, "fetch_jsz", lambda url: (_ for _ in ()).throw(OSError("monitor down")))
    nc = StubConn({INFO: {"error": {"code": 404}}})
    with pytest.raises(RuntimeRefused):
        asyncio.run(nb.ensure_consumer(nc, Settings()))
    assert nc.subjects() == [INFO]


# ---------------------------------------------------------------- exit codes


@pytest.mark.parametrize(
    "exc,code",
    [
        (OverlapError([("other", "bloodbank.cmd.>")]), 3),
        (RuntimeRefused("transient"), 1),
    ],
)
def test_run_exit_codes_for_refusals(nb, tmp_path, monkeypatch, exc, code):
    from artifact_service.__main__ import main

    async def refuse(self):
        raise exc

    monkeypatch.setattr(nb.Runtime, "run", refuse)
    assert main(["run", "--fake-storage", "--state", str(tmp_path / "s.sqlite3")]) == code


def test_jsdelivery_carries_the_stream_sequence(nb, loop_thread):
    class Msg:
        data = b"{}"
        headers = None
        metadata = SimpleNamespace(num_delivered=1, sequence=SimpleNamespace(stream=42, consumer=7))

    assert nb.JsDelivery(Msg(), loop_thread).stream_seq == 42

    class Bare:
        data = b"{}"
        headers = None
        metadata = SimpleNamespace(num_delivered=1)

    assert nb.JsDelivery(Bare(), loop_thread).stream_seq is None  # unordered, never an error
