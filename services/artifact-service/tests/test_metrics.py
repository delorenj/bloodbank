"""The node-exporter textfile: label-free gauges, atomic 0644 write."""
from __future__ import annotations

import os
import re
import stat

from artifact_service import metrics


SNAPSHOT = {
    "stream_bytes": 120520,
    "stream_messages": 87,
    "outbox_pending": 0,
    "dead_letters": 2,
    "fake_storage": True,
    "timestamp": 1764878400.25,
}


def test_render_emits_every_gauge_without_labels():
    text = metrics.render(SNAPSHOT)
    samples = [l for l in text.splitlines() if l and not l.startswith("#")]
    assert {l.split()[0] for l in samples} == {
        "artifact_service_stream_bytes",
        "artifact_service_stream_messages",
        "artifact_service_outbox_pending",
        "artifact_service_dead_letters",
        "artifact_service_fake_storage",
        "artifact_service_metrics_timestamp_seconds",
    }
    assert "{" not in text  # no labels, so never an id
    assert "artifact_service_stream_bytes 120520" in text
    assert "artifact_service_fake_storage 1" in text
    assert "artifact_service_metrics_timestamp_seconds 1764878400.25" in text
    for name in re.findall(r"^# TYPE (\S+) (\S+)$", text, re.M):
        assert name[1] == "gauge"


def test_render_omits_unknown_values():
    text = metrics.render({"fake_storage": False, "stream_bytes": None})
    assert "artifact_service_stream_bytes" not in text
    assert "artifact_service_fake_storage 0" in text
    assert metrics.render({}) == ""


def test_write_textfile_is_atomic_and_0644(tmp_path):
    target = tmp_path / "textfile" / "artifact-service.prom"
    metrics.write_textfile(target, "a 1\n")
    assert target.read_text() == "a 1\n"
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o644
    metrics.write_textfile(target, "a 2\n")
    assert target.read_text() == "a 2\n"
    assert sorted(p.name for p in target.parent.iterdir()) == ["artifact-service.prom"]  # no temp left


def test_default_path_honors_the_override(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_SERVICE_TEXTFILE", str(tmp_path / "x.prom"))
    assert metrics.default_textfile_path() == tmp_path / "x.prom"
    monkeypatch.delenv("ARTIFACT_SERVICE_TEXTFILE")
    assert str(metrics.default_textfile_path()).endswith("node-exporter-textfile/artifact-service.prom")


def test_remove_textfile_deletes_it_and_tolerates_a_missing_one(tmp_path):
    target = tmp_path / "artifact-service.prom"
    metrics.write_textfile(target, "a 1\n")
    metrics.remove_textfile(target)
    assert not target.exists()
    metrics.remove_textfile(target)  # missing is fine


def test_default_path_reads_an_injected_env(tmp_path):
    assert metrics.default_textfile_path({"ARTIFACT_SERVICE_TEXTFILE": str(tmp_path / "e.prom")}) == tmp_path / "e.prom"


# ---------------------------------------------------------------- story 1.5: command metrics

import threading  # noqa: E402

import pytest  # noqa: E402

from artifact_service.metrics import CommandStats  # noqa: E402


def sample_lines(text):
    return [l for l in text.splitlines() if l and not l.startswith("#")]


def test_the_private_host_is_a_label_of_its_own_not_unknown():
    stats = CommandStats()
    stats.record("published", "page", "minio-private", 0.5, now=1000.0)
    text = metrics.render({**SNAPSHOT, **stats.snapshot()})
    assert 'artifact_service_commands_total{state="published",kind="page",host="minio-private"} 1' in text
    assert 'host="unknown"' not in text


def test_stats_render_the_counter_summary_and_last_success():
    stats = CommandStats()
    stats.record("published", "page", "minio-projects", 0.25, now=1000.0)
    stats.record("published", "page", "minio-projects", 0.75, now=1010.0)
    stats.record("rejected", "file", "minio-projects", 0.5, now=1020.0)
    stats.record("duplicate", "folder", "minio-share", 0.0, now=1030.0)
    text = metrics.render({**SNAPSHOT, **stats.snapshot()})

    assert 'artifact_service_commands_total{state="published",kind="page",host="minio-projects"} 2' in text
    assert 'artifact_service_commands_total{state="rejected",kind="file",host="minio-projects"} 1' in text
    assert 'artifact_service_commands_total{state="duplicate",kind="folder",host="minio-share"} 1' in text
    assert 'artifact_service_command_seconds_sum{kind="page"} 1' in text
    assert 'artifact_service_command_seconds_count{kind="page"} 2' in text
    assert 'artifact_service_command_seconds_count{kind="file"} 1' in text
    assert "artifact_service_last_success_timestamp 1030" in text  # the duplicate, not the later-than-publish reject
    types_ = dict(re.findall(r"^# TYPE (\S+) (\S+)$", text, re.M))
    assert types_["artifact_service_commands_total"] == "counter"
    assert types_["artifact_service_command_seconds"] == "summary"
    assert types_["artifact_service_last_success_timestamp"] == "gauge"
    assert types_["artifact_service_stream_bytes"] == "gauge"  # the label-free gauges are kept
    assert "artifact_service_stream_bytes 120520" in text


def test_a_rejected_or_failed_answer_does_not_move_last_success():
    stats = CommandStats(last_success=500.0)
    stats.record("rejected", "page", "minio-projects", 0.1, now=900.0)
    stats.record("failed", "page", "minio-projects", 0.1, now=901.0)
    stats.record("superseded", "page", "minio-projects", 0.1, now=902.0)
    assert stats.snapshot()["last_success"] == 500.0
    stats.record("published", "page", "minio-projects", 0.1, now=950.0)
    assert stats.snapshot()["last_success"] == 950.0


def test_seed_never_moves_an_observed_success_backwards():
    stats = CommandStats()
    stats.seed_last_success(100.0)
    assert stats.snapshot()["last_success"] == 100.0
    stats.record("published", "page", "minio-projects", 0.1, now=200.0)
    stats.seed_last_success(150.0)
    assert stats.snapshot()["last_success"] == 200.0
    stats.seed_last_success(None)
    assert stats.snapshot()["last_success"] == 200.0


def test_labels_come_from_closed_sets_anything_else_is_unknown():
    stats = CommandStats()
    stats.record("exploded", "slug-with-secrets", "minio-secret-host", 0.1, now=1.0)
    stats.record(None, None, None, 0.1, now=1.0)
    stats.record("rejected", "hello\nworld\"\\", "10.0.0.1", 0.1, now=1.0)
    text = metrics.render(stats.snapshot())
    assert text.count('artifact_service_commands_total{state="unknown",kind="unknown",host="unknown"} 2') == 1
    assert 'state="rejected",kind="unknown",host="unknown"' in text
    for needle in ("exploded", "slug-with-secrets", "secret-host", "10.0.0.1", "hello"):
        assert needle not in text
    assert set(re.findall(r"[{,](\w+)=", text)) == {"state", "kind", "host"}


def test_no_label_name_beyond_state_kind_and_host_ever_appears():
    stats = CommandStats()
    for kind in sorted(metrics.KINDS):
        for host in sorted(metrics.HOSTS):
            for state in sorted(metrics.STATES):
                stats.record(state, kind, host, 0.01, now=1.0)
    text = metrics.render({**SNAPSHOT, **stats.snapshot()})
    assert set(re.findall(r"[{,](\w+)=", text)) == {"state", "kind", "host"}
    assert len(re.findall(r"^artifact_service_commands_total\{", text, re.M)) == len(metrics.STATES) * len(metrics.KINDS) * len(metrics.HOSTS)
    for line in sample_lines(text):
        assert re.fullmatch(r'[a-z_]+(\{[a-z]+="[a-z0-9-]+"(,[a-z]+="[a-z0-9-]+")*\})? [0-9.e+]+', line), line


def test_label_values_are_escaped():
    assert metrics._label('a"b\\c\nd') == 'a\\"b\\\\c\\nd'


def test_an_empty_stats_object_renders_no_command_series():
    text = metrics.render({**SNAPSHOT, **CommandStats().snapshot()})
    assert "commands_total" not in text and "command_seconds" not in text and "last_success" not in text


def test_the_stats_are_thread_safe():
    stats = CommandStats()

    def work():
        for _ in range(500):
            stats.record("published", "page", "minio-projects", 0.001, now=1.0)

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    snap = stats.snapshot()
    assert snap["commands"][("published", "page", "minio-projects")] == 4000
    assert snap["command_seconds"]["page"][1] == 4000


def test_pipeline_outcomes_carry_kind_and_host_wherever_a_view_exists(r):
    from conftest import make_command

    ok, _ = r.deliver(make_command(name="m-ok", files={"data.txt": "x\n"}))
    assert (ok.state, ok.kind, ok.host) == ("published", "page", "minio-projects")
    dup, _ = r.deliver(make_command(name="m-ok", files={"data.txt": "x\n"}))
    assert (dup.state, dup.kind, dup.host) == ("duplicate", "page", "minio-projects")
    r.policy.refusal = __import__("artifact_service.pipeline", fromlist=["Refusal"]).Refusal("credential_file", "no")
    rej, _ = r.deliver(make_command(name="m-rej"))
    assert (rej.state, rej.code, rej.kind, rej.host) == ("rejected", "credential_file", "page", "minio-projects")
    env = make_command(name="m-bad")
    env["data"]["artifact"]["kind"] = "nonsense"
    bad, _ = r.deliver(env)
    assert (bad.state, bad.kind, bad.host) == ("rejected", None, None)  # never validated: unknown
    replay, _ = r.deliver(env)
    assert replay.replayed is True


def test_the_ledger_reports_its_newest_success_time(r):
    from conftest import make_command

    assert r.ledger.last_success_time() is None
    r.deliver(make_command(name="ls-1"))
    assert r.ledger.last_success_time() == "2026-12-04T16:00:00Z"
    r.ledger.commit(
        command_id="rej", idempotency_key="k", artifact_id=None, state="rejected", final=True,
        reply_json="{}", now="2026-12-04T23:00:00Z",
    )
    assert r.ledger.last_success_time() == "2026-12-04T16:00:00Z"  # a rejection is not a success
