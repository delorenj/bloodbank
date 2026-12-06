"""Ledger: location, file modes, WAL, tables, atomic commit, no secrets in any row."""
from __future__ import annotations

import os
import sqlite3
import stat
import threading

import pytest

from artifact_service.ledger import Ledger, default_path
from conftest import make_command, view_of

COLUMNS = {
    "ledger": ["command_id", "idempotency_key", "artifact_id", "state", "final", "reply_json", "updated_at"],
    "location": [
        "location", "artifact_id", "head_key", "head_meta_sha256", "watermark", "deleted",
        "share_token_sha256", "head_seq", "head_fact_id", "slug", "project_name",
    ],
    "outbox": ["event_id", "command_id", "envelope_json", "created_at", "published_at"],
    "video_token": ["name", "token", "basis", "command_id", "decided_at"],
    "video_token_override": ["command_id", "name", "sent_token", "kept_token", "decided_at"],
    "dead_letter": [
        "id", "command_id", "idempotency_key", "artifact_id", "error_code", "error", "deliveries",
        "created_at",
    ],
}
NOW = "2026-12-04T16:00:00Z"


def commit(ledger, command_id="c1", *, state="published", final=True, **extra):
    return ledger.commit(
        command_id=command_id,
        idempotency_key="k1",
        artifact_id="a1",
        state=state,
        final=final,
        reply_json='{"id":"r"}',
        now=NOW,
        **extra,
    )


def mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_default_path_is_under_home_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_path() == tmp_path / ".local/state/artifact-service/state.sqlite3"
    ledger = Ledger()
    try:
        assert ledger.path == tmp_path / ".local/state/artifact-service/state.sqlite3"
        assert ledger.path.exists()
        assert mode(ledger.path.parent) == 0o700
    finally:
        ledger.close()


def test_files_are_0600_and_wal(tmp_path):
    ledger = Ledger(tmp_path / "s" / "state.sqlite3")
    try:
        commit(ledger)
        for suffix in ("", "-wal", "-shm"):
            target = f"{ledger.path}{suffix}"
            if os.path.exists(target):
                assert mode(target) == 0o600, target
        assert mode(ledger.path) == 0o600
        db = sqlite3.connect(ledger.path)
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        db.close()
    finally:
        ledger.close()


def test_tables_and_columns(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        db = sqlite3.connect(ledger.path)
        for table, expected in COLUMNS.items():
            got = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
            assert got == expected, table
        db.close()
    finally:
        ledger.close()


def test_final_rows_only(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        commit(ledger, "failed-one", state="failed", final=False)
        assert ledger.final_reply("failed-one") is None
        assert ledger.row("failed-one")["state"] == "failed"
        commit(ledger, "failed-one")  # a failed row is overwritten by the terminal one
        assert ledger.final_reply("failed-one") == '{"id":"r"}'
    finally:
        ledger.close()


def test_final_row_is_never_overwritten(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        assert commit(ledger) is True
        outbox = {"event_id": "e9", "envelope_json": "{}"}
        assert commit(ledger, state="rejected", outbox=outbox) is False
        assert ledger.row("c1")["state"] == "published"
        assert ledger.pending_outbox() == []  # the refused commit wrote nothing at all
    finally:
        ledger.close()


def test_commit_is_atomic(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        outbox = {"event_id": "e1", "envelope_json": "{}"}
        with pytest.raises(KeyError):
            # ledger and outbox rows are written before the location step fails
            commit(ledger, outbox=outbox, location={"location": "loc-only"})
        assert ledger.row("c1") is None
        assert ledger.pending_outbox() == []
        assert ledger.head("loc-only") is None
        with pytest.raises(sqlite3.Error):
            commit(
                ledger,
                outbox=outbox,
                dead_letter={"command_id": "c1", "idempotency_key": "k", "error_code": "x", "error": "y",
                             "deliveries": None},
            )
        assert ledger.row("c1") is None and ledger.pending_outbox() == []
        assert ledger.dead_letters() == []
        # and the connection is still usable afterwards
        assert commit(ledger) is True
    finally:
        ledger.close()


def test_outbox_insert_or_ignore_and_mark(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        commit(ledger, "c1", outbox={"event_id": "e1", "envelope_json": '{"v":1}'})
        commit(ledger, "c2", outbox={"event_id": "e1", "envelope_json": '{"v":2}'})
        assert ledger.pending_outbox() == [("e1", "c1", '{"v":1}')]
        ledger.mark_published("e1", NOW)
        assert ledger.pending_outbox() == []
        commit(ledger, "c3", outbox={"event_id": "e1", "envelope_json": '{"v":3}'})
        assert ledger.pending_outbox() == []  # same event id: not re-queued
    finally:
        ledger.close()


def test_location_head_and_tombstone(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        loc = {
            "location": "L", "artifact_id": "a", "head_key": "k", "head_meta_sha256": "m",
            "watermark": NOW, "deleted": 0, "share_token_sha256": None,
        }
        commit(ledger, location=loc)
        assert ledger.head("L")["head_key"] == "k"
        assert ledger.tombstone("L") is True
        assert ledger.head("L")["deleted"] == 1
        assert ledger.tombstone("nope") is False
    finally:
        ledger.close()


def test_threads_commit_without_error(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    errors = []

    def work(i):
        try:
            for j in range(20):
                commit(ledger, f"c-{i}-{j}", outbox={"event_id": f"e-{i}-{j}", "envelope_json": "{}"})
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    try:
        assert not errors
        assert len(ledger.pending_outbox(limit=1000)) == 120
    finally:
        ledger.close()


def test_no_token_or_inline_bytes_in_any_row(r):
    marker = "INLINE-SECRET-MARKER-7f3a"
    files = {"index.html": f"<p>{marker}</p>\n"}
    token = "fedcba9876543210fedcba9876543210"
    for share in (False, True):
        env = make_command(files=files, share=share, token=token, name="leak-check")
        outcome, _ = r.deliver(env)
        assert outcome.state == "published"
    # an exhausted share command writes a dead-letter row too
    env = make_command(files={"index.html": f"<p>{marker}-x</p>\n"}, share=True, token=token, name="leak-dead")
    r.store.fail_put = RuntimeError(f"storage said no for {token}")
    outcome, _ = r.deliver(env, n=20)
    assert outcome.code == "retries_exhausted"
    text = r.table_text()
    assert token not in text
    assert marker not in text
    assert view_of(make_command(share=True, token=token)).share_token_sha256 in text


def test_existing_lax_state_dir_is_tightened_to_0700(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    os.chmod(state, 0o755)
    ledger = Ledger(state / "state.sqlite3")
    try:
        assert mode(state) == 0o700
    finally:
        ledger.close()


def test_an_older_ledger_gains_head_seq_without_losing_rows(tmp_path):
    """The live file predates head_seq: opening it adds the column and keeps every row."""
    path = tmp_path / "state.sqlite3"
    Ledger(path).close()
    db = sqlite3.connect(path)
    for column in ("project_name", "slug", "head_fact_id", "head_seq"):
        db.execute(f"ALTER TABLE location DROP COLUMN {column}")
    db.execute(
        "INSERT INTO location VALUES('L','a','k','m','2026-12-04T16:00:00Z',0,NULL)"
    )
    db.commit()
    db.close()
    ledger = Ledger(path)
    try:
        head = ledger.head("L")
        assert head["head_key"] == "k" and head["head_seq"] is None
    finally:
        ledger.close()


def test_head_seq_only_moves_forward(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        loc = {
            "location": "L", "artifact_id": "a", "head_key": "k", "head_meta_sha256": "m",
            "watermark": NOW, "deleted": 0, "share_token_sha256": None, "head_seq": 9,
        }
        commit(ledger, location=loc)
        commit(ledger, location={**loc, "head_seq": 4}, command_id="00000000-0000-4000-8000-000000000002")
        assert ledger.head("L")["head_seq"] == 9
    finally:
        ledger.close()


# ---------------------------------------------------------------- video token authority (story 3.3)


def test_the_first_binding_of_a_name_is_final(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        assert ledger.video_token("clip") is None
        assert ledger.bind_video_token("clip", "a" * 16, "sink", "c1", NOW) == ("a" * 16, True)
        assert ledger.bind_video_token("clip", "b" * 16, "sent", "c2", NOW) == ("a" * 16, False)
        assert ledger.video_token("clip") == "a" * 16
        assert ledger.bind_video_token("other", "b" * 16, "sent", "c3", NOW) == ("b" * 16, True)
    finally:
        ledger.close()


def test_a_command_releases_only_its_own_binding(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        ledger.bind_video_token("clip", "a" * 16, "sent", "c1", NOW)
        ledger.release_video_token("clip", "someone-else")
        assert ledger.video_token("clip") == "a" * 16
        ledger.release_video_token("clip", "c1")
        assert ledger.video_token("clip") is None
    finally:
        ledger.close()


def test_overrides_are_recorded_once_per_command_and_listed_in_order(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        ledger.record_token_override("c1", "clip", "s" * 16, "k" * 16, "2026-12-04T16:00:00Z")
        ledger.record_token_override("c1", "clip", "x" * 16, "y" * 16, "2026-12-04T17:00:00Z")  # a redelivery
        ledger.record_token_override("c2", "clip", "t" * 16, "k" * 16, "2026-12-04T16:30:00Z")
        assert ledger.token_overrides() == [
            {"command_id": "c1", "name": "clip", "sent_token": "s" * 16, "kept_token": "k" * 16,
             "decided_at": "2026-12-04T16:00:00Z"},
            {"command_id": "c2", "name": "clip", "sent_token": "t" * 16, "kept_token": "k" * 16,
             "decided_at": "2026-12-04T16:30:00Z"},
        ]
    finally:
        ledger.close()


def test_a_ledger_from_before_story_3_3_gains_the_token_tables(tmp_path):
    path = tmp_path / "state.sqlite3"
    first = Ledger(path)
    commit(first)
    first.close()
    db = sqlite3.connect(path)
    db.execute("DROP TABLE video_token")
    db.execute("DROP TABLE video_token_override")
    db.commit()
    db.close()
    ledger = Ledger(path)
    try:
        assert ledger.video_token("clip") is None and ledger.token_overrides() == []
        assert ledger.row("c1")["state"] == "published"  # the old rows are untouched
    finally:
        ledger.close()


# ---------------------------------------------------------------- epic 3 gate: a fact is found by its id


def _published(ledger, command_id, key, event_id, envelope=None):
    """A ``published`` row whose reply names ``event_id``; ``envelope`` adds the outbox row (a
    command whose fact id already existed gets none: the insert is ignored)."""
    import json as _json

    ledger.commit(
        command_id=command_id,
        idempotency_key=key,
        artifact_id="a1",
        state="published",
        final=True,
        reply_json=_json.dumps({"id": "r-" + command_id, "data": {"state": "published", "event_ids": [event_id]}}),
        now=NOW,
        outbox={"event_id": event_id, "envelope_json": envelope} if envelope is not None else None,
    )


def test_fact_by_key_finds_a_fact_another_command_put_in_the_outbox(tmp_path):
    """Two keys can yield one fact id (the id covers the OUTPUT manifest): the second command's
    outbox insert is ignored, so its fact is found through its own reply's event id."""
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        _published(ledger, "c1", "key-b", "F", envelope='{"id":"F"}')
        _published(ledger, "c2", "key-x", "F", envelope='{"id":"F","second":true}')
        assert ledger.outbox_envelope("F") == '{"id":"F"}'  # the first insert stays
        assert ledger.fact_by_key("key-b") == '{"id":"F"}'
        assert ledger.fact_by_key("key-x") == '{"id":"F"}'  # was None: every resend re-encoded
        assert ledger.fact_by_key("key-none") is None
        assert ledger.outbox_envelope("nope") is None
    finally:
        ledger.close()


def test_the_location_head_remembers_its_fact_id(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        loc = {
            "location": "L", "artifact_id": "a", "head_key": "k", "head_meta_sha256": "m",
            "watermark": NOW, "deleted": 0, "share_token_sha256": None, "head_seq": None,
            "head_fact_id": "F",
        }
        commit(ledger, location=loc)
        assert ledger.head("L")["head_fact_id"] == "F"
        commit(ledger, command_id="c2", location={k: v for k, v in loc.items() if k != "head_fact_id"})
        assert ledger.head("L")["head_fact_id"] is None  # a head without a fact (page, file) says so
    finally:
        ledger.close()


def test_an_older_ledger_gains_head_fact_id_without_losing_rows(tmp_path):
    path = tmp_path / "state.sqlite3"
    Ledger(path).close()
    db = sqlite3.connect(path)
    for column in ("project_name", "slug", "head_fact_id"):
        db.execute(f"ALTER TABLE location DROP COLUMN {column}")
    db.execute("INSERT INTO location VALUES('L','a','k','m','2026-12-04T16:00:00Z',0,NULL,7)")
    db.commit()
    db.close()
    ledger = Ledger(path)
    try:
        head = ledger.head("L")
        assert head["head_key"] == "k" and head["head_seq"] == 7 and head["head_fact_id"] is None
    finally:
        ledger.close()


def test_a_stale_binding_is_released_only_for_the_token_it_holds(tmp_path):
    """A binding whose token holds nothing any more (deleted out of band) is released by token, so a
    binding another command has just replaced is never dropped by mistake."""
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        ledger.bind_video_token("clip", "a" * 16, "sent", "c1", NOW)
        assert ledger.release_stale_video_token("clip", "b" * 16) is False
        assert ledger.video_token("clip") == "a" * 16
        assert ledger.release_stale_video_token("clip", "a" * 16) is True
        assert ledger.video_token("clip") is None
        assert ledger.bind_video_token("clip", "c" * 16, "sent", "c2", NOW) == ("c" * 16, True)
    finally:
        ledger.close()


def test_fact_by_key_reads_through_an_index(tmp_path):
    """The ledger is searched by idempotency key on every video duplicate check (epic 3 gate, DW-25 #8):
    a table scan would grow with the ledger. The index exists on a fresh file and on an old one."""
    import sqlite3

    led = Ledger(tmp_path / "s.sqlite3")
    plan = led._db.execute(
        "EXPLAIN QUERY PLAN SELECT reply_json FROM ledger WHERE idempotency_key = ? AND state = 'published' "
        "ORDER BY updated_at DESC, rowid DESC",
        ("k",),
    ).fetchall()
    assert any("ledger_idempotency_key" in str(row) for row in plan), plan
    led.close()
    old = tmp_path / "old.sqlite3"
    db = sqlite3.connect(old)
    db.execute("CREATE TABLE ledger (command_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL, artifact_id TEXT, "
               "state TEXT NOT NULL, final INTEGER NOT NULL, reply_json TEXT NOT NULL, updated_at TEXT NOT NULL)")
    db.commit()
    db.close()
    led = Ledger(old)
    names = {r[1] for r in led._db.execute("PRAGMA index_list(ledger)")}
    assert "ledger_idempotency_key" in names
    led.close()


# ---------------------------------------------------------------- purge queue (story 5.3)


def test_the_purge_queue_is_durable_per_command_and_insert_or_ignore(tmp_path):
    path = tmp_path / "q.sqlite3"
    ledger = Ledger(path)
    ledger.queue_purge("c1", ["https://v.delo.sh/t/page", "https://v.delo.sh/t/a.mp4"], "2026-12-05T10:00:00Z")
    ledger.queue_purge("c1", ["https://v.delo.sh/t/page"], "2026-12-05T10:00:05Z")  # a redelivery re-queues
    ledger.queue_purge("c2", ["https://v.delo.sh/u/page"], "2026-12-05T10:00:06Z")
    ledger.close()
    ledger = Ledger(path)  # survives a restart
    try:
        assert ledger.queued_purges("c1") == ["https://v.delo.sh/t/page", "https://v.delo.sh/t/a.mp4"]
        ledger.clear_purges("c1")
        assert ledger.queued_purges("c1") == [] and ledger.queued_purges("c2") == ["https://v.delo.sh/u/page"]
    finally:
        ledger.close()


def test_release_video_name_drops_the_binding_whoever_made_it(tmp_path):
    ledger = Ledger(tmp_path / "q.sqlite3")
    try:
        ledger.bind_video_token("clip", "a" * 16, "sent", "c1", "2026-12-05T10:00:00Z")
        assert ledger.release_video_name("clip") is True
        assert ledger.video_token("clip") is None and ledger.release_video_name("clip") is False
    finally:
        ledger.close()


def test_a_deleted_command_counts_as_a_success_for_the_seed(tmp_path):
    ledger = Ledger(tmp_path / "q.sqlite3")
    try:
        ledger.commit(
            command_id="c1", idempotency_key="k1", artifact_id=None, state="deleted", final=True,
            reply_json="{}", now="2026-12-05T10:00:00Z",
        )
        assert ledger.last_success_time() == "2026-12-05T10:00:00Z"
    finally:
        ledger.close()


# ---------------------------------------------------------------- DW-40/41: the location's identity


def test_the_location_head_remembers_its_project_identity(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        loc = {
            "location": "L", "artifact_id": "a", "head_key": "k", "head_meta_sha256": "m",
            "watermark": NOW, "deleted": 0, "share_token_sha256": None, "head_seq": None,
            "slug": "alpha", "project_name": "Alpha",
        }
        commit(ledger, location=loc)
        head = ledger.head("L")
        assert (head["slug"], head["project_name"]) == ("alpha", "Alpha")
        # a write that does not know the identity (no columns) never erases it
        commit(ledger, command_id="c2", location={k: v for k, v in loc.items() if k not in ("slug", "project_name")})
        head = ledger.head("L")
        assert (head["slug"], head["project_name"]) == ("alpha", "Alpha")
        # a write that does know it replaces it (a tombstoned location claimed by another project)
        commit(ledger, command_id="c3", location={**loc, "slug": "beta", "project_name": "Beta"})
        assert ledger.head("L")["slug"] == "beta"
    finally:
        ledger.close()


def test_an_older_ledger_recovers_each_locations_identity_from_its_facts(tmp_path):
    """The live file predates the identity columns: opening it names every location whose fact the outbox
    still holds, and leaves the rest NULL (the sending command's identity then stands)."""
    import json

    path = tmp_path / "state.sqlite3"
    ledger = Ledger(path)
    fact = {"data": {"project": {"slug": "alpha", "name": "Alpha Project"}, "artifact": {"artifact_id": "a-known"}}}
    commit(ledger, "c1", outbox={"event_id": "e1", "envelope_json": json.dumps(fact)})
    for loc, aid in (("known", "a-known"), ("unknown", "a-unknown")):
        commit(ledger, f"c-{loc}", location={
            "location": loc, "artifact_id": aid, "head_key": "k", "head_meta_sha256": "m",
            "watermark": NOW, "deleted": 0, "share_token_sha256": None, "head_seq": None,
        })
    ledger.close()
    db = sqlite3.connect(path)
    for column in ("project_name", "slug"):
        db.execute(f"ALTER TABLE location DROP COLUMN {column}")
    db.commit()
    db.close()
    ledger = Ledger(path)
    try:
        known, unknown = ledger.head("known"), ledger.head("unknown")
        assert (known["slug"], known["project_name"]) == ("alpha", "Alpha Project")
        assert (unknown["slug"], unknown["project_name"]) == (None, None)
    finally:
        ledger.close()


# ---------------------------------------------------------------- DW-22: a terminal fate for an orphan


def test_an_old_failed_row_is_abandoned_final_and_still_open_to_a_resend(tmp_path):
    from artifact_service.ledger import ABANDONED

    ledger = Ledger(tmp_path / "state.sqlite3")
    try:
        commit(ledger, "old", state="failed", final=False)  # updated_at NOW
        commit(ledger, "pub")  # a final row is never touched
        assert ledger.abandon_stale("2026-12-03T00:00:00Z") == []  # not older than the cutoff
        assert ledger.abandon_stale("2026-12-05T00:00:00Z") == ["old"]
        row = ledger.row("old")
        assert (row["state"], row["final"]) == (ABANDONED, 1)
        assert row["reply_json"] == '{"id":"r"}'  # the record of what was last said stays
        assert ledger.row("pub")["state"] == "published"
        assert ledger.abandon_stale("2026-12-05T00:00:00Z") == []  # idempotent
        assert ledger.final_reply("old") is None  # a resend that still arrives re-runs the pipeline
        assert commit(ledger, "old") is True  # and its answer replaces the abandoned row
        assert ledger.row("old")["state"] == "published"
    finally:
        ledger.close()
