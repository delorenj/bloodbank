"""BB-95: selection, in-flight ownership and retention at the real hub boundary."""
import asyncio
import sqlite3

import pytest

from test_handler_accountability import hub_module, make_server, post_tool, settle


@pytest.mark.parametrize("policy", ["age", "count"])
@pytest.mark.parametrize("selection_fails", [True, False])
def test_dispatch_retains_intent_across_pruning(hub_module, tmp_path, monkeypatch, policy, selection_fails):
    hub = hub_module
    monkeypatch.setattr(hub, "ORPHAN_GRACE", 0.0)
    registry = ('[[handler]]\nid="fast"\nmode="async"\non=["post_tool"]\ncommand=["/bin/true"]\n'
                '[[handler]]\nid="slow"\nmode="async"\non=["post_tool"]\ncommand=["/bin/true"]\n')

    async def scenario():
        server = make_server(hub, tmp_path, registry)
        server.publisher = lambda *args: None
        original = server.store.select_all
        blocked = selection_fails
        def select(*args, **kwargs):
            if blocked:
                raise sqlite3.OperationalError("injected")
            return original(*args, **kwargs)
        server.store.select_all = select
        start_slow, finish_slow, fast_done, slow_started = (asyncio.Event() for _ in range(4))
        original_execute = server.execute
        async def execute(h, *args):
            if h.id == "slow":
                await start_slow.wait()
            return await original_execute(h, *args)
        server.execute = execute
        async def run(h, *args):
            if h.id == "fast":
                fast_done.set()
            else:
                slow_started.set()
                await finish_slow.wait()
            return hub.HandlerResult("succeeded", exit_code=0)
        monkeypatch.setattr(hub, "run_handler", run)
        reply = await server.dispatch(post_tool())
        iid = reply["invocation_id"]
        await asyncio.wait_for(fast_done.wait(), 5)
        while (iid, "fast") in server.inflight:
            await asyncio.sleep(0.001)
        def check():
            item = server.store.detail(iid)
            assert item and item["status"] == "received"
            assert item["timeline"][0]["status"] == "received"
        def prune():
            server.store.prune(days=-1 if policy == "age" else 30,
                               max_invocations=0 if policy == "count" else 100000)
        await server.reconcile_receipts()
        prune()
        check()
        if selection_fails:
            assert "slow" not in {e["handler_id"] for e in server.store.detail(iid)["executions"]}
        start_slow.set()
        await asyncio.wait_for(slow_started.wait(), 5)
        await server.reconcile_receipts()
        prune()
        check()
        blocked = False
        await server.reconcile_receipts()
        prune()
        check()
        finish_slow.set()
        await settle(server)
        item = server.store.detail(iid)
        assert item["status"] == "succeeded"
        assert {e["handler_id"]: e["status"] for e in item["executions"]} == {"fast": "succeeded", "slow": "succeeded"}
        prune()
        assert server.store.detail(iid) is None
        with server.store.reader() as db:
            for table in ("executions", "receipt_events", "observation_revisions"):
                assert db.execute(f"SELECT COUNT(*) FROM {table} WHERE invocation_id=?", (iid,)).fetchone()[0] == 0
    asyncio.run(scenario())


def test_failed_selection_after_all_handlers_finish_is_reconstructed(hub_module, tmp_path, monkeypatch):
    hub = hub_module
    monkeypatch.setattr(hub, "ORPHAN_GRACE", 0.0)
    registry = ('[[handler]]\nid="one"\nmode="async"\non=["post_tool"]\ncommand=["/bin/true"]\n')

    async def scenario():
        server = make_server(hub, tmp_path, registry)
        server.publisher = lambda *args: None
        original = server.store.select_all
        def failed(*args, **kwargs):
            raise sqlite3.OperationalError("injected")
        server.store.select_all = failed
        async def run(*args):
            return hub.HandlerResult("succeeded", exit_code=0, event_id="original")
        monkeypatch.setattr(hub, "run_handler", run)
        reply = await server.dispatch(post_tool())
        await settle(server)
        iid = reply["invocation_id"]
        await server.reconcile_receipts()
        assert server.store.detail(iid)["status"] == "received"
        server.store.prune(max_invocations=0)
        assert server.store.detail(iid) is not None
        server.store.select_all = original
        await server.reconcile_receipts()
        item = server.store.detail(iid)
        assert item["status"] == "succeeded"
        assert item["executions"][0]["event_id"] == "original"
        assert item["executions"][0]["status"] == "succeeded"
    asyncio.run(scenario())


def test_recovery_preserves_terminal_children_and_marks_unknown_selection_failed(tmp_path):
    from receipts import ReceiptStore, now_iso
    store = ReceiptStore(tmp_path / "recovery.sqlite3")
    store.claim({"invocation_id": "i", "cli": "x", "native": "x", "role": None,
                 "event_type": None, "session_id": None, "identity_kind": "provided", "received_at": now_iso()}, selection_open=True)
    store.update("i", "done", "succeeded", event_id="original")
    store.update("i", "active", "started")
    store.recover()
    item = store.detail("i")
    assert item["status"] == "failed"
    children = {e["handler_id"]: e for e in item["executions"]}
    assert children["done"]["status"] == "succeeded" and children["done"]["event_id"] == "original"
    assert children["active"]["status"] == "failed" and children["active"]["reason"] == "hub_restarted"
