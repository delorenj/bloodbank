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
