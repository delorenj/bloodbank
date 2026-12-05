"""Bus-runtime logic with no NATS client: consumer config, overlap, lanes, progress."""
from __future__ import annotations

import copy
import json
import threading
import time
from pathlib import Path

import pytest

from artifact_service import runtime
from artifact_service.fake_storage import AllowAllPolicy, MemoryStore, MemoryVerifier
from artifact_service.ledger import Ledger
from artifact_service.pipeline import MAX_DELIVER, Pipeline, Ports
from artifact_service.runtime import (
    ConsumerPlan,
    Lanes,
    OverlapError,
    ProgressThrottle,
    RuntimeRefused,
    consumer_config,
    lane_for,
    overlapping_consumers,
    plan_consumer,
    subjects_overlap,
)
from conftest import PUBLIC, T0, FakeBus, FakeDelivery, make_command, manifest_keys, view_of

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "jsz_commands.json"
CREATE_FILTER, DELETE_FILTER = runtime.FILTER_SUBJECTS
FILTER = CREATE_FILTER


def jsz():
    return json.loads(FIXTURE.read_text())


def with_consumer(doc, name, **config):
    doc = copy.deepcopy(doc)
    detail = doc["account_details"][0]["stream_detail"][0]
    detail["consumer_detail"].append({"name": name, "config": config})
    detail["state"]["consumer_count"] += 1
    return doc


def eventually(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# ---------------------------------------------------------------- consumer config


def test_consumer_config_is_canonical():
    cfg = consumer_config()
    assert cfg["durable_name"] == "bloodbank-artifact-service"
    # One durable serves both commands (story 5.3): the plain single filter is gone.
    assert cfg["filter_subjects"] == [
        "bloodbank.cmd.project.artifact.create",
        "bloodbank.cmd.project.artifact.delete",
    ]
    assert "filter_subject" not in cfg
    assert cfg["ack_policy"] == "explicit"
    assert cfg["deliver_policy"] == "all"  # a workqueue stream refuses "new"
    assert cfg["ack_wait"] == 120 * 1_000_000_000
    assert cfg["max_deliver"] == MAX_DELIVER == 20


# ---------------------------------------------------------------- overlap


@pytest.mark.parametrize(
    "a,b,expected",
    [
        ("bloodbank.cmd.project.artifact.create", "bloodbank.cmd.project.artifact.create", True),
        ("bloodbank.cmd.>", "bloodbank.cmd.project.artifact.create", True),
        ("bloodbank.cmd.project.>", "bloodbank.cmd.project.artifact.create", True),
        ("bloodbank.cmd.project.*.create", "bloodbank.cmd.project.artifact.create", True),
        ("bloodbank.cmd.*.*.*", "bloodbank.cmd.project.artifact.create", True),
        ("bloodbank.cmd.project.artifact.*", "bloodbank.cmd.project.artifact.>", True),
        (">", "bloodbank.cmd.project.artifact.create", True),
        ("bloodbank.cmd.project.artifact.delete", "bloodbank.cmd.project.artifact.create", False),
        ("bloodbank.cmd.agent.>", "bloodbank.cmd.project.artifact.create", False),
        ("bloodbank.rpy.>", "bloodbank.cmd.project.artifact.create", False),
        ("bloodbank.cmd.project.artifact", "bloodbank.cmd.project.artifact.create", False),
        ("bloodbank.cmd.project.artifact.create.extra", "bloodbank.cmd.project.artifact.create", False),
        ("bloodbank.cmd.project.artifact.>", "bloodbank.cmd.project.artifact", False),  # > needs a token
        ("bloodbank.cmd.*", "bloodbank.cmd.project.artifact.create", False),  # * is one token
    ],
)
def test_subjects_overlap_truth_table(a, b, expected):
    assert subjects_overlap(a, b) is expected
    assert subjects_overlap(b, a) is expected


def test_live_shaped_jsz_has_no_overlap():
    assert overlapping_consumers(jsz(), runtime.STREAM, runtime.DURABLE, FILTER) == []


def test_overlap_reads_filter_subject_and_filter_subjects_and_skips_our_own_durable():
    doc = with_consumer(jsz(), "wide", filter_subject="bloodbank.cmd.>")
    doc = with_consumer(doc, "multi", filter_subjects=["bloodbank.cmd.agent.x.y", "bloodbank.cmd.project.>"])
    doc = with_consumer(doc, "nofilter")  # no filter = the whole stream
    doc = with_consumer(doc, runtime.DURABLE, filter_subject=FILTER)  # ours: skipped
    names = {n for n, _ in overlapping_consumers(doc, runtime.STREAM, runtime.DURABLE, FILTER)}
    assert names == {"wide", "multi", "nofilter"}


def test_the_delete_subject_is_overlap_checked_too():
    for flt in ("bloodbank.cmd.project.artifact.delete", "bloodbank.cmd.project.artifact.*"):
        doc = with_consumer(jsz(), "grabs-delete", filter_subject=flt)
        with pytest.raises(OverlapError) as info:
            plan_consumer(None, doc)
        assert "grabs-delete" in str(info.value)
        assert "artifact.delete" in str(info.value) and "artifact.create" in str(info.value)
    # a durable on create only still overlaps (create is half of ours)
    with pytest.raises(OverlapError):
        plan_consumer(consumer_config(), with_consumer(jsz(), "grabs-create", filter_subject=CREATE_FILTER))


def test_incomplete_inventory_or_missing_stream_is_refused():
    doc = jsz()
    doc["account_details"][0]["stream_detail"][0]["state"]["consumer_count"] += 1
    with pytest.raises(RuntimeRefused):
        overlapping_consumers(doc, runtime.STREAM, runtime.DURABLE, FILTER)
    with pytest.raises(RuntimeRefused):
        overlapping_consumers({"account_details": []}, runtime.STREAM, runtime.DURABLE, FILTER)


# ---------------------------------------------------------------- consumer plan


def test_plan_creates_a_missing_durable_when_jsz_is_clean():
    assert plan_consumer(None, jsz()) == ConsumerPlan("create")


def test_plan_names_the_overlapping_durable_and_never_creates():
    doc = with_consumer(jsz(), "someone-else", filter_subject="bloodbank.cmd.project.>")
    with pytest.raises(OverlapError) as info:
        plan_consumer(None, doc)
    assert "someone-else" in str(info.value)
    with pytest.raises(OverlapError):  # also when ours already exists
        plan_consumer(consumer_config(), doc)


def test_plan_without_jsz_refuses_create_but_binds_existing():
    with pytest.raises(RuntimeRefused):
        plan_consumer(None, None, "URLError")
    assert plan_consumer(consumer_config(), None, "URLError") == ConsumerPlan("bind")


def test_plan_binds_an_identical_durable_and_updates_a_drifted_one():
    assert plan_consumer(consumer_config(), jsz()) == ConsumerPlan("bind")
    drifted = consumer_config() | {"ack_wait": 30 * 1_000_000_000, "max_deliver": 5}
    plan = plan_consumer(drifted, jsz())
    assert plan.action == "update" and set(plan.drift) == {"ack_wait", "max_deliver"}
    multi = consumer_config() | {"filter_subjects": [FILTER, "bloodbank.cmd.x.y.z"]}
    assert "filter_subjects" in plan_consumer(multi, jsz()).drift
    # the old single filter (the live durable before story 5.3) is drift, not a bind
    legacy = {k: v for k, v in consumer_config().items() if k != "filter_subjects"} | {"filter_subject": FILTER}
    plan = plan_consumer(legacy, jsz())
    assert plan.action == "update" and set(plan.drift) == {"filter_subject", "filter_subjects"}
    # a reordered list is the same config
    reordered = consumer_config() | {"filter_subjects": [DELETE_FILTER, CREATE_FILTER]}
    assert plan_consumer(reordered, jsz()) == ConsumerPlan("bind")


# ---------------------------------------------------------------- lanes


def test_lane_classification():
    def payload(kind):
        return json.dumps({"data": {"artifact": {"kind": kind}}})

    for kind in ("page", "file", "folder"):
        assert lane_for(payload(kind)) == "fast"
    for kind in ("video", "gallery"):
        assert lane_for(payload(kind)) == "heavy"
    # a delete carries no kind (the artifact is addressed, not described): it takes the fast lane
    assert lane_for(json.dumps({"data": {"artifact": {"host": "r2-video", "name": "x"}}})) == "fast"
    for junk in (b"not json", b"{}", b"[]", b"null", json.dumps({"data": {"artifact": {"kind": 7}}})):
        assert lane_for(junk) == "fast"


class Gate:
    def __init__(self):
        self.release = threading.Event()
        self.started: list = []
        self._lock = threading.Lock()

    def __call__(self, delivery):
        with self._lock:
            self.started.append(delivery)
        assert self.release.wait(10)


def page():
    return FakeDelivery(json.dumps({"data": {"artifact": {"kind": "page"}}}))


def video():
    return FakeDelivery(json.dumps({"data": {"artifact": {"kind": "video"}}}))


def test_fast_lane_runs_four_and_the_fifth_waits_with_progress():
    gate = Gate()
    lanes = Lanes(gate)
    try:
        deliveries = [page() for _ in range(5)]
        for d in deliveries:
            assert lanes.submit(d) == "fast"
        assert eventually(lambda: len(gate.started) == 4)
        time.sleep(0.1)
        assert len(gate.started) == 4  # never more than four at once
        counts = lanes.counts()
        assert counts["fast"] == {"running": 4, "queued": 1}
        queued = next(d for d in deliveries if d not in gate.started)
        before = queued.progress_calls
        assert lanes.tick() == 1
        assert queued.progress_calls == before + 1  # only the queued one is ticked
        assert all(d.progress_calls == 0 for d in gate.started)
        gate.release.set()
        assert eventually(lanes.idle)
        assert len(gate.started) == 5
    finally:
        gate.release.set()
        lanes.shutdown()


def test_heavy_lane_is_one_wide_and_independent_of_the_fast_lane():
    gate = Gate()
    lanes = Lanes(gate)
    try:
        for _ in range(4):
            lanes.submit(page())
        assert eventually(lambda: len(gate.started) == 4)
        v1, v2 = video(), video()
        assert lanes.submit(v1) == "heavy" and lanes.submit(v2) == "heavy"
        assert eventually(lambda: v1 in gate.started)  # not blocked by the full fast lane
        time.sleep(0.1)
        assert v2 not in gate.started  # concurrency 1
        assert lanes.counts()["heavy"] == {"running": 1, "queued": 1}
        gate.release.set()
        assert eventually(lanes.idle)
        assert v2 in gate.started
    finally:
        gate.release.set()
        lanes.shutdown()


def test_free_slots_bounds_the_total_in_the_system():
    gate = Gate()
    lanes = Lanes(gate)
    try:
        assert lanes.free_slots() == 5
        for _ in range(3):
            lanes.submit(page())
        assert eventually(lambda: lanes.free_slots() == 2)
        for _ in range(4):
            lanes.submit(page())  # overflow the fast lane: 4 running + 3 queued
        assert lanes.free_slots() == 0
    finally:
        gate.release.set()
        lanes.shutdown()


def test_shutdown_returns_the_deliveries_that_never_started():
    gate = Gate()
    lanes = Lanes(gate)
    deliveries = [page() for _ in range(6)]
    for d in deliveries:
        lanes.submit(d)
    assert eventually(lambda: len(gate.started) == 4)
    threading.Timer(0.2, gate.release.set).start()
    leftover = lanes.shutdown()
    assert len(leftover) == 2 and set(map(id, leftover)).isdisjoint(map(id, gate.started))


def test_shutdown_past_the_stop_grace_kills_the_running_children_once_then_waits():
    """systemd SIGKILLs the unit at TimeoutStopSec, but an encoder child in a ``heavy`` scope is not
    in the unit's cgroup: past the grace the lanes call ``on_grace`` (kill the children) so the
    running command ends (nak, redelivered after the restart) instead of orphaning ffmpeg."""
    release = threading.Event()
    calls = []

    def on_grace():
        calls.append(1)
        release.set()  # the killed child returns, the handler finishes
        return 1

    lanes = Lanes(lambda d: release.wait(10), stop_grace=0.2, on_grace=on_grace)
    lanes.submit(video())
    queued = video()
    lanes.submit(queued)
    assert eventually(lambda: lanes.counts()["heavy"]["running"] == 1)
    started = time.monotonic()
    leftover = lanes.shutdown()
    assert calls == [1] and time.monotonic() - started < 5
    assert leftover == [queued]  # never started: the caller naks it


def test_work_that_ends_inside_the_stop_grace_is_never_killed():
    calls = []
    lanes = Lanes(lambda d: time.sleep(0.1), stop_grace=5, on_grace=lambda: calls.append(1))
    lanes.submit(video())
    assert eventually(lambda: lanes.counts()["heavy"]["running"] == 1)
    lanes.shutdown()
    assert calls == []


def test_a_failing_on_grace_still_lets_shutdown_finish():
    release = threading.Event()

    def on_grace():
        release.set()
        raise OSError("no such process")

    lanes = Lanes(lambda d: release.wait(10), stop_grace=0.1, on_grace=on_grace)
    lanes.submit(video())
    assert eventually(lambda: lanes.counts()["heavy"]["running"] == 1)
    assert lanes.shutdown() == []


def test_a_handler_exception_does_not_kill_the_lane():
    seen = []

    def handler(delivery):
        seen.append(delivery)
        raise ValueError("boom")

    lanes = Lanes(handler)
    lanes.submit(page())
    lanes.submit(page())
    assert eventually(lambda: len(seen) == 2 and lanes.idle())
    lanes.shutdown()


# ---------------------------------------------------------------- throttle


def test_progress_throttle_passes_one_per_interval():
    now = [100.0]
    throttle = ProgressThrottle(15.0, clock=lambda: now[0])
    assert throttle.ready() is True  # first call fires
    for t in (101.0, 110.0, 114.9):
        now[0] = t
        assert throttle.ready() is False
    now[0] = 115.0
    assert throttle.ready() is True
    now[0] = 129.0
    assert throttle.ready() is False


# ---------------------------------------------------------------- lanes + pipeline end to end


def test_lanes_with_the_real_pipeline_and_fake_storage_reach_published(tmp_path):
    store = MemoryStore()
    bus = FakeBus()
    ledger = Ledger(tmp_path / "fake-storage.sqlite3")
    try:
        pipeline = Pipeline(
            ledger,
            Ports(store=store, verifier=MemoryVerifier(store), bus=bus, policy=AllowAllPolicy(), clock=lambda: T0),
            public_base=PUBLIC,
        )
        lanes = Lanes(pipeline.handle)
        commands = [make_command(name=f"lane-e2e-{i}") for i in range(6)]
        deliveries = [FakeDelivery(c) for c in commands]
        for d in deliveries:
            lanes.submit(d)
        assert eventually(lambda: lanes.idle() and all(d.acked == 1 for d in deliveries))
        lanes.shutdown()

        replies = bus.reply_docs()
        assert sorted(r["data"]["command_id"] for r in replies) == sorted(c["command_id"] for c in commands)
        assert {r["data"]["state"] for r in replies} == {"published"}
        assert all(r["causationid"] == r["data"]["command_id"] for r in replies)
        for command in commands:
            for key in manifest_keys(command):
                assert store.get("minio-projects", key) is not None
        assert len(bus.facts_by_id) == 6  # every fact drained from the outbox
        counts = ledger.counts()
        assert counts["ledger"] == {"published": 6}
        assert counts["outbox_pending"] == 0 and counts["dead_letters"] == 0
    finally:
        ledger.close()


def test_fake_storage_objects_are_verified_by_hash():
    store = MemoryStore()
    store.put("minio-projects", "p/2026-12-04/n/index.html", b"hello", "text/html")
    verifier = MemoryVerifier(store)
    import hashlib

    assert verifier.sha256("minio-projects", "p/2026-12-04/n/index.html") == hashlib.sha256(b"hello").hexdigest()
    assert verifier.sha256("minio-projects", "missing") is None
    assert store.list_keys("minio-projects", "p/") == ["p/2026-12-04/n/index.html"]
    store.delete("minio-projects", "p/2026-12-04/n/index.html")
    assert store.list_keys("minio-projects", "p/") == []


# ---------------------------------------------------------------- video settings (story 3.3)


def test_video_settings_default_and_read_the_env(tmp_path):
    default = runtime.Settings.from_env({})
    assert default.video_base == "https://v.delo.sh" and default.video_work_root is None
    custom = runtime.Settings.from_env(
        {"ARTIFACT_SERVICE_VIDEO_BASE": "https://videos.example.test", "ARTIFACT_SERVICE_VIDEO_WORK": str(tmp_path / "w")}
    )
    assert custom.video_base == "https://videos.example.test" and custom.video_work_root == tmp_path / "w"
    assert custom.resolved_video_work_root() == tmp_path / "w"


def test_the_video_work_root_defaults_beside_the_state_file(tmp_path):
    state = tmp_path / "st" / "state.sqlite3"
    assert runtime.Settings.from_env({}, state=state).resolved_video_work_root() == tmp_path / "st" / "video-work"
    fake = runtime.Settings.from_env({}, fake_storage=True)
    assert fake.resolved_video_work_root().name == "video-work"
    assert fake.resolved_video_work_root().parent == fake.resolved_state_path().parent
