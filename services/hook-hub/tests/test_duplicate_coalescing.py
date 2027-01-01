import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hub as h


def test_duplicate_flood_coalesces_under_held_accounting(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(h, 'RECEIPT_PATH', tmp_path / 'flood.db')
    monkeypatch.setattr(h, 'PUBLISH_SPOOL', str(tmp_path / 'spool'))

    async def run():
        server = h.Server()
        server.cfg.handlers = [h.Handler({'id': 'slow', 'mode': 'sync', 'on': ['prompt_submit'],
            'command': ['/bin/sh', '-c', 'sleep 1; printf SAFE'], 'timeout_ms': 3000})]
        server.cfg.bindings = {('claude', 'UserPromptSubmit'): {'role': 'prompt_submit'}}
        server.cfg.maybe_reload = lambda: None
        server._resolve_attribution = lambda req: ('hook-hub', 'service', None)
        entered, release = asyncio.Event(), asyncio.Event()
        original = server.journal
        writes = []
        async def journal(method, *args, **kwargs):
            if method == 'record_duplicate':
                writes.append(args[1])
                entered.set()
                await release.wait()
                if len(writes) == 1:
                    raise sqlite3.OperationalError('transient duplicate write')
            return await original(method, *args, **kwargs)
        server.journal = journal
        listener = await asyncio.start_unix_server(server.handle, path='flood.sock')
        async def invoke(budget):
            reader, writer = await asyncio.open_unix_connection('flood.sock')
            writer.write(json.dumps({'v': 1, 'cli': 'claude', 'native': 'UserPromptSubmit', 'env': {},
                'budget_s': budget, 'payload': {'session_id': 'same', 'event_id': 'same',
                                                'prompt': 'PRIVATE'}}).encode() + b'\n')
            await writer.drain()
            reply = json.loads(await asyncio.wait_for(reader.readline(), 4))
            writer.close(); await writer.wait_closed()
            return reply
        try:
            first = asyncio.create_task(invoke(3))
            for _ in range(200):
                if server.pending:
                    break
                await asyncio.sleep(.005)
            assert server.pending
            start = time.monotonic()
            replies = await asyncio.gather(*(invoke(.1) for _ in range(100)))
            assert time.monotonic() - start < .8
            assert all(r['deduplicated'] and r['stdout'] == '' for r in replies)
            assert len(server.duplicate_counts) == len(server.duplicate_done) == 1
            assert sum(server.duplicate_counts.values()) == 100
            assert not any(getattr(t.get_coro(), '__name__', '') == 'account_duplicate' for t in server.background)
            assert (await first)['stdout'] == 'SAFE'
            await asyncio.wait_for(entered.wait(), 2)
            assert sum(getattr(t.get_coro(), '__name__', '') == 'flush_duplicate_counts' for t in server.background) == 1
            assert writes == [100]
            release.set()
            worker = server.duplicate_flusher
            assert worker is not None
            await asyncio.wait_for(worker, 2)
            assert sum(server.duplicate_counts.values()) == 100
            await server.drain()
            assert writes == [100, 100]
            assert not server.duplicate_counts and not server.duplicate_done
            with sqlite3.connect(tmp_path / 'flood.db') as db:
                assert db.execute('SELECT deduplicated FROM invocations').fetchone()[0] == 100
                assert db.execute("SELECT count(*) FROM executions WHERE handler_id='slow'").fetchone()[0] == 1
                assert 'PRIVATE' not in str(db.execute('SELECT * FROM receipt_events').fetchall())
        finally:
            release.set(); listener.close(); await listener.wait_closed()
            await asyncio.gather(*list(server.background), return_exceptions=True)
            server.attribution_pool.shutdown(wait=True); server.store.close()
    asyncio.run(run())


def test_cancelled_claim_keeps_accounting_until_claim_finishes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(h, 'RECEIPT_PATH', tmp_path / 'cancel.db')
    monkeypatch.setattr(h, 'PUBLISH_SPOOL', str(tmp_path / 'spool'))

    async def run():
        server = h.Server()
        server.cfg.handlers = []
        server.cfg.bindings = {('claude', 'UserPromptSubmit'): {'role': 'prompt_submit'}}
        server.cfg.maybe_reload = lambda: None
        committed, release = asyncio.Event(), asyncio.Event()
        original = server.journal
        async def journal(method, *args, **kwargs):
            result = await original(method, *args, **kwargs)
            if method == 'claim':
                committed.set()
                await release.wait()
            return result
        server.journal = journal
        req = {'v': 1, 'cli': 'claude', 'native': 'UserPromptSubmit', 'env': {},
               'payload': {'session_id': 'cancel', 'event_id': 'cancel'}}
        try:
            first = asyncio.create_task(server.dispatch(req))
            await asyncio.wait_for(committed.wait(), 2)
            duplicate = asyncio.create_task(server.dispatch({**req, 'budget_s': .1}))
            await asyncio.sleep(.02)
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            assert (await duplicate)['deduplicated']
            assert sum(server.duplicate_counts.values()) == 1
            assert server.attribution_admissions
            await server.reconcile_receipts()
            assert sum(server.duplicate_counts.values()) == 1
            release.set()
            for _ in range(100):
                if not server.duplicate_counts:
                    break
                await asyncio.sleep(.02)
            assert not server.duplicate_counts and not server.attribution_admissions
            with sqlite3.connect(tmp_path / 'cancel.db') as db:
                assert db.execute('SELECT deduplicated FROM invocations').fetchone()[0] == 1
        finally:
            release.set()
            await asyncio.gather(*list(server.background), return_exceptions=True)
            server.attribution_pool.shutdown(wait=True); server.store.close()
    asyncio.run(run())


def test_distinct_duplicate_backlog_cap_and_retry_cadence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(h, 'RECEIPT_PATH', tmp_path / 'cap.db')
    monkeypatch.setattr(h, 'PUBLISH_SPOOL', str(tmp_path / 'spool'))
    monkeypatch.setattr(h, 'DUPLICATE_AGGREGATE_LIMIT', 2)
    monkeypatch.setattr(h, 'RECONCILE_INTERVAL', 1.5)
    warnings = []
    monkeypatch.setattr(h, 'warn', warnings.append)

    async def run():
        server = h.Server()
        server.cfg.handlers = [h.Handler({'id': 'slow', 'mode': 'sync', 'on': ['prompt_submit'],
            'command': ['/bin/sh', '-c', 'sleep .4; printf SAFE'], 'timeout_ms': 3000})]
        server.cfg.bindings = {('claude', 'UserPromptSubmit'): {'role': 'prompt_submit'}}
        server.cfg.maybe_reload = lambda: None
        server._resolve_attribution = lambda req: ('hook-hub', 'service', None)
        original = server.journal
        fail = True
        writes = []
        async def journal(method, *args, **kwargs):
            if method == 'record_duplicate':
                writes.append(args)
                if fail:
                    raise sqlite3.OperationalError('accounting unavailable')
            return await original(method, *args, **kwargs)
        server.journal = journal
        listener = await asyncio.start_unix_server(server.handle, path='cap.sock')
        async def invoke(i, budget):
            reader, writer = await asyncio.open_unix_connection('cap.sock')
            writer.write(json.dumps({'v': 1, 'cli': 'claude', 'native': 'UserPromptSubmit',
                'budget_s': budget, 'env': {}, 'payload': {'session_id': str(i), 'event_id': str(i)}}).encode() + b'\n')
            await writer.drain()
            reply = json.loads(await asyncio.wait_for(reader.readline(), 4))
            writer.close(); await writer.wait_closed()
            return reply
        try:
            for wave in range(2):
                ids = range(wave * 2, wave * 2 + 2)
                owners = [asyncio.create_task(invoke(i, 2)) for i in ids]
                for _ in range(200):
                    if len(server.pending) >= 2:
                        break
                    await asyncio.sleep(.005)
                assert len(server.pending) == 2
                start = time.monotonic()
                dupes = await asyncio.gather(*(invoke(i, .1) for i in ids))
                assert time.monotonic() - start < .7
                assert all(r['deduplicated'] and r['stdout'] == '' for r in dupes)
                assert all(r['stdout'] == 'SAFE' for r in await asyncio.gather(*owners))
                await asyncio.sleep(.05)
                assert len(server.duplicate_counts) == 2
                assert sum(getattr(t.get_coro(), '__name__', '') == 'flush_duplicate_counts'
                           for t in server.background) <= 1
            assert len(writes) == 1
            assert server.accountability['duplicate_accounting_dropped'] == 2
            assert any('capacity exceeded' in message for message in warnings)
            assert not server.pending
            fail = False
            await asyncio.sleep(max(0, server.duplicate_retry_after - time.monotonic()) + .01)
            await server.reconcile_receipts()
            worker = server.duplicate_flusher
            assert worker is not None
            await asyncio.wait_for(worker, 2)
            assert not server.duplicate_counts and not server.duplicate_done
            with sqlite3.connect(tmp_path / 'cap.db') as db:
                assert db.execute('SELECT sum(deduplicated) FROM invocations').fetchone()[0] == 2
                assert db.execute('SELECT count(*) FROM executions').fetchone()[0] == 4
        finally:
            listener.close(); await listener.wait_closed()
            await asyncio.gather(*list(server.background), return_exceptions=True)
            server.attribution_pool.shutdown(wait=True); server.store.close()
    asyncio.run(run())
