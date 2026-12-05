"""DW-55: a handler the hub selects either runs to a recorded end or leaves an explicit failure.

The live drop (2026-12-05, claude PostToolUse 5af47aa2-...): the receipt journal
timed out (`sqlite3.OperationalError: database is locked`) while recording a
handler as `started`. `spawn_async.guarded` caught the exception, logged one
line and returned, so bloodbank-publisher, orca-status and skill-lint stayed
`selected` forever and never ran: the PostToolUse never became
bloodbank.agent.tool.completed. The same lock timeout at `claim` or `select`
failed the whole dispatch (every handler of the hook, sync guards included).

The journal is bookkeeping; the handler is the work. These tests inject the
exact failure at every journal step, for async and sync handlers alike, and
check the work still happens and the outcome is either recorded or logged.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

from test_hub import HUB_DIR, HubHarness

sys.path.insert(0, str(HUB_DIR))
import receipts  # noqa: E402
from receipts import ReceiptStore, now_iso  # noqa: E402

LOCKED = "database is locked"


def locked() -> sqlite3.OperationalError:
    return sqlite3.OperationalError(LOCKED)


# --------------------------------------------------------------------------
# The store: in-process writers never time out against each other
# --------------------------------------------------------------------------

def test_concurrent_writers_in_one_process_never_hit_a_busy_journal(tmp_path, monkeypatch):
    """The hub journals from up to 32 executor threads. Each one used to open its own
    connection and race the others for SQLite's file lock with a 2 s busy poll; under
    hook bursts the unlucky writer lost and raised. Force a zero busy timeout so any
    lock race fails at once: in-process writers must queue, never collide."""
    real_connect = sqlite3.connect

    def impatient(*args, **kwargs):
        kwargs["timeout"] = 0
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(receipts.sqlite3, "connect", impatient)
    store = ReceiptStore(tmp_path / "receipts.sqlite3")
    errors: list[BaseException] = []
    start = threading.Barrier(12)

    def hook(worker: int) -> None:
        try:
            start.wait()
            for n in range(25):
                iid = f"w{worker}-{n}"
                store.claim({"invocation_id": iid, "cli": "claude", "native": "PostToolUse",
                             "role": "post_tool", "event_type": None, "session_id": "s",
                             "identity_kind": "tool_call", "received_at": now_iso()})
                store.select(iid, "bloodbank-publisher", "async")
                store.update(iid, "bloodbank-publisher", "started")
                store.update(iid, "bloodbank-publisher", "succeeded", duration_ms=1)
                store.detail(iid)
        except BaseException as exc:  # noqa: BLE001 - the assertion reports it
            errors.append(exc)

    threads = [threading.Thread(target=hook, args=(w,)) for w in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors[:3]
    assert store.summary()["totals"] == {"succeeded": 12 * 25}


def test_selections_are_one_transaction(tmp_path):
    """A hook's selections land together or not at all: a partial write left the
    publisher `selected` while the dispatch that would have spawned it had died."""
    store = ReceiptStore(tmp_path / "receipts.sqlite3")
    store.claim({"invocation_id": "i", "cli": "claude", "native": "PostToolUse", "role": "post_tool",
                 "event_type": None, "session_id": "s", "identity_kind": "tool_call",
                 "received_at": now_iso()})
    store.select_all("i", [("bloodbank-publisher", "async", None), ("guard", "sync", None),
                           ("needs-pane", "async", "missing_environment")])
    item = store.detail("i")
    assert {e["handler_id"]: e["status"] for e in item["executions"]} == {
        "bloodbank-publisher": "selected", "guard": "selected", "needs-pane": "skipped"}
    assert [e["status"] for e in item["timeline"]] == ["received", "selected", "selected", "skipped"]


def test_an_update_without_a_selection_row_still_records_the_handler(tmp_path):
    store = ReceiptStore(tmp_path / "receipts.sqlite3")
    store.claim({"invocation_id": "i", "cli": "claude", "native": "PostToolUse", "role": "post_tool",
                 "event_type": None, "session_id": "s", "identity_kind": "tool_call",
                 "received_at": now_iso()})
    store.update("i", "bloodbank-publisher", "succeeded", mode="async", duration_ms=3)
    item = store.detail("i")
    assert item["status"] == "succeeded"
    assert item["executions"][0]["handler_id"] == "bloodbank-publisher"
    assert item["executions"][0]["status"] == "succeeded"


# --------------------------------------------------------------------------
# The server: journal failures never cost a handler its run
# --------------------------------------------------------------------------

PUBLISHER = """import json, sys
from pathlib import Path
payload = json.load(sys.stdin)
Path(sys.argv[1]).write_text(payload.get("tool_use_id", "ran"))
print(json.dumps({"status": "succeeded", "event_id": "evt-1",
                  "event_type": "bloodbank.agent.tool.completed", "publish_status": "sent"}))
"""

TOUCH = """import sys
from pathlib import Path
Path(sys.argv[1]).write_text("ran")
print(sys.argv[2] if len(sys.argv) > 2 else "")
"""


@pytest.fixture
def hub_module(tmp_path, monkeypatch):
    import hub
    (tmp_path / "overlay").mkdir()
    monkeypatch.setattr(hub, "RECEIPT_PATH", tmp_path / "receipts.sqlite3")
    monkeypatch.setattr(hub, "LOG_PATH", tmp_path / "hub.log")
    monkeypatch.setattr(hub, "FAILURE_PATH", tmp_path / "request-failures.jsonl")
    monkeypatch.setattr(hub, "OVERLAY_DIR", tmp_path / "overlay")
    monkeypatch.setattr(hub, "OBSERVATION_DEBOUNCE", 0.0)
    monkeypatch.setattr(hub, "REGISTRY", tmp_path / "handlers.toml")
    return hub


def make_server(hub, tmp_path: Path, registry: str):
    hub.REGISTRY.write_text(registry)
    server = hub.Server()
    publisher = tmp_path / "publisher.py"
    publisher.write_text(PUBLISHER)

    def fake_publisher(cli, native, binding):
        if binding is None or not binding.get("event_type"):
            return None
        return hub.Handler({"id": "bloodbank-publisher", "mode": "async", "on_native": [native],
                            "command": [sys.executable, str(publisher), str(tmp_path / "published")],
                            "timeout_ms": 5000})

    server.publisher = fake_publisher
    return server


def registry_rows(tmp_path: Path) -> str:
    touch = tmp_path / "touch.py"
    touch.write_text(TOUCH)
    return (f'[[handler]]\nid="skill-lint"\nmode="async"\non=["post_tool"]\n'
            f'command=["{sys.executable}","{touch}","{tmp_path / "linted"}"]\ntimeout_ms=5000\n'
            f'[[handler]]\nid="guard"\nmode="sync"\non=["post_tool"]\n'
            f'command=["{sys.executable}","{touch}","{tmp_path / "guarded"}","GUARD-CONTEXT"]\ntimeout_ms=5000\n')


def post_tool(call="toolu_dw55"):
    return {"v": 1, "cli": "claude", "native": "PostToolUse", "cwd": "/tmp", "env": {},
            "payload": {"session_id": "dw55-session", "tool_use_id": call, "tool_name": "Write",
                        "tool_input": {"file_path": "/tmp/x"}, "tool_response": {"success": True}}}


async def settle(server, timeout=10.0):
    deadline = time.monotonic() + timeout
    while server.background and time.monotonic() < deadline:
        await asyncio.wait(set(server.background), timeout=max(0.0, deadline - time.monotonic()))


def fail_once(store, method: str, when=lambda *a, **k: True):
    real = getattr(store, method)
    state = {"tripped": False}

    def flaky(*args, **kwargs):
        if not state["tripped"] and when(*args, **kwargs):
            state["tripped"] = True
            raise locked()
        return real(*args, **kwargs)

    setattr(store, method, flaky)
    return state


def test_publisher_runs_when_recording_it_started_fails(hub_module, tmp_path):
    """The exact DW-55 drop: `update(..., "started")` times out for the publisher."""
    hub = hub_module

    async def scenario():
        server = make_server(hub, tmp_path, registry_rows(tmp_path))
        tripped = fail_once(server.store, "update",
                            lambda iid, hid, status, **_: hid == "bloodbank-publisher" and status == "started")
        reply = await server.dispatch(post_tool())
        await settle(server)
        return server, reply, tripped

    server, reply, tripped = asyncio.run(scenario())
    assert tripped["tripped"]
    assert (tmp_path / "published").read_text() == "toolu_dw55"
    item = server.store.detail(reply["invocation_id"])
    statuses = {e["handler_id"]: e["status"] for e in item["executions"]}
    assert statuses["bloodbank-publisher"] == "succeeded", item
    assert item["status"] == "succeeded"
    assert "receipt update lost" in (tmp_path / "hub.log").read_text()


def test_every_handler_runs_when_selection_journal_fails(hub_module, tmp_path):
    hub = hub_module

    async def scenario():
        server = make_server(hub, tmp_path, registry_rows(tmp_path))
        fail_once(server.store, "select_all")
        reply = await server.dispatch(post_tool())
        await settle(server)
        return server, reply

    server, reply = asyncio.run(scenario())
    assert (tmp_path / "published").exists()
    assert (tmp_path / "linted").exists()
    assert (tmp_path / "guarded").exists()
    assert "GUARD-CONTEXT" in reply["stdout"]
    item = server.store.detail(reply["invocation_id"])
    # The selection row was lost, the outcomes were not.
    assert {e["handler_id"]: e["status"] for e in item["executions"]} == {
        "bloodbank-publisher": "succeeded", "skill-lint": "succeeded", "guard": "succeeded"}


def test_every_handler_runs_unjournaled_when_the_claim_fails(hub_module, tmp_path):
    hub = hub_module

    async def scenario():
        server = make_server(hub, tmp_path, registry_rows(tmp_path))
        fail_once(server.store, "claim")
        reply = await server.dispatch(post_tool())
        await settle(server)
        return server, reply

    server, reply = asyncio.run(scenario())
    assert (tmp_path / "published").exists()
    assert (tmp_path / "linted").exists()
    assert "GUARD-CONTEXT" in reply["stdout"]
    log = (tmp_path / "hub.log").read_text()
    assert "unjournaled" in log
    assert reply["invocation_id"] in log


def test_a_terminal_outcome_that_could_not_be_recorded_is_written_later(hub_module, tmp_path):
    hub = hub_module

    async def scenario():
        server = make_server(hub, tmp_path, registry_rows(tmp_path))
        fail_once(server.store, "update",
                  lambda iid, hid, status, **_: hid == "bloodbank-publisher" and status == "succeeded")
        reply = await server.dispatch(post_tool())
        await settle(server)
        before = server.store.detail(reply["invocation_id"])
        await server.reconcile_receipts()
        return server, reply, before

    server, reply, before = asyncio.run(scenario())
    pub = {e["handler_id"]: e for e in before["executions"]}["bloodbank-publisher"]
    assert pub["status"] == "started"
    after = {e["handler_id"]: e for e in server.store.detail(reply["invocation_id"])["executions"]}
    assert after["bloodbank-publisher"]["status"] == "succeeded"
    assert after["bloodbank-publisher"]["event_id"] == "evt-1"


def test_a_selected_handler_with_no_live_task_is_recorded_as_orphaned(hub_module, tmp_path, monkeypatch):
    """Backstop for any future lost task: nothing may sit `selected` forever."""
    hub = hub_module
    monkeypatch.setattr(hub, "ORPHAN_GRACE", 0.0)

    async def scenario():
        server = make_server(hub, tmp_path, registry_rows(tmp_path))
        store = server.store
        for iid in ("lost", "queued"):
            store.claim({"invocation_id": iid, "cli": "hermes", "native": "post_tool_call",
                         "role": "post_tool", "event_type": None, "session_id": "s",
                         "identity_kind": "tool_call", "received_at": now_iso()})
            store.select(iid, "bloodbank-publisher", "async")
        server.inflight[("queued", "bloodbank-publisher")] = None
        store.claim({"invocation_id": "bare", "cli": "claude", "native": "Stop", "role": None,
                     "event_type": None, "session_id": "s", "identity_kind": "provided",
                     "received_at": now_iso()})
        await asyncio.sleep(0.01)
        await server.reconcile_receipts()
        return server

    server = asyncio.run(scenario())
    lost = server.store.detail("lost")
    assert lost["executions"][0]["status"] == "failed"
    assert lost["executions"][0]["reason"] == "hub_orphaned"
    assert lost["executions"][0]["publish_status"] == "unknown"
    assert lost["status"] == "failed"
    assert server.store.detail("queued")["executions"][0]["status"] == "selected"
    assert server.store.detail("bare")["status"] == "failed"
    assert server.store.detail("bare")["timeline"][-1]["reason"] == "hub_orphaned"
    assert "hub_orphaned" in (tmp_path / "hub.log").read_text()


def test_only_the_publisher_receives_the_observed_time(hub_module, monkeypatch):
    hub = hub_module
    monkeypatch.setenv("BB_HOOK_OBSERVED_AT", "inherited-from-an-outer-hook")
    req = {"cli": "claude", "native": "PostToolUse", "invocation_id": "i", "observed_at": "2026-12-05T17:17:50.745Z"}
    assert hub._child_env(req, "post_tool", "bloodbank-publisher")["BB_HOOK_OBSERVED_AT"] == "2026-12-05T17:17:50.745Z"
    assert "BB_HOOK_OBSERVED_AT" not in hub._child_env(req, "post_tool", "hindsight-retain")


# --------------------------------------------------------------------------
# End to end: a real hub, a real lock held by another process
# --------------------------------------------------------------------------

def test_hub_runs_handlers_while_another_process_holds_the_journal(tmp_path):
    marker = tmp_path / "ran"
    registry = (f'[[handler]]\nid="retain"\nmode="async"\non=["post_tool"]\n'
                f'command=["/usr/bin/touch","{marker}"]\ntimeout_ms=3000\n')
    env = {"HOOK_HUB_JOURNAL_BUSY_TIMEOUT": "0.2"}
    with HubHarness(tmp_path, registry, env) as hub:
        hub.request("claude", "PostToolUse", {"session_id": "warm", "tool_use_id": "warm"})
        holder = sqlite3.connect(tmp_path / "receipts.sqlite3", timeout=5, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        try:
            reply = hub.request("claude", "PostToolUse", {"session_id": "s", "tool_use_id": "under-lock"})
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        assert reply["handled"] == ["retain"]
        assert marker.exists()
        log = hub.log.read_text()
        assert "unjournaled" in log and reply["invocation_id"] in log
        assert "dispatch:OperationalError" not in log


# --------------------------------------------------------------------------
# Review of the DW-55 fix: write capacity and a bounded queue
# --------------------------------------------------------------------------

def _claim(store, iid):
    return store.claim({"invocation_id": iid, "cli": "claude", "native": "PostToolUse",
                        "role": "post_tool", "event_type": None, "session_id": "s",
                        "identity_kind": "tool_call", "received_at": now_iso()})


def test_the_journal_does_not_fsync_every_commit(tmp_path):
    """A hook is ~6 journal commits. At synchronous=FULL each paid an fsync (~4 ms on
    the live disk against ~0.5 ms without), so the serialized writer topped out near
    180 writes/s against a measured live peak of 165. WAL with NORMAL syncs at
    checkpoints: an app crash loses nothing; only an OS crash can roll back the tail
    of the journal, and the journal is repaired by recovery either way."""
    store = ReceiptStore(tmp_path / "receipts.sqlite3")
    with store.reader() as db:
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL


def test_the_sync_level_is_configurable(tmp_path):
    store = ReceiptStore(tmp_path / "receipts.sqlite3", sync="FULL")
    with store.reader() as db:
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
    with pytest.raises(ValueError):
        ReceiptStore(tmp_path / "other.sqlite3", sync="1; DROP TABLE x")


def test_a_write_queue_that_never_drains_is_bounded(tmp_path):
    """Writers queue on one mutex. With no bound, a stall (a long checkpoint, another
    process holding the file) parked every dispatch at `claim`, sync PreToolUse guards
    included, for as long as it lasted. The wait is capped: past it the write raises
    JournalBusy, which hub.py already turns into 'dispatch unjournaled' / 'rewrite
    later', and the refusal is counted."""
    store = ReceiptStore(tmp_path / "receipts.sqlite3", queue_timeout=0.2)
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with store.connect():
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)
    started = time.monotonic()
    try:
        with pytest.raises(receipts.JournalBusy):
            _claim(store, "queued")
        waited = time.monotonic() - started
    finally:
        release.set()
        holder.join(5)
    assert 0.15 <= waited < 2.0
    assert isinstance(receipts.JournalBusy("x"), sqlite3.OperationalError)
    stats = store.write_stats()
    assert stats["queue_timeouts"] == 1
    # The mutex is free again and the store is healthy.
    assert _claim(store, "after") is True


def test_write_stats_report_how_long_writers_wait(tmp_path):
    store = ReceiptStore(tmp_path / "receipts.sqlite3")
    for n in range(20):
        _claim(store, f"i{n}")
    stats = store.write_stats()
    assert stats["writes"] >= 20
    assert stats["queue_timeouts"] == 0
    assert 0.0 <= stats["wait_p50_ms"] <= stats["wait_p99_ms"] <= stats["wait_max_ms"]


def test_the_hub_status_exposes_journal_write_pressure(hub_module, tmp_path):
    hub = hub_module

    async def scenario():
        server = make_server(hub, tmp_path, registry_rows(tmp_path))
        await server.dispatch(post_tool())
        await settle(server)
        return await server.status()

    status = asyncio.run(scenario())
    journal = status["hub"]["accountability"]["journal"]
    assert journal["writes"] > 0 and "wait_p99_ms" in journal and "queue_timeouts" in journal
