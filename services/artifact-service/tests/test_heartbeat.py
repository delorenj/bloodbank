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
