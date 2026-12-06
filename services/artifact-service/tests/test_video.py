"""Story 3.2: the service encodes video. One test per I/O-matrix row, over fakes (no ffmpeg), plus
the work-dir sweep, the real subprocess runner, the local sink, streamed staging reads, the player
page, and one real-ffmpeg encode that is skipped where ffmpeg is not installed."""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from artifact_service import contract, pipeline as pipeline_mod, policy as policy_mod
from artifact_service.adapters.s3_store import S3Staging
from artifact_service.pipeline import MAX_DELIVER, Pipeline, Ports, Refusal, StagedBlobMissing
from artifact_service.video import (
    AUDIOGRAM_FONT,
    _Job,
    LocalVideoSink,
    RunResult,
    MediaRejected,
    NoSpace,
    RunnerTimeout,
    SubprocessRunner,
    ToolNotFound,
    VideoEncoder,
    Workspace,
    caption_label,
    output_bytes_bound,
    render_page,
)
from conftest import (
    FIXTURES,
    PUBLIC,
    VIDEO_CAPTIONS,
    VIDEO_POSTER,
    VIDEO_SOURCE,
    VIDEO_TOKEN,
    Crash,
    FakeDelivery,
    assert_wire_valid,
    make_video_command,
    probe_json,
)

TOKEN_PREFIX = VIDEO_TOKEN + "/"
NAME = "contract-probe-video"
HEAVY = "/opt/fake/heavy"


@pytest.fixture
def v(rig):
    return rig(video=True)


def replies(r):
    return r.bus.reply_docs()


def terminal(r):
    return [d for d in replies(r) if d["data"]["state"] != "accepted"][-1]


def sink_paths(r):
    return sorted(k[len(TOKEN_PREFIX):] for k in r.vsink.keys())


def fact_of(r):
    (doc,) = r.bus.fact_docs()
    return doc


# ---------------------------------------------------------------- happy path


def test_happy_path_accepted_then_published_and_the_sink_holds_the_outputs(v):
    env = make_video_command(v)
    outcome, delivery = v.deliver(env)
    assert (outcome.disposition, outcome.state, outcome.kind, outcome.host) == ("acked", "published", "video", "r2-video")
    assert v.states() == ["accepted", "published"]
    accepted, published = replies(v)
    entry = f"https://v.delo.sh/{VIDEO_TOKEN}/{NAME}"
    assert accepted["data"]["artifact"]["entry_url"] == entry == published["data"]["artifact"]["entry_url"]
    assert "share_token_sha256" not in published["data"]["artifact"]
    assert "event_ids" not in accepted["data"]  # interim: no fact yet
    assert v.ledger.row(env["command_id"])["state"] == "published"  # accepted is never ledgered

    # the outputs: <name>-<sha10>.mp4/.jpg/.vtt and the page, all under the token
    paths = sink_paths(v)
    assert NAME in paths
    assert sorted(re.sub(r"-[0-9a-f]{10}", "-H", p) for p in paths) == [NAME, f"{NAME}-H.jpg", f"{NAME}-H.mp4", f"{NAME}-H.vtt"]
    by_ext = {p.rsplit(".", 1)[-1] if "." in p else "page": v.vsink.objects[TOKEN_PREFIX + p] for p in paths}
    assert by_ext["mp4"][1:] == ("video/mp4", "public, max-age=31536000, immutable, no-transform")
    assert by_ext["jpg"][1] == "image/jpeg" and by_ext["vtt"][1] == "text/vtt"
    assert by_ext["page"][1:] == ("text/html; charset=utf-8", "public, max-age=60, no-transform")

    # the fact is over the OUTPUT manifest, never the source
    fact = fact_of(v)
    files = fact["data"]["artifact"]["files"]
    assert sorted(f["path"] for f in files) == paths
    for f in files:
        assert hashlib.sha256(v.vsink.objects[TOKEN_PREFIX + f["path"]][0]).hexdigest() == f["sha256"]
    assert "talk.mp4" not in {f["path"] for f in files}
    assert fact["data"]["artifact"]["entry_url"] == entry
    assert fact["data"]["artifact"]["host"] == "r2-video" and fact["data"]["origin"]["basis"] == "artifact_service"
    assert fact["id"] != env["idempotency_key"] and published["data"]["event_ids"] == [fact["id"]]
    assert fact["id"] == contract.fact_event_id(contract.validate_command(env), outputs=files)
    assert_wire_valid(v.bus)

    # the transcode ran under heavy, probes did not; progress went out while it ran
    (encode,) = v.runner.encodes()
    assert encode[:2] == [HEAVY, "ffmpeg"]
    for call in v.runner.calls:
        if call not in v.runner.encodes():
            assert call[0] in ("ffprobe", "ffmpeg"), call  # probe, poster, captions: no heavy
    assert delivery.progress_calls > 3
    # nothing sat in the work root after the answer
    assert v.work_dirs() == []
    # the order: accepted reply, then encode, then the sink writes, page last, then one commit
    log = v.log
    last = lambda tag: len(log) - 1 - log[::-1].index(tag)  # noqa: E731
    assert log.index("reply") < log.index("run") < log.index("vput") < last("vverify")
    assert last("vput") < last("vverify") < log.index("purge") < log.index("vcheck")  # put, verify, purge, public check
    assert v.vsink.put_count == 4
    assert v.ledger.pending_outbox() == [] and len(v.bus.facts_by_id) == 1  # the outbox drained the fact


def test_page_is_the_last_put_and_nothing_reaches_the_sink_before_the_fact_is_built(v, monkeypatch):
    seen = []
    real = contract.build_fact

    def spy(*a, **kw):
        seen.append(("fact", v.vsink.put_count))
        return real(*a, **kw)

    monkeypatch.setattr(contract, "build_fact", spy)
    order = []
    real_put = v.vsink.put_file
    v.vsink.put_file = lambda key, path, ct, cc, sha: (order.append(key.rsplit("/", 1)[-1]), real_put(key, path, ct, cc, sha))[1]
    v.deliver(make_video_command(v))
    assert seen[-1] == ("fact", 0)
    assert order[-1] == NAME and len(order) == 4


def test_the_source_is_streamed_and_rehashed_and_the_policy_sees_small_files(v, monkeypatch):
    env = make_video_command(v)
    v.deliver(env)
    assert v.staging.fetch_to_calls == 3
    items = v.policy.last_items
    assert [i.file.path for i in items] == ["talk.mp4", "poster.jpg", "captions.srt"]
    assert items[2].data == VIDEO_CAPTIONS  # under KEY_SCAN_LIMIT: real bytes


def test_a_file_at_the_key_scan_limit_is_passed_with_empty_data(v, monkeypatch):
    monkeypatch.setattr(policy_mod, "KEY_SCAN_LIMIT", len(VIDEO_SOURCE))
    v.deliver(make_video_command(v))
    items = {i.file.path: i.data for i in v.policy.last_items}
    assert items["talk.mp4"] == b"" and items["poster.jpg"] == VIDEO_POSTER


def test_a_staging_port_without_fetch_to_is_read_through_fetch(v):

    class Plain:  # no fetch_to attribute at all
        def __init__(self, inner):
            self.inner = inner

        def fetch(self, sha):
            return self.inner.fetch(sha)

    v.pipeline.ports.staging = Plain(v.staging)
    outcome, _ = v.deliver(make_video_command(v))
    assert outcome.state == "published"


def test_a_policy_refusal_rejects_and_cleans_up(v):
    v.policy.refusal = Refusal("key_material", "no")
    outcome, _ = v.deliver(make_video_command(v))
    assert (outcome.state, outcome.code) == ("rejected", "key_material")
    assert v.work_dirs() == [] and not v.vsink.objects and v.runner.calls == []


# ---------------------------------------------------------------- replay, duplicate, supersede


def test_replay_is_byte_identical_with_no_accepted_no_encode_no_put(v):
    env = make_video_command(v)
    v.deliver(env)
    first = v.bus.replies[-1][0]
    calls, puts = len(v.runner.calls), v.vsink.put_count
    n = len(v.bus.replies)
    outcome, delivery = v.deliver(env, n=2)
    assert outcome.replayed and delivery.acked == 1
    assert v.bus.replies[n][0] == first and len(v.bus.replies) == n + 1  # exactly one reply, no accepted
    assert len(v.runner.calls) == calls and v.vsink.put_count == puts


def test_duplicate_is_accepted_then_duplicate_with_the_first_fact_and_no_encode(v):
    first = make_video_command(v)
    v.deliver(first)
    fact_id = fact_of(v)["id"]
    calls, puts = len(v.runner.calls), v.vsink.put_count
    second = make_video_command(v, command_id=None, requested_at="2026-12-04T16:20:00Z")
    assert second["idempotency_key"] == first["idempotency_key"] and second["command_id"] != first["command_id"]
    outcome, _ = v.deliver(second)
    assert outcome.state == "duplicate"
    assert v.states() == ["accepted", "published", "accepted", "duplicate"]
    assert terminal(v)["data"]["event_ids"] == [fact_id]
    assert len(v.runner.calls) == calls and v.vsink.put_count == puts
    assert len(v.bus.facts_by_id) == 1
    assert_wire_valid(v.bus)


def test_duplicate_with_a_missing_output_rebuilds_instead(v):
    first = make_video_command(v)
    v.deliver(first)
    victim = next(k for k in v.vsink.keys() if k.endswith(".jpg"))
    del v.vsink.objects[victim]
    second = make_video_command(v, requested_at="2026-12-04T16:20:00Z")
    outcome, _ = v.deliver(second)
    assert outcome.state == "published" and victim in v.vsink.objects
    assert len(v.runner.encodes()) == 2  # a lost object is not a duplicate


def test_a_deleted_location_republished_with_the_same_key_is_published_not_duplicate(v):
    first = make_video_command(v)
    v.deliver(first)
    assert v.ledger.tombstone(contract.validate_command(first).location)
    again = make_video_command(v, requested_at="2026-12-04T16:20:00Z")
    outcome, _ = v.deliver(again)
    assert outcome.state == "published"
    assert len(v.runner.encodes()) == 2  # a deleted head is never answered from the old fact


def test_a_late_resend_older_than_the_head_is_superseded_after_accepted(v):
    newest = make_video_command(v, requested_at="2026-12-04T16:30:00Z", title="Newest")
    v.deliver(newest, seq=5)
    older = make_video_command(v, requested_at="2026-12-04T16:10:00Z", title="Older")
    outcome, _ = v.deliver(older, n=1, headers={"Bb-Resend": "1"}, seq=9)
    assert outcome.state == "superseded"
    assert v.states() == ["accepted", "published", "accepted", "superseded"]
    assert len(v.runner.encodes()) == 1 and len(v.bus.facts_by_id) == 1


def test_an_out_of_order_older_video_without_resend_is_superseded(v):
    newest = make_video_command(v, requested_at="2026-12-04T16:30:00Z", title="Newest")
    v.deliver(newest, seq=5)
    older = make_video_command(v, requested_at="2026-12-04T16:10:00Z", title="Older")
    outcome, _ = v.deliver(older, n=1, seq=3)  # no Bb-Resend: it simply arrived out of order
    assert outcome.state == "superseded"
    assert len(v.runner.encodes()) == 1 and len(v.bus.facts_by_id) == 1


# ---------------------------------------------------------------- crash safety


def test_crash_mid_encode_recovers_and_publishes_once_with_exactly_the_outputs(v):
    env = make_video_command(v)
    v.runner.crash_encode = True
    with pytest.raises(Crash):
        v.deliver(env)
    key_dir = v.work_root / env["idempotency_key"]
    assert key_dir.is_dir() and not (key_dir / "done.json").exists()  # a partial, never resumed
    assert not v.vsink.objects

    v.restart()  # the process died: recover() runs in Pipeline.__init__
    assert v.work_dirs() == []
    outcome, _ = v.deliver(env, n=2)
    assert outcome.state == "published"
    assert len(v.bus.facts_by_id) == 1
    assert sink_paths(v) == sorted(f["path"] for f in fact_of(v)["data"]["artifact"]["files"])
    assert v.work_dirs() == []


def test_failure_after_the_encode_keeps_the_finished_encode_and_the_resume_does_not_encode_twice(v):
    env = make_video_command(v)
    v.vsink.fail_put = OSError("sink down")
    outcome, delivery = v.deliver(env)
    assert outcome.disposition == "nak" and delivery.naks and delivery.acked == 0
    key_dir = v.work_root / env["idempotency_key"]
    assert (key_dir / "done.json").is_file() and not (key_dir / "src").exists()
    assert len(v.runner.encodes()) == 1

    v.vsink.fail_put = None
    calls = len(v.runner.calls)
    outcome, _ = v.deliver(env, n=2)
    assert outcome.state == "published"
    assert len(v.runner.calls) == calls  # no probe, no ffmpeg: the finished encode was reused
    assert v.work_dirs() == []
    assert v.staging.fetch_to_calls == 3  # nothing fetched again either


def test_a_resend_with_a_new_command_id_reuses_the_finished_encode(v):
    first = make_video_command(v)
    v.vsink.fail_put = OSError("down")
    v.deliver(first)
    v.vsink.fail_put = None
    second = make_video_command(v, requested_at="2026-12-04T16:20:00Z")
    outcome, _ = v.deliver(second)
    assert outcome.state == "published" and len(v.runner.encodes()) == 1


def test_a_failed_verify_after_write_is_transient_and_keeps_the_encode(v):
    env = make_video_command(v)
    v.vsink.corrupt = True
    outcome, _ = v.deliver(env)
    assert outcome.disposition == "nak"
    assert (v.work_root / env["idempotency_key"] / "done.json").is_file()
    assert not v.bus.facts_by_id and v.ledger.row(env["command_id"]) is None


def test_stale_objects_under_the_token_are_pruned_after_verify(v):
    v.vsink.objects[TOKEN_PREFIX + f"{NAME}-0000000000.mp4"] = (b"old", "video/mp4", "x")
    v.deliver(make_video_command(v))
    assert TOKEN_PREFIX + f"{NAME}-0000000000.mp4" in v.vsink.deletes
    assert not any("0000000000" in k for k in v.vsink.keys())


# ---------------------------------------------------------------- media failures


@pytest.mark.parametrize(
    "override",
    [
        (lambda a: "ffprobe" in a[0] and a[-1].endswith("0.mp4"), RunResult(1, "", "moov atom not found")),
        (lambda a: "libx264" in a, RunResult(1, "", "Error while opening encoder")),
        (lambda a: a[0] == "ffmpeg" and a[-1].endswith("poster.jpg"), RunResult(1, "", "bad frame")),
    ],
    ids=["probe", "encode", "poster"],
)
def test_ffprobe_or_ffmpeg_refusing_the_media_is_one_rejected_reply_and_an_ack(v, override):
    v.runner.overrides.append(override)
    env = make_video_command(v)
    outcome, delivery = v.deliver(env)
    assert (outcome.disposition, outcome.state, outcome.code) == ("acked", "rejected", "media_rejected")
    assert delivery.acked == 1 and not delivery.naks
    assert v.states() == ["accepted", "rejected"]
    error = terminal(v)["data"]["error"]
    assert error["retryable"] is False and str(v.work_root) not in error["message"]
    assert v.ledger.row(env["command_id"])["final"] == 1  # never retried
    assert not v.vsink.objects and not v.bus.facts_by_id and v.work_dirs() == []
    assert_wire_valid(v.bus)


def test_a_source_with_no_video_or_audio_stream_is_rejected(v):
    v.runner.source_probe = probe_json(streams=[{"index": 0, "codec_type": "subtitle"}])
    outcome, _ = v.deliver(make_video_command(v))
    assert (outcome.state, outcome.code) == ("rejected", "media_rejected")
    assert "no video or audio stream" in terminal(v)["data"]["error"]["message"]


def test_unparseable_probe_output_is_rejected(v):
    v.runner.source_probe = "not json"
    outcome, _ = v.deliver(make_video_command(v))
    assert (outcome.state, outcome.code) == ("rejected", "media_rejected")


def test_an_audio_source_of_unknown_duration_is_rejected(v):
    v.runner.source_probe = probe_json(audio_only=True, acodec="opus", duration=0)
    env = make_video_command(v, poster=None, captions=None, at_seconds=None, source_name="note.ogg")
    outcome, _ = v.deliver(env)
    assert (outcome.state, outcome.code) == ("rejected", "media_rejected")
    assert "duration is unknown" in terminal(v)["data"]["error"]["message"]
    assert not any("showwaves" in a for c in v.runner.calls for a in c)


def test_ffprobe_not_available_numbers_parse_as_zero(tmp_path):
    data = json.loads(probe_json(audio_only=True, acodec="opus"))
    data["format"].update(duration="N/A", bit_rate="N/A")
    info = _Job._parse_probe(data, tmp_path)
    assert info["duration"] == 0 and info["kbps"] == 0
    data = json.loads(probe_json(vcodec="h264", pix_fmt="yuv420p", width=640, height=360))
    data["format"].update(duration="N/A", bit_rate="N/A")
    assert _Job._parse_probe(data, tmp_path)["duration"] == 0


def test_a_poster_seek_is_clamped_to_just_before_the_end(v):
    env = make_video_command(v, poster=None, captions=None, at_seconds=11.95)  # the output is 12 s
    outcome, _ = v.deliver(env)
    assert outcome.state == "published"
    poster = next(c for c in v.runner.calls if c[-1].endswith("poster.jpg"))
    assert poster[poster.index("-ss") + 1] == "11.900"


def test_a_relative_work_root_never_leaks_into_a_message(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    enc = VideoEncoder("rel-work", runner=None, heavy=None)
    job = _Job(enc, enc.workspace("k"), lambda: None)
    text = f"cannot open {tmp_path}/rel-work/k/src/0.mp4 and rel-work/k/src/1.mp4"
    cleaned = job.scrub(text)
    assert str(tmp_path) not in cleaned and "<work>" in cleaned


def test_rejection_messages_never_carry_absolute_paths(v):
    leaky = f"{v.work_root}/abc/src/0.mp4: Invalid data; also /home/someone/secret/file.mp4 here"
    v.runner.overrides.append((lambda a: "libx264" in a, RunResult(1, "", leaky)))
    v.deliver(make_video_command(v))
    message = terminal(v)["data"]["error"]["message"]
    assert "/home" not in message and str(v.work_root) not in message
    assert "<work>" in message and len(message) <= 300


def test_a_timeout_is_rejected_media_timeout_and_final(v):
    v.runner.overrides.append((lambda a: "libx264" in a, RunnerTimeout("ffmpeg")))
    env = make_video_command(v)
    outcome, delivery = v.deliver(env)
    assert (outcome.state, outcome.code) == ("rejected", "media_timeout") and delivery.acked == 1
    assert terminal(v)["data"]["error"]["retryable"] is False
    assert v.work_dirs() == []


def test_a_killed_encode_naks_with_backoff_and_dead_letters_at_delivery_20(v):
    v.runner.overrides.append((lambda a: "libx264" in a, RunResult(-9, "", "")))
    env = make_video_command(v)
    outcome, delivery = v.deliver(env)
    assert outcome.disposition == "nak" and delivery.naks == [1.0]
    assert v.work_dirs() == []  # a nak keeps only a finished encode, and there is none
    outcome, delivery = v.deliver(env, n=MAX_DELIVER)
    assert outcome.disposition == "acked" and outcome.code == "retries_exhausted"
    assert terminal(v)["data"]["state"] == "failed"
    (dead,) = v.ledger.dead_letters()
    assert dead["command_id"] == env["command_id"]
    assert v.work_dirs() == [] and not v.vsink.objects


def test_a_missing_tool_is_transient(v):
    v.runner.overrides.append((lambda a: True, ToolNotFound("ffprobe")))
    outcome, delivery = v.deliver(make_video_command(v))
    assert outcome.disposition == "nak" and delivery.naks and v.work_dirs() == []


def test_a_disk_that_fills_mid_encode_answers_insufficient_disk_failed_and_retryable(v):
    v.runner.overrides.append(
        (lambda a: "libx264" in a, RunResult(1, "", "Error writing trailer: No space left on device"))
    )
    env = make_video_command(v)
    outcome, delivery = v.deliver(env)
    assert (outcome.state, outcome.code) == ("failed", "insufficient_disk")
    error = terminal(v)["data"]["error"]
    assert error["retryable"] is True and v.ledger.row(env["command_id"])["final"] == 0
    assert v.work_dirs() == [] and not v.vsink.objects


@pytest.mark.parametrize("rc", [137, 139])
def test_a_signal_style_exit_code_naks_instead_of_rejecting(v, rc):
    v.runner.overrides.append((lambda a: "libx264" in a, RunResult(rc, "", "Killed")))
    outcome, delivery = v.deliver(make_video_command(v))
    assert outcome.disposition == "nak" and delivery.naks and delivery.acked == 0
    assert v.states() == ["accepted"]


@pytest.mark.parametrize("rc", [183, 234, 254])  # ffmpeg 7: AVERROR_INVALIDDATA, EINVAL, ENOENT low bytes
def test_an_ffmpeg_error_code_exit_is_a_final_rejection_not_a_nak(v, rc):
    v.runner.overrides.append(
        (lambda a: "libx264" in a, RunResult(rc, "", "Invalid data found when processing input"))
    )
    env = make_video_command(v)
    outcome, delivery = v.deliver(env)
    assert (outcome.state, outcome.code) == ("rejected", "media_rejected")
    assert delivery.naks == [] and delivery.acked == 1
    assert v.states() == ["accepted", "rejected"] and v.work_dirs() == [] and not v.vsink.objects


@pytest.mark.parametrize(
    "stderr",
    [
        "Cannot allocate memory",
        "Unknown encoder 'libx264'",
        "No such filter: 'zscale'",
        "Failed to start transient scope unit: Connection timed out",
    ],
)
def test_a_machine_fault_in_stderr_naks_instead_of_rejecting(v, stderr):
    v.runner.overrides.append((lambda a: "libx264" in a, RunResult(1, "", stderr)))
    outcome, delivery = v.deliver(make_video_command(v))
    assert outcome.disposition == "nak" and delivery.naks and v.states() == ["accepted"]


def test_the_job_raises_no_space_as_a_transient(tmp_path):
    enc = VideoEncoder(tmp_path / "w", runner=None, heavy=None)

    class Full:
        def run(self, argv, *, timeout, tick):
            return RunResult(1, "", "write failed: No space left on device")

    enc.runner = Full()
    with pytest.raises(NoSpace):
        _Job(enc, enc.workspace("k"), lambda: None).run(["ffmpeg", "-i", "x"])


def test_a_progress_callback_that_raises_does_not_fail_the_encode(v):
    env = make_video_command(v)
    boom = {"n": 0}
    real = FakeDelivery.progress

    def flaky(self):
        boom["n"] += 1
        if boom["n"] == 12:  # one of the runner's ticks
            raise RuntimeError("the ack channel is gone")
        return real(self)

    FakeDelivery.progress = flaky
    try:
        outcome, _ = v.deliver(env)
    finally:
        FakeDelivery.progress = real
    assert boom["n"] > 12 and outcome.state == "published"


# ---------------------------------------------------------------- disk, staging


def test_low_disk_answers_failed_insufficient_disk_without_fetching_anything(v):
    env = make_video_command(v)
    total = contract.validate_command(env).bytes_total
    v.free[0] = 2 * total + (1 << 30) - 1  # one byte short
    outcome, delivery = v.deliver(env)
    assert outcome.state == "failed" and outcome.code == "insufficient_disk"
    error = terminal(v)["data"]["error"]
    assert error["retryable"] is True and delivery.acked == 1 and not delivery.naks
    assert v.ledger.row(env["command_id"])["final"] == 0
    assert "stage" not in v.log and v.work_dirs() == []

    # exactly enough: the early check (2 x inputs) and, after the probe, the 12 s clip's output bound
    v.free[0] = max(2 * total, output_bytes_bound({"duration": 12.0, "bytes": 48_000_000}, transcode=True)) + (1 << 30)
    outcome, _ = v.deliver(env)  # the client resends the same command after space frees
    assert outcome.state == "published"


# DW-29: the output can be larger than the input, so the space check is repeated after the probe.

RESERVE = 1 << 30


def bound(duration, bytes_=1000, transcode=True):
    return output_bytes_bound({"duration": duration, "bytes": bytes_}, transcode=transcode)


def test_the_output_bound_is_maxrate_times_duration_for_a_transcode_and_the_source_for_a_remux():
    # (8 Mbit + 160 kbit) / 8 = 1_020_000 bytes/s, +10 % container headroom
    assert bound(3600) == int(3600 * 1_020_000 * 1.1)
    assert bound(3600, bytes_=10**12) == bound(3600)  # a transcode never depends on the source size
    assert bound(3600, bytes_=123_456, transcode=False) == 123_456
    assert bound(0, bytes_=500) == 1000  # unknown duration: twice the source


def test_a_low_bitrate_source_that_would_outgrow_the_disk_is_refused_before_ffmpeg_writes(v):
    v.runner.source_probe = probe_json(duration=3600.0, kbps=300, size=135_000_000)  # 135 MB, hevc: transcodes
    env = make_video_command(v)
    need = bound(3600) + RESERVE
    v.free[0] = need - 1  # the early check (2 x ~50 KB + reserve) passes, the output does not fit
    outcome, delivery = v.deliver(env)
    assert (outcome.state, outcome.code) == ("failed", "insufficient_disk")
    assert terminal(v)["data"]["error"]["retryable"] is True
    assert v.runner.encodes() == [] and v.work_dirs() == []  # no ffmpeg write, workspace removed
    assert v.ledger.row(env["command_id"])["final"] == 0 and delivery.acked == 1 and not delivery.naks
    assert not v.vsink.objects

    v.free[0] = need  # exactly enough: the client's resend runs
    assert v.deliver(env)[0].state == "published"
    assert len(v.runner.encodes()) == 1


def test_a_remux_is_bounded_by_the_source_size(v):
    v.runner.source_probe = probe_json(
        vcodec="h264", pix_fmt="yuv420p", width=1920, height=1080, kbps=4000, duration=60.0, size=7_000_000_000
    )
    env = make_video_command(v)
    v.free[0] = 7_000_000_000 + RESERVE - 1
    outcome, _ = v.deliver(env)
    assert (outcome.state, outcome.code) == ("failed", "insufficient_disk") and v.work_dirs() == []
    assert not any("copy" in c for c in v.runner.calls)
    v.free[0] = 7_000_000_000 + RESERVE
    assert v.deliver(env)[0].state == "published"


def test_an_audiogram_is_checked_after_the_probe_too(v):
    v.runner.source_probe = probe_json(audio_only=True, acodec="mp3", duration=7200.0, kbps=64, size=57_600_000)
    env = make_video_command(v)
    v.free[0] = bound(7200) + RESERVE - 1
    outcome, _ = v.deliver(env)
    assert (outcome.state, outcome.code) == ("failed", "insufficient_disk") and v.work_dirs() == []
    assert v.runner.encodes() == []


def test_a_short_clip_on_a_roomy_disk_is_not_slowed_or_refused(v):
    outcome, _ = v.deliver(make_video_command(v))  # 12 s, ~13 MB bound, 10 TB free
    assert outcome.state == "published"


def test_a_failed_space_check_does_not_start_ffmpeg_for_the_poster_or_captions_either(v):
    v.runner.source_probe = probe_json(duration=3600.0, kbps=300, size=135_000_000)
    v.free[0] = bound(3600)  # short by the reserve
    v.deliver(make_video_command(v))
    assert [c for c in v.runner.calls if c[0] == "ffmpeg" or c[:2] == [HEAVY, "ffmpeg"]] == []


def test_require_room_is_the_one_check_and_the_reserve_is_injectable(tmp_path):
    enc = VideoEncoder(tmp_path / "w", runner=None, reserve_bytes=5, free_bytes=lambda p: 20)
    enc.require_room(15)
    with pytest.raises(NoSpace):
        enc.require_room(16)


def test_the_encoder_command_line_takes_its_rate_from_the_constants_the_bound_uses(v):
    v.deliver(make_video_command(v))
    (encode,) = v.runner.encodes()
    assert encode[encode.index("-maxrate") + 1] == "8M" and encode[encode.index("-b:a") + 1] == "160k"


def test_the_reserve_is_injectable(tmp_path):
    enc = VideoEncoder(tmp_path / "w", runner=None, reserve_bytes=0, free_bytes=lambda p: 20)
    assert enc.has_space(10) and not enc.has_space(11)


def test_a_resume_skips_the_disk_check_and_the_fetch(v):
    env = make_video_command(v)
    v.vsink.fail_put = OSError("down")
    v.deliver(env)
    v.vsink.fail_put = None
    v.free[0] = 0  # the disk filled up meanwhile
    outcome, _ = v.deliver(env, n=2)
    assert outcome.state == "published"


def test_a_digest_mismatch_is_rejected(v):
    env = make_video_command(v)
    sha = env["data"]["artifact"]["files"][0]["sha256"]
    v.staging.blobs[sha] = b"X" * len(VIDEO_SOURCE)  # same length, other bytes
    outcome, _ = v.deliver(env)
    assert (outcome.state, outcome.code) == ("rejected", "digest_mismatch")
    assert v.work_dirs() == [] and not v.vsink.objects and v.runner.calls == []


def test_a_missing_staged_blob_is_failed_and_retryable(v):
    env = make_video_command(v)
    v.staging.blobs.clear()
    outcome, _ = v.deliver(env)
    assert (outcome.state, outcome.code) == ("failed", "staged_blob_missing")
    assert v.work_dirs() == []


def test_without_a_staging_port_a_video_is_failed_staging_unavailable(rig):
    r = rig(video=True, staging=False)
    env = make_video_command(None)
    outcome, _ = r.deliver(env)
    assert (outcome.state, outcome.code) == ("failed", "staging_unavailable")


# ---------------------------------------------------------------- audio, poster, captions


def test_an_audio_only_source_becomes_an_audiogram_under_heavy_with_a_poster_at_40_percent(v):
    v.runner.source_probe = probe_json(audio_only=True, acodec="opus", duration=10.0)
    env = make_video_command(v, poster=None, captions=None, at_seconds=None, source_name="note.ogg")
    outcome, _ = v.deliver(env)
    assert outcome.state == "published"
    (gram,) = [c for c in v.runner.calls if any("showwaves" in a for a in c)]
    assert gram[:2] == [HEAVY, "ffmpeg"]
    posters = [c for c in v.runner.calls if c[-1].endswith("poster.jpg")]
    assert posters and posters[0][posters[0].index("-ss") + 1] == "4.000"
    assert sink_paths(v) and not any(p.endswith(".vtt") for p in sink_paths(v))


def test_poster_at_seconds_and_the_remux_path_do_not_use_heavy(v):
    v.runner.source_probe = probe_json(vcodec="h264", pix_fmt="yuv420p", width=1280, height=720, kbps=2000)
    env = make_video_command(v, poster=None, at_seconds=7.5, captions=None)
    outcome, _ = v.deliver(env)
    assert outcome.state == "published"
    assert v.runner.encodes() == []  # remuxed: -c copy, never a transcode
    copy_call = next(c for c in v.runner.calls if "copy" in c)
    assert copy_call[0] == "ffmpeg"  # not under heavy
    poster = next(c for c in v.runner.calls if c[-1].endswith("poster.jpg"))
    assert poster[poster.index("-ss") + 1] == "7.500"


def test_encode_always_transcodes_a_clean_source_and_never_does_not(v):
    clean = probe_json(vcodec="h264", pix_fmt="yuv420p", width=1280, height=720, kbps=2000)
    v.runner.source_probe = clean
    v.deliver(make_video_command(v, encode="always"))
    assert len(v.runner.encodes()) == 1
    other = make_video_command(v, encode="never", name="never-video", token="b" * 16)
    v.deliver(other)
    assert len(v.runner.encodes()) == 1  # never: remuxed, whatever the source


def test_a_given_poster_is_scaled_not_extracted(v):
    v.runner.source_probe = probe_json(vcodec="h264", pix_fmt="yuv420p", width=1280, height=720, kbps=2000)
    v.deliver(make_video_command(v))
    poster = next(c for c in v.runner.calls if c[-1].endswith("poster.jpg"))
    assert "-ss" not in poster and poster[poster.index("-i") + 1].endswith("1.jpg")


def test_srt_captions_are_converted_and_vtt_is_copied(v):
    v.deliver(make_video_command(v))
    assert any("webvtt" in c for c in v.runner.calls)


def test_vtt_captions_are_copied_byte_for_byte_without_ffmpeg(v):
    vtt = b"WEBVTT\n\n00:00.000 --> 00:01.000\nhello\n"
    outcome, _ = v.deliver(make_video_command(v, captions=vtt, captions_name="captions.vtt"))
    assert outcome.state == "published", terminal(v)
    assert not any("webvtt" in c for c in v.runner.calls)
    key = next(k for k in v.vsink.objects if k.endswith(".vtt"))
    assert v.vsink.objects[key][0] == vtt


# ---------------------------------------------------------------- token, serving


def test_a_token_that_already_holds_another_page_is_rejected_before_any_put(v):
    v.vsink.objects[TOKEN_PREFIX + "other-video"] = (b"<html>", "text/html", "x")
    v.vsink.objects[TOKEN_PREFIX + "other-video-0123456789.mp4"] = (b"mp4", "video/mp4", "x")
    env = make_video_command(v)
    outcome, _ = v.deliver(env)
    assert (outcome.state, outcome.code) == ("rejected", "token_conflict")
    assert v.vsink.put_count == 0 and v.vsink.deletes == [] and v.runner.calls == []
    assert sorted(v.vsink.keys()) == [TOKEN_PREFIX + "other-video", TOKEN_PREFIX + "other-video-0123456789.mp4"]
    assert v.states() == ["accepted", "rejected"] and v.work_dirs() == []


@pytest.mark.parametrize("other", ["my_clip", "intro.v2", "contract-probe-video-extra", "contract-probe-video-0123456789.png"])
def test_a_look_alike_key_under_the_token_is_a_conflict(v, other):
    v.vsink.objects[TOKEN_PREFIX + other] = (b"x", "application/octet-stream", "x")
    outcome, _ = v.deliver(make_video_command(v))
    assert (outcome.state, outcome.code) == ("rejected", "token_conflict")
    assert v.vsink.put_count == 0 and v.vsink.deletes == []


def test_a_video_named_done_json_publishes_its_page_bytes(v):
    env = make_video_command(v, name="done.json")
    outcome, _ = v.deliver(env)
    assert outcome.state == "published", terminal(v)
    page = v.vsink.objects[TOKEN_PREFIX + "done.json"][0]
    assert page.startswith(b"<!doctype html>")


def test_republishing_the_same_name_under_its_token_is_not_a_conflict(v):
    v.deliver(make_video_command(v))
    again = make_video_command(v, title="A new title", requested_at="2026-12-04T16:20:00Z")
    outcome, _ = v.deliver(again)
    assert outcome.state == "published" and len(v.bus.facts_by_id) == 2


def test_video_and_gallery_without_video_ports_are_kind_not_served_with_no_accepted(rig):
    plain = rig()  # no video ports (a gallery is served exactly where a video is: story 3.4)
    gallery = json.loads((FIXTURES / "project.artifact.create.command.gallery.json").read_text())
    video = json.loads((FIXTURES / "project.artifact.create.command.video.json").read_text())
    for r, env in ((plain, video), (plain, gallery)):
        outcome, delivery = r.deliver(env)
        assert (outcome.state, outcome.code) == ("rejected", "kind_not_served"), env["data"]["artifact"]["kind"]
        assert "accepted" not in r.states() and set(r.states()) == {"rejected"} and delivery.acked == 1
        assert not r.store.objects and r.ledger.pending_outbox() == []


def test_only_one_of_the_two_video_ports_is_not_enough(rig):
    r = rig(video=True)
    r.pipeline.ports.encoder = None
    outcome, _ = r.deliver(make_video_command(r))
    assert outcome.code == "kind_not_served"
    r2 = rig(video=True)
    r2.pipeline.ports.video = None
    outcome, _ = r2.deliver(make_video_command(r2))
    assert outcome.code == "kind_not_served"


def test_a_failed_accepted_publish_is_logged_not_fatal(v):
    real = v.bus.publish_reply
    seen = []

    def flaky(payload, msg_id, subject=None):
        seen.append(json.loads(payload)["data"]["state"])
        if len(seen) == 1:
            raise OSError("bus hiccup")
        return real(payload, msg_id, subject=subject)

    v.bus.publish_reply = flaky
    outcome, delivery = v.deliver(make_video_command(v))
    assert outcome.state == "published" and seen == ["accepted", "published"]


def test_page_and_files_commands_are_unchanged_by_the_video_ports(rig):
    from conftest import make_command

    r = rig(video=True)
    outcome, _ = r.deliver(make_command())
    assert outcome.state == "published" and r.states() == ["published"]  # no accepted for a page


def test_heartbeat_sends_progress_while_a_download_blocks(v, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "HEARTBEAT_S", 0.01)
    real = v.staging.fetch_to
    env = make_video_command(v, poster=None, captions=None, at_seconds=1)
    quiet = FakeDelivery(env, 1, None, v.log, v.chaos)
    during: list[int] = []

    def slow(sha, dest):
        before = quiet.progress_calls
        time.sleep(0.15)  # nothing but the heartbeat thread can call progress() in here
        during.append(quiet.progress_calls - before)
        return real(sha, dest)

    v.staging.fetch_to = slow
    v.pipeline.handle(quiet)
    assert during and min(during) >= 5


# ---------------------------------------------------------------- the work dir


def make_finished(enc, key, *, age=0.0):
    ws = enc.workspace(key)
    ws.prepare()
    (ws.out / "page").write_bytes(b"<html>")
    from artifact_service.video import Output

    ws.write_done([Output("page", hashlib.sha256(b"<html>").hexdigest(), 6, "text/html", "text/html", "x")], {})
    if age:
        old = time.time() - age
        import os

        os.utime(ws.done, (old, old))
    return ws


def test_recover_removes_partials_and_old_finished_encodes_and_keeps_fresh_ones(tmp_path):
    enc = VideoEncoder(tmp_path / "w", runner=None, heavy=None)
    partial = enc.workspace("partial")
    partial.prepare()
    (partial.out / "x.mp4").write_bytes(b"half")
    torn = enc.workspace("torn")
    torn.prepare()
    torn.done.write_text("{not json")
    empty = enc.workspace("no-out")
    empty.root.mkdir(parents=True)
    fresh = make_finished(enc, "fresh")
    day_old = make_finished(enc, "stale", age=24 * 3600 + 60)
    nearly = make_finished(enc, "nearly", age=23 * 3600)
    (tmp_path / "w" / "stray-file").write_text("not a directory")
    enc.recover()
    left = sorted(p.name for p in (tmp_path / "w").iterdir())
    assert left == ["fresh", "nearly", "stray-file"]
    assert fresh.finished() is not None and nearly.finished() is not None


def test_recover_on_a_missing_root_is_a_no_op(tmp_path):
    VideoEncoder(tmp_path / "nowhere", runner=None, heavy=None).recover()


def test_a_done_json_whose_output_is_missing_or_short_is_not_finished(tmp_path):
    enc = VideoEncoder(tmp_path / "w", runner=None, heavy=None)
    ws = make_finished(enc, "k")
    assert ws.finished() is not None
    (ws.out / "page").write_bytes(b"<h")
    assert ws.finished() is None
    ws.discard_partial()
    assert not ws.root.exists()


def test_a_same_size_corrupt_output_is_not_finished(tmp_path):
    enc = VideoEncoder(tmp_path / "w", runner=None, heavy=None)
    ws = make_finished(enc, "k")
    (ws.out / "page").write_bytes(b"<HTML>")  # six bytes, as recorded, but not the recorded bytes
    assert ws.finished() is None


def test_pipeline_construction_runs_recover_once(v):
    leftover = v.encoder.workspace("deadbeef")
    leftover.prepare()
    assert v.work_dirs() == ["deadbeef"]
    v.restart()
    assert v.work_dirs() == []


def test_a_failing_recover_does_not_stop_the_pipeline(rig, monkeypatch):
    r = rig(video=True)
    monkeypatch.setattr(r.encoder, "recover", lambda: (_ for _ in ()).throw(OSError("disk")))
    Pipeline(r.ledger, r.pipeline.ports)  # no raise


# ---------------------------------------------------------------- the real runner


def test_subprocess_runner_ticks_while_the_child_runs_and_returns_its_output():
    ticks = []
    runner = SubprocessRunner(tick_interval=0.05)
    result = runner.run(
        [sys.executable, "-c", "import sys,time; time.sleep(0.4); print('out'); print('err', file=sys.stderr); sys.exit(3)"],
        timeout=30,
        tick=lambda: ticks.append(1),
    )
    assert (result.returncode, result.stdout.strip(), result.stderr.strip()) == (3, "out", "err")
    assert len(ticks) >= 3


def test_subprocess_runner_kills_a_child_that_outlives_its_timeout(tmp_path):
    marker = tmp_path / "alive"
    runner = SubprocessRunner(tick_interval=0.05)
    started = time.monotonic()
    with pytest.raises(RunnerTimeout):
        runner.run(
            [sys.executable, "-c", f"import time,pathlib; time.sleep(30); pathlib.Path({str(marker)!r}).write_text('x')"],
            timeout=0.3,
            tick=lambda: None,
        )
    assert time.monotonic() - started < 10 and not marker.exists()


def test_subprocess_runner_kill_running_ends_every_live_child_and_forgets_it():
    """The unit's stop path: ffmpeg runs in a ``heavy`` scope outside the unit's cgroup, so systemd's
    SIGKILL at TimeoutStopSec never reaches it. The service kills what it started itself."""
    runner = SubprocessRunner(tick_interval=0.05)
    results = []
    worker = threading.Thread(
        target=lambda: results.append(
            runner.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=60, tick=lambda: None)
        )
    )
    started = time.monotonic()
    worker.start()
    deadline = time.monotonic() + 10
    while runner.running() != 1 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert runner.running() == 1
    assert runner.kill_running() == 1
    worker.join(10)
    assert results and results[0].returncode < 0 and time.monotonic() - started < 10
    assert runner.running() == 0 and runner.kill_running() == 0


@pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="needs /proc")
def test_recover_kills_an_encoder_child_a_dead_service_left_in_its_work_dir(tmp_path):
    """A service SIGKILLed mid-encode (stop timeout, OOM, crash) leaves ffmpeg running in its heavy
    scope, writing into a work dir recover() is about to delete: recover() ends it first. A process
    that names no work dir path is left alone."""
    enc = VideoEncoder(tmp_path / "w", runner=None, heavy=None)
    ws = enc.workspace("key-1")
    ws.prepare()
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    orphan = subprocess.Popen([*sleeper, str(ws.tmp / "encode.mp4")], start_new_session=True)
    bystander = subprocess.Popen([*sleeper, str(tmp_path / "elsewhere" / "encode.mp4")], start_new_session=True)
    try:
        time.sleep(0.3)  # the interpreter has exec'd and /proc/<pid>/cmdline is readable
        enc.recover()
        assert orphan.wait(timeout=10) < 0
        assert bystander.poll() is None
        assert not ws.root.exists()
    finally:
        for proc in (orphan, bystander):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


def test_subprocess_runner_reports_a_missing_binary_and_a_signalled_child():
    runner = SubprocessRunner()
    with pytest.raises(ToolNotFound):
        runner.run(["/no/such/binary-xyz"], timeout=5, tick=lambda: None)
    result = runner.run([sys.executable, "-c", "import os,signal; os.kill(os.getpid(), signal.SIGKILL)"], timeout=10, tick=lambda: None)
    assert result.returncode < 0


def test_the_encoder_maps_runner_outcomes_to_typed_errors(tmp_path):
    from artifact_service.video import MediaRejected, MediaTransient, _Job

    class Scripted:
        def __init__(self, outcome):
            self.outcome = outcome

        def run(self, argv, *, timeout, tick):
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self.outcome

    def job(outcome):
        enc = VideoEncoder(tmp_path / "w", runner=Scripted(outcome), heavy=None, timeout=5)
        return _Job(enc, enc.workspace("k"), lambda: None)

    with pytest.raises(MediaRejected) as timed_out:
        job(RunnerTimeout("ffmpeg")).run(["ffmpeg", "-i", "x"])
    assert timed_out.value.code == "media_timeout"
    with pytest.raises(MediaRejected) as bad:
        job(RunResult(1, "", "boom")).run(["ffprobe", "x"])
    assert bad.value.code == "media_rejected"
    with pytest.raises(MediaTransient):
        job(RunResult(-9)).run(["ffmpeg"])
    with pytest.raises(MediaTransient):
        job(ToolNotFound("ffmpeg")).run(["ffmpeg"])
    assert job(RunResult(0, "ok")).run(["ffmpeg"]).stdout == "ok"
    gone = job(ToolNotFound("heavy"))
    gone.encoder.heavy = "/gone/heavy"
    with pytest.raises(MediaTransient, match="^heavy is not installed"):
        gone.run(["ffmpeg", "-i", "x"], heavy=True)  # the wrapper is missing, not ffmpeg


def test_heavy_defaults_to_the_path_binary_then_the_home_one(tmp_path, monkeypatch):
    from artifact_service import video

    monkeypatch.setattr(video.shutil, "which", lambda name: "/usr/local/bin/heavy")
    assert VideoEncoder(tmp_path).heavy == "/usr/local/bin/heavy"
    monkeypatch.setattr(video.shutil, "which", lambda name: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert VideoEncoder(tmp_path).heavy is None
    (tmp_path / ".local/bin").mkdir(parents=True)
    (tmp_path / ".local/bin/heavy").write_text("#!/bin/sh\n")
    assert VideoEncoder(tmp_path).heavy == str(tmp_path / ".local/bin/heavy")
    assert VideoEncoder(tmp_path, heavy=None).heavy is None


# ---------------------------------------------------------------- the local sink


def test_local_sink_round_trip(tmp_path):
    sink = LocalVideoSink(tmp_path / "out")
    src = tmp_path / "f.bin"
    src.write_bytes(b"hello")
    sha = hashlib.sha256(b"hello").hexdigest()
    sink.put_file("tok/name-1.mp4", src, "video/mp4", "x", sha)
    sink.put_file("tok/name", src, "text/html", "x", sha)
    sink.put_file("other/name", src, "text/html", "x", sha)
    assert sink.list_keys("tok/") == ["tok/name", "tok/name-1.mp4"]
    assert sink.sha256("tok/name") == hashlib.sha256(b"hello").hexdigest()
    assert sink.sha256("tok/missing") is None
    sink.delete("tok/name-1.mp4")
    sink.delete("tok/name")
    assert sink.list_keys("tok/") == [] and not (tmp_path / "out" / "tok").exists()
    assert sink.list_keys("other/") == ["other/name"]
    sink.delete("tok/never-there")


def test_local_sink_find_token_picks_the_newest_hex_directory_holding_the_page(tmp_path):
    import os

    sink = LocalVideoSink(tmp_path)
    src = tmp_path / "src.bin"
    src.write_bytes(b"x")
    sha = hashlib.sha256(b"x").hexdigest()
    old, new = "a" * 16, "b" * 32
    sink.put_file(f"{old}/clip", src, "text/html", "c", sha)
    sink.put_file(f"{new}/clip", src, "text/html", "c", sha)
    sink.put_file(f"{old}/only-old", src, "text/html", "c", sha)
    sink.put_file(f"{old}/media-0123456789.mp4", src, "video/mp4", "c", sha)
    sink.put_file("not-a-token/clip", src, "text/html", "c", sha)
    os.utime(tmp_path / old / "clip", (1000, 1000))
    os.utime(tmp_path / new / "clip", (2000, 2000))
    assert sink.find_token("clip") == new
    assert sink.find_token("only-old") == old
    assert sink.find_token("absent") is None
    assert LocalVideoSink(tmp_path / "missing-root").find_token("clip") is None


@pytest.mark.parametrize("key", ["", "/abs", "../x", "a/../b", "a//b", ".hidden/x", "a/.x"])
def test_local_sink_refuses_unsafe_keys(tmp_path, key):
    sink = LocalVideoSink(tmp_path)
    with pytest.raises(ValueError):
        sink.put_file(key, tmp_path, "x", "y", "0" * 64)
    assert sink.sha256(key) is None


def test_local_sink_ignores_partial_writes_in_listings(tmp_path):
    sink = LocalVideoSink(tmp_path)
    (tmp_path / "tok").mkdir()
    (tmp_path / "tok" / ".name.part").write_bytes(b"half")
    assert sink.list_keys("tok/") == []


# ---------------------------------------------------------------- streamed staging reads


class _Body(io.BytesIO):
    closed_by_caller = False

    def close(self):
        _Body.closed_by_caller = True
        super().close()


class _Client:
    def __init__(self, blobs):
        self.blobs = blobs
        self.reads = []

    def get_object(self, Bucket, Key):
        if Key not in self.blobs:
            exc = Exception("nope")
            exc.response = {"Error": {"Code": "NoSuchKey"}}
            raise exc
        client = self

        class Body(_Body):
            def read(self, n=-1):
                client.reads.append(n)
                return super().read(n)

        return {"Body": Body(self.blobs[Key])}


def test_s3_staging_fetch_to_streams_in_chunks(tmp_path):
    data = b"z" * (2_500_000)
    sha = hashlib.sha256(data).hexdigest()
    client = _Client({f"sha256/{sha}": data})
    dest = tmp_path / "blob"
    S3Staging(client).fetch_to(sha, dest)
    assert dest.read_bytes() == data
    assert max(client.reads) == 1 << 20 and len(client.reads) >= 3  # never one big read
    assert _Body.closed_by_caller


def test_s3_staging_fetch_to_missing_raises_staged_blob_missing(tmp_path):
    sha = "a" * 64
    with pytest.raises(StagedBlobMissing):
        S3Staging(_Client({})).fetch_to(sha, tmp_path / "blob")
    assert not (tmp_path / "blob").exists()


def test_s3_staging_fetch_to_leaves_no_partial_file_on_a_failed_read(tmp_path):
    sha = "b" * 64

    class Broken(_Client):
        def get_object(self, Bucket, Key):
            class Body(io.BytesIO):
                calls = 0

                def read(self, n=-1):
                    Body.calls += 1
                    if Body.calls > 1:
                        raise ConnectionError("reset")
                    return b"x" * 10

            return {"Body": Body()}

    with pytest.raises(ConnectionError):
        S3Staging(Broken({})).fetch_to(sha, tmp_path / "blob")
    assert not (tmp_path / "blob").exists()


# ---------------------------------------------------------------- page


def page_text(**over):
    args = dict(
        url="https://v.delo.sh/tok/demo", base="https://v.delo.sh/tok/", title='A <b>"title"</b>', desc="d & e",
        video="demo-aaaaaaaaaa.mp4", poster="demo-bbbbbbbbbb.jpg", captions="demo-cccccccccc.vtt",
        vw=1280, vh=720, pw=1280, ph=720, indexable=False,
    )
    args.update(over)
    return render_page(**args).decode()


def test_page_player_uses_bare_relative_filenames_and_crawler_tags_are_absolute():
    html = page_text()
    assert '<source src="demo-aaaaaaaaaa.mp4" type="video/mp4">' in html
    assert 'poster="demo-bbbbbbbbbb.jpg"' in html
    assert '<track kind="captions" src="demo-cccccccccc.vtt"' in html
    assert '<a href="demo-aaaaaaaaaa.mp4">' in html
    assert '<meta property="og:video" content="https://v.delo.sh/tok/demo-aaaaaaaaaa.mp4">' in html
    assert '<meta property="og:image" content="https://v.delo.sh/tok/demo-bbbbbbbbbb.jpg">' in html
    assert '<meta name="twitter:image" content="https://v.delo.sh/tok/demo-bbbbbbbbbb.jpg">' in html
    assert '<link rel="canonical" href="https://v.delo.sh/tok/demo">' in html
    assert '<meta property="og:url" content="https://v.delo.sh/tok/demo">' in html
    # a player reference is never absolute
    for attr in re.findall(r'(?:src|poster)="([^"]+)"', html):
        assert not attr.startswith(("http", "/")), attr


def test_page_robots_noindex_unless_indexable_and_text_is_escaped():
    assert '<meta name="robots" content="noindex">' in page_text()
    assert "robots" not in page_text(indexable=True)
    html = page_text()
    assert "A &lt;b&gt;" in html and "<b>" not in html.split("<title>")[1].split("</title>")[0]
    assert "<track" not in page_text(captions=None)
    assert "<p>d &amp; e</p>" in html


def test_captions_default_to_english_when_the_command_names_no_language():
    assert 'srclang="en" label="English" default>' in page_text()


def test_the_caption_language_tags_the_track_and_labels_the_menu():
    html = page_text(caption_lang="pt-BR")
    assert 'srclang="pt-BR" label="Portuguese (pt-BR)" default>' in html
    assert 'srclang="es" label="Spanish" default>' in page_text(caption_lang="es")
    assert 'srclang="tlh" label="tlh" default>' in page_text(caption_lang="tlh")  # not in the table: the tag
    assert "<track" not in page_text(captions=None, caption_lang="es")  # no captions file, no track


def test_a_hostile_language_value_cannot_break_out_of_the_attribute():
    html = page_text(caption_lang='en"><script>x</script>')  # the validator refuses it; the page escapes anyway
    assert "<script>x" not in html and "&quot;&gt;&lt;script&gt;" in html


def test_caption_label_table():
    assert [caption_label(t) for t in (None, "en", "EN", "en-US", "zh-Hant", "fil")] == [
        "English", "English", "English", "English (en-US)", "Chinese (zh-Hant)", "fil",
    ]


def test_a_command_with_a_caption_language_publishes_a_page_with_that_track(v):
    outcome, _ = v.deliver(make_video_command(v, captions_lang="es"))
    assert outcome.state == "published"
    page = v.vsink.objects[TOKEN_PREFIX + NAME][0].decode()
    assert 'srclang="es" label="Spanish" default>' in page and "English" not in page


def test_a_command_without_a_caption_language_still_publishes_english_captions(v):
    v.deliver(make_video_command(v))
    page = v.vsink.objects[TOKEN_PREFIX + NAME][0].decode()
    assert 'srclang="en" label="English" default>' in page


def test_the_caption_language_moves_the_idempotency_key_so_a_relabel_republishes(v):
    a, b = make_video_command(v), make_video_command(v, captions_lang="de")
    assert a["idempotency_key"] != b["idempotency_key"]
    assert v.deliver(a)[0].state == "published"
    assert v.deliver(b)[0].state == "published"  # not `duplicate`: the page changed
    assert 'srclang="de" label="German"' in v.vsink.objects[TOKEN_PREFIX + NAME][0].decode()


def test_the_published_page_is_the_rendered_page_with_this_commands_urls(v):
    v.deliver(make_video_command(v, indexable=True))
    page = v.vsink.objects[TOKEN_PREFIX + NAME][0].decode()
    assert f'<link rel="canonical" href="https://v.delo.sh/{VIDEO_TOKEN}/{NAME}">' in page
    assert "robots" not in page
    mp4 = next(p for p in sink_paths(v) if p.endswith(".mp4"))
    assert f'src="{mp4}"' in page and f"https://v.delo.sh/{VIDEO_TOKEN}/{mp4}" in page


def test_a_custom_video_base_moves_the_entry_url_and_the_og_tags(rig):
    r = rig(video=True)
    r.pipeline.video_base = "https://videos.example.test"
    r.vcheck.base = "https://videos.example.test"
    r.deliver(make_video_command(r))
    assert replies(r)[-1]["data"]["artifact"]["entry_url"].startswith("https://videos.example.test/")
    assert fact_of(r)["data"]["artifact"]["entry_url"].startswith("https://videos.example.test/")
    assert "https://videos.example.test/" in r.vsink.objects[TOKEN_PREFIX + NAME][0].decode()
    assert_wire_valid(r.bus)


# ---------------------------------------------------------------- contract and ledger helpers


def test_the_video_view_carries_its_options_and_a_deep_copy():
    env = json.loads((FIXTURES / "project.artifact.create.command.video.json").read_text())
    view = contract.validate_command(env)
    assert view.video == env["data"]["artifact"]["video"] and view.video is not env["data"]["artifact"]["video"]
    assert contract.entry_url(PUBLIC, view) == "https://v.delo.sh/a3f09c21b7d84e65/contract-probe-video"
    page = contract.validate_command(json.loads((FIXTURES / "project.artifact.create.command.inline.json").read_text()))
    assert page.video is None


def test_a_video_fact_needs_its_outputs():
    view = contract.validate_command(json.loads((FIXTURES / "project.artifact.create.command.video.json").read_text()))
    with pytest.raises(ValueError):
        contract.build_fact(view, now=pipeline_mod._utcnow())


def test_two_commands_with_different_keys_and_one_output_manifest_share_a_fact_id(v):
    a = make_video_command(v, title="One")
    b = make_video_command(v, title="Two")
    assert a["idempotency_key"] != b["idempotency_key"]
    outputs = [{"path": "demo-0123456789.mp4", "sha256": "1" * 64, "bytes": 3, "media_type": "video/mp4"}, {"path": NAME, "sha256": "2" * 64, "bytes": 4, "media_type": "text/html"}]
    ida = contract.fact_event_id(contract.validate_command(a), outputs=outputs)
    idb = contract.fact_event_id(contract.validate_command(b), outputs=outputs)
    assert ida == idb and ida not in (a["idempotency_key"], b["idempotency_key"])


def test_fact_by_key_reads_the_newest_published_fact_for_a_key(v):
    env = make_video_command(v)
    assert v.ledger.fact_by_key(env["idempotency_key"]) is None
    v.deliver(env)
    stored = v.ledger.fact_by_key(env["idempotency_key"])
    assert json.loads(stored)["id"] == fact_of(v)["id"]
    assert v.ledger.fact_by_key("00000000-0000-4000-8000-000000000000") is None
    dup = make_video_command(v, requested_at="2026-12-04T16:20:00Z")
    v.deliver(dup)  # a duplicate adds no outbox row and is not "published"
    assert v.ledger.fact_by_key(env["idempotency_key"]) == stored


# ---------------------------------------------------------------- real ffmpeg


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is not installed")
def test_a_real_one_second_clip_is_encoded_published_and_decodes_end_to_end(tmp_path, rig):
    clip = tmp_path / "clip.mkv"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=1",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:v", "mpeg4", "-c:a", "libmp3lame", "-shortest", str(clip)],
        check=True,
    )
    srt = b"1\n00:00:00,000 --> 00:00:01,000\nhello\n"
    r = rig(video=True)
    r.restart()  # a real runner, no heavy
    r.encoder.runner = SubprocessRunner(tick_interval=0.2)
    r.encoder.heavy = None
    env = make_video_command(r, source=clip.read_bytes(), source_name="clip.mkv", poster=None, at_seconds=0.2, captions=srt)
    outcome, _ = r.deliver(env)
    assert outcome.state == "published", terminal(r)
    paths = sink_paths(r)
    mp4 = next(p for p in paths if p.endswith(".mp4"))
    out = tmp_path / "encoded.mp4"
    out.write_bytes(r.vsink.objects[TOKEN_PREFIX + mp4][0])
    info = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(out)], capture_output=True, text=True, check=True
    ).stdout)
    assert {s["codec_name"] for s in info["streams"]} == {"h264", "aac"}
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(out), "-f", "null", "-"], check=True)  # decodes fully
    vtt = r.vsink.objects[TOKEN_PREFIX + next(p for p in paths if p.endswith(".vtt"))][0]
    assert vtt.startswith(b"WEBVTT")
    jpg = r.vsink.objects[TOKEN_PREFIX + next(p for p in paths if p.endswith(".jpg"))][0]
    assert jpg[:2] == b"\xff\xd8"
    assert r.work_dirs() == []
    assert_wire_valid(r.bus)


def _real_rig(rig):
    r = rig(video=True)
    r.restart()
    r.encoder.runner = Recording(SubprocessRunner(tick_interval=0.2))
    r.encoder.heavy = None
    return r


class Recording:
    def __init__(self, inner):
        self.inner, self.calls = inner, []

    def run(self, argv, *, timeout, tick):
        self.calls.append(list(argv))
        return self.inner.run(argv, timeout=timeout, tick=tick)


needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is not installed")


@needs_ffmpeg
def test_a_real_audio_only_source_is_published_as_an_audiogram(tmp_path, rig):
    note = tmp_path / "note.wav"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(note)],
        check=True,
    )
    r = _real_rig(rig)
    env = make_video_command(r, source=note.read_bytes(), source_name="note.wav", poster=None, captions=None, at_seconds=None)
    outcome, _ = r.deliver(env)
    assert outcome.state == "published", terminal(r)
    assert any("showwaves" in a for c in r.encoder.runner.calls for a in c)
    mp4 = next(p for p in sink_paths(r) if p.endswith(".mp4"))
    out = tmp_path / "gram.mp4"
    out.write_bytes(r.vsink.objects[TOKEN_PREFIX + mp4][0])
    info = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(out)], capture_output=True, text=True, check=True
    ).stdout)
    assert {s["codec_type"] for s in info["streams"]} == {"video", "audio"}
    assert r.work_dirs() == []


@needs_ffmpeg
def test_a_real_clean_h264_source_is_remuxed_without_a_transcode(tmp_path, rig):
    clip = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=1",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(clip)],
        check=True,
    )
    r = _real_rig(rig)
    env = make_video_command(r, source=clip.read_bytes(), source_name="clip.mp4", poster=None, captions=None, at_seconds=0.2)
    outcome, _ = r.deliver(env)
    assert outcome.state == "published", terminal(r)
    calls = r.encoder.runner.calls
    assert any("copy" in c for c in calls) and not any("libx264" in c for c in calls)
    assert r.work_dirs() == []


@needs_ffmpeg
def test_a_real_audiogram_with_a_poster_background_and_a_burned_title_publishes(tmp_path, rig):
    note, cover = tmp_path / "note.wav", tmp_path / "cover.jpg"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(note)],
        check=True,
    )
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x480:duration=1",
         "-frames:v", "1", str(cover)],
        check=True,
    )
    r = _real_rig(rig)
    env = make_video_command(
        r, source=note.read_bytes(), source_name="note.wav", poster=cover.read_bytes(), captions=None,
        burn_title=True, title="A title: with, punctuation; and 'quotes'",
    )
    outcome, _ = r.deliver(env)
    assert outcome.state == "published", terminal(r)
    graph = next(a for c in r.encoder.runner.calls for a in c if "showwaves" in a)
    assert "crop=" in graph and ("drawtext" in graph) == (AUDIOGRAM_FONT is not None)
    mp4 = next(p for p in sink_paths(r) if p.endswith(".mp4"))
    out = tmp_path / "gram.mp4"
    out.write_bytes(r.vsink.objects[TOKEN_PREFIX + mp4][0])
    info = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(out)], capture_output=True, text=True, check=True
    ).stdout)
    assert {s["codec_name"] for s in info["streams"]} == {"h264", "aac"}
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(out), "-f", "null", "-"], check=True)
    assert r.work_dirs() == []


def test_local_sink_find_tokens_returns_every_hex_directory_holding_the_page_oldest_first(tmp_path):
    import os

    sink = LocalVideoSink(tmp_path)
    src = tmp_path / "src.bin"
    src.write_bytes(b"x")
    sha = hashlib.sha256(b"x").hexdigest()
    old, new = "a" * 16, "b" * 32
    sink.put_file(f"{new}/clip", src, "text/html", "c", sha)
    sink.put_file(f"{old}/clip", src, "text/html", "c", sha)
    sink.put_file(f"{old}/clip-sibling", src, "text/html", "c", sha)  # a sibling name never matches
    sink.put_file("not-a-token/clip", src, "text/html", "c", sha)  # a non-token directory is ignored
    os.utime(tmp_path / old / "clip", (1000, 1000))
    os.utime(tmp_path / new / "clip", (2000, 2000))
    assert sink.find_tokens("clip") == [old, new]
    assert sink.find_tokens("clip-sibling") == [old]
    assert sink.find_tokens("absent") == []
    assert LocalVideoSink(tmp_path / "missing-root").find_tokens("clip") == []


# ---------------------------------------------------------------- HDR tone-map and build_fact failure (DW-30)


def _hdr_probe(transfer: str = "smpte2084") -> str:
    """A 10-bit HEVC source tagged HDR, as ffprobe reports it."""
    doc = json.loads(probe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p10le", "width": 1920, "height": 1080,
         "sample_aspect_ratio": "1:1", "color_transfer": transfer},
        {"index": 1, "codec_type": "audio", "codec_name": "aac"},
    ]))
    return json.dumps(doc)


def _capture_details(monkeypatch) -> list[dict]:
    seen: list[dict] = []
    real = Workspace.write_done

    def spy(self, outputs, details):
        seen.append(details)
        return real(self, outputs, details)

    monkeypatch.setattr(Workspace, "write_done", spy)
    return seen


def _encode_vf(r) -> str:
    (encode,) = r.runner.encodes()
    return encode[encode.index("-vf") + 1]


@pytest.mark.parametrize("transfer", ["smpte2084", "arib-std-b67"])
def test_an_hdr_source_is_tone_mapped_to_sdr_bt709_when_zscale_exists(v, monkeypatch, transfer):
    v.runner.source_probe = _hdr_probe(transfer)
    seen = _capture_details(monkeypatch)
    outcome, _ = v.deliver(make_video_command(v))
    assert outcome.state == "published", terminal(v)
    assert "tonemap=tonemap=hable" in _encode_vf(v) and "zscale=t=linear" in _encode_vf(v)
    (encode,) = v.runner.encodes()
    assert encode[encode.index("-color_trc") + 1] == "bt709" and encode[encode.index("-colorspace") + 1] == "bt709"
    (details,) = seen
    assert details["mode"] == "transcoded" and any(f"HDR ({transfer})" in r for r in details["reasons"])
    assert "notes" not in details


def test_an_hdr_source_on_an_ffmpeg_without_zscale_encodes_untoned_and_says_so(v, monkeypatch):
    v.runner.source_probe = _hdr_probe()
    v.runner.overrides.append((lambda argv: "-filters" in argv, RunResult(0, " T.. scale V->V Scale\n", "")))
    seen = _capture_details(monkeypatch)
    outcome, _ = v.deliver(make_video_command(v))
    assert outcome.state == "published", terminal(v)
    assert "zscale" not in _encode_vf(v) and "tonemap" not in _encode_vf(v)
    (details,) = seen
    assert details["notes"] == ["HDR source but ffmpeg lacks zscale: colours will look flat"]
    assert any("HDR" in r for r in details["reasons"])


def _has_real_filter(name: str) -> bool:
    if not shutil.which("ffmpeg"):
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    return re.search(rf"^\s*\S+\s+{name}\s", out, re.M) is not None


def _has_real_encoder(name: str) -> bool:
    if not shutil.which("ffmpeg"):
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return re.search(rf"^\s*\S+\s+{name}\s", out, re.M) is not None


@needs_ffmpeg
@pytest.mark.skipif(
    not (_has_real_filter("zscale") and _has_real_filter("tonemap") and _has_real_encoder("libx265")),
    reason="ffmpeg lacks zscale, tonemap or libx265",
)
def test_a_real_hdr10_source_is_tone_mapped_to_an_sdr_bt709_h264_clip(tmp_path, rig, monkeypatch):
    clip = tmp_path / "hdr.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=1",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:v", "libx265", "-pix_fmt", "yuv420p10le",
         "-x265-params", "log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
         "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
         "-tag:v", "hvc1", "-c:a", "aac", "-shortest", str(clip)],
        check=True,
    )
    src = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-print_format", "json", "-show_streams", str(clip)],
        capture_output=True, text=True, check=True,
    ).stdout)["streams"][0]
    assert src["color_transfer"] == "smpte2084" and src["pix_fmt"] == "yuv420p10le"  # the source really is PQ
    seen = _capture_details(monkeypatch)
    r = _real_rig(rig)
    env = make_video_command(r, source=clip.read_bytes(), source_name="hdr.mp4", poster=None, captions=None, at_seconds=0.2)
    outcome, _ = r.deliver(env)
    assert outcome.state == "published", terminal(r)
    vf = next(c[c.index("-vf") + 1] for c in r.encoder.runner.calls if "libx264" in c)
    assert "tonemap=tonemap=hable" in vf
    (details,) = seen
    assert details["mode"] == "transcoded" and any("HDR (smpte2084)" in x for x in details["reasons"])
    mp4 = next(p for p in sink_paths(r) if p.endswith(".mp4"))
    out = tmp_path / "sdr.mp4"
    out.write_bytes(r.vsink.objects[TOKEN_PREFIX + mp4][0])
    stream = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-print_format", "json", "-show_streams", str(out)],
        capture_output=True, text=True, check=True,
    ).stdout)["streams"][0]
    assert stream["color_transfer"] == "bt709" and stream["pix_fmt"] == "yuv420p" and stream["codec_name"] == "h264"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(out), "-f", "null", "-"], check=True)
    assert r.work_dirs() == []


def test_build_fact_failing_after_the_encode_publishes_nothing_and_the_redelivery_reuses_the_encode(v, monkeypatch):
    env = make_video_command(v)
    real = contract.build_fact
    boom = {"left": 1}

    def flaky(*a, **kw):
        if boom["left"]:
            boom["left"] -= 1
            raise ValueError("build_fact exploded after the encode")
        return real(*a, **kw)

    monkeypatch.setattr(contract, "build_fact", flaky)
    outcome, delivery = v.deliver(env)
    assert boom["left"] == 0  # it ran, after a real (fake-ffmpeg) encode
    assert len(v.runner.encodes()) == 1
    assert outcome.disposition == "nak" and delivery.naks and delivery.acked == 0  # retryable, never a final answer
    assert v.vsink.put_count == 0 and v.vsink.keys() == []  # nothing reached the sink
    assert v.bus.fact_docs() == [] and v.ledger.pending_outbox() == []
    key_dir = v.work_root / env["idempotency_key"]
    assert (key_dir / "done.json").is_file()  # the finished encode is kept for the redelivery

    calls = len(v.runner.calls)
    outcome, _ = v.deliver(env, n=2)
    assert outcome.state == "published", terminal(v)
    assert len(v.runner.calls) == calls and len(v.runner.encodes()) == 1  # no second probe or ffmpeg
    assert v.staging.fetch_to_calls == 3  # nothing fetched again either
    assert len(v.bus.facts_by_id) == 1 and v.vsink.put_count == 4
    assert v.work_dirs() == []
