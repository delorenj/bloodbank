"""DW-16: every blocking port call on the page path sends ``+WPI`` while it runs.

The gate made lock waits and the prune loop send progress, and the heavy lane already wrapped its
downloads and uploads in the heartbeat thread. A single slow S3 put, verify, list/delete or hub
rewrite (two lists and two puts inside one call) still sent nothing while it blocked, so a stall past
``ack_wait`` (120 s) lost the delivery to a redelivery the in-flight guard then acked. Each call below
blocks for many heartbeat periods; nothing but the heartbeat thread can call ``progress()`` meanwhile.
"""
from __future__ import annotations

import time

import pytest

from artifact_service import pipeline as pipeline_mod
from conftest import FakeDelivery, make_command

BEAT = 0.01
BLOCK = 0.15  # 15 heartbeat periods


def blocking(delivery: FakeDelivery, real, during: list[int]):
    def call(*args, **kwargs):
        before = delivery.progress_calls
        time.sleep(BLOCK)
        during.append(delivery.progress_calls - before)
        return real(*args, **kwargs)

    return call


@pytest.mark.parametrize("port,method", [
    ("store", "put"),
    ("verifier", "sha256"),
    ("store", "list_keys"),
    ("hubs", "rewrite"),
])
def test_a_blocking_page_path_call_sends_progress_while_it_runs(r, monkeypatch, port, method):
    monkeypatch.setattr(pipeline_mod, "HEARTBEAT_S", BEAT)
    env = make_command()
    quiet = FakeDelivery(env, 1, None, r.log, r.chaos)
    during: list[int] = []
    target = getattr(r.pipeline.ports, port)
    monkeypatch.setattr(target, method, blocking(quiet, getattr(target, method), during))
    outcome = r.pipeline.handle(quiet)
    assert outcome.state == "published"
    assert during, f"{port}.{method} was never called"
    assert min(during) >= 5, f"{port}.{method} blocked with only {during} progress calls"


def test_a_blocking_prune_delete_sends_progress_while_it_runs(r, monkeypatch):
    r.store.seed("minio-projects", "bloodbank/2026-12-04/contract-probe-artifact-create/stale.txt")
    monkeypatch.setattr(pipeline_mod, "HEARTBEAT_S", BEAT)
    env = make_command()
    quiet = FakeDelivery(env, 1, None, r.log, r.chaos)
    during: list[int] = []
    monkeypatch.setattr(r.store, "delete", blocking(quiet, r.store.delete, during))
    assert r.pipeline.handle(quiet).state == "published"
    assert during and min(during) >= 5


def test_no_heartbeat_thread_outlives_the_command(r, monkeypatch):
    import threading

    monkeypatch.setattr(pipeline_mod, "HEARTBEAT_S", BEAT)
    assert r.pipeline.handle(FakeDelivery(make_command(), 1, None, r.log, r.chaos)).state == "published"
    time.sleep(BEAT * 3)
    assert not [t for t in threading.enumerate() if t.name == "artifact-heartbeat"]


def test_a_blocking_delete_on_every_minio_host_sends_progress_while_it_runs(r, monkeypatch):
    """DW-16 review: ``_delete_objects`` wrapped only the r2-video branch; a MinIO delete blocked mute."""
    from conftest import make_delete_command

    for host, kwargs in (
        ("minio-projects", {}),
        ("minio-share", {"share": True}),
        ("minio-private", {"private": True}),
    ):
        assert r.pipeline.handle(
            FakeDelivery(make_command(**kwargs), 1, None, r.log, r.chaos)
        ).state == "published"
        monkeypatch.setattr(pipeline_mod, "HEARTBEAT_S", BEAT)
        quiet = FakeDelivery(make_delete_command(host=host), 1, None, r.log, r.chaos)
        during: list[int] = []
        with monkeypatch.context() as m:
            m.setattr(r.store, "delete", blocking(quiet, r.store.delete, during))
            assert r.pipeline.handle(quiet).state == "deleted"
        assert during, f"{host}: store.delete was never called"
        assert min(during) >= 5, f"{host}: delete blocked with only {during} progress calls"


def test_a_blocking_claim_check_fetch_sends_progress_while_it_runs(r, monkeypatch):
    files = {"index.html": "<h1>staged</h1>"}
    env = make_command(files=files, refs={"index.html"})
    r.stage(files, {"index.html"})
    monkeypatch.setattr(pipeline_mod, "HEARTBEAT_S", BEAT)
    quiet = FakeDelivery(env, 1, None, r.log, r.chaos)
    during: list[int] = []
    monkeypatch.setattr(r.staging, "fetch", blocking(quiet, r.staging.fetch, during))
    assert r.pipeline.handle(quiet).state == "published"
    assert during and min(during) >= 5, f"staging.fetch blocked with only {during} progress calls"


def test_a_blocking_duplicate_head_check_sends_progress_while_it_runs(r, monkeypatch):
    """The ledger head matches, so the command answers ``duplicate`` after ``_head_is_served``'s one
    verifier read per file; nothing else on this path calls the verifier."""
    assert r.pipeline.handle(FakeDelivery(make_command(), 1, None, r.log, r.chaos)).state == "published"
    monkeypatch.setattr(pipeline_mod, "HEARTBEAT_S", BEAT)
    quiet = FakeDelivery(make_command(requested_at="2026-12-04T18:00:00Z"), 1, None, r.log, r.chaos)
    during: list[int] = []
    monkeypatch.setattr(r.verifier, "sha256", blocking(quiet, r.verifier.sha256, during))
    assert r.pipeline.handle(quiet).state == "duplicate"
    assert during and min(during) >= 5, f"verifier.sha256 blocked with only {during} progress calls"
