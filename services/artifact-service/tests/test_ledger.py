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
        "share_token_sha256", "head_seq",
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
    db.execute("ALTER TABLE location DROP COLUMN head_seq")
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
