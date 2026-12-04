"""The CLI: run needs the fake flag, --status/--dead-letters read the db read-only."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from artifact_service import ledger as ledger_mod
from artifact_service.__main__ import _log_level, main
from artifact_service.runtime import Settings
from artifact_service.pipeline import MAX_DELIVER
from conftest import ROOT, FakeDelivery, Rig, make_command


def seeded(tmp_path):
    r = Rig(tmp_path)
    r.deliver(make_command(name="status-a"))
    r.deliver(make_command(name="status-b"))
    r.deliver(make_command(name="status-b"))  # new command, same content: duplicate
    r.store.fail_put = OSError("down")
    r.deliver(make_command(name="status-dead"), n=MAX_DELIVER)
    r.ledger.close()
    return r.db


def test_status_counts_a_seeded_db(tmp_path, capsys):
    db = seeded(tmp_path)
    assert main(["--status", "--state", str(db)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["exists"] is True
    assert out["ledger"]["published"] == 2
    assert out["ledger"]["duplicate"] == 1
    assert out["ledger"]["failed"] == 1
    assert out["dead_letters"] == 1
    assert out["outbox_pending"] == 0 and out["outbox_published"] == 2
    assert out["locations"] == 2


def test_dead_letters_prints_rows_without_bytes(tmp_path, capsys):
    db = seeded(tmp_path)
    assert main(["--dead-letters", "--state", str(db)]) == 0
    out = json.loads(capsys.readouterr().out)
    (row,) = out["dead_letter_rows"]
    assert row["error_code"] == "retries_exhausted" and row["deliveries"] == MAX_DELIVER
    assert set(row) == {
        "id", "command_id", "idempotency_key", "artifact_id", "error_code", "error", "deliveries", "created_at",
    }


def test_status_opens_the_db_read_only(tmp_path):
    db = seeded(tmp_path)
    before = db.read_bytes()
    assert ledger_mod.read_snapshot(db)["dead_letters"] == 1
    assert db.read_bytes() == before
    ro = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("DELETE FROM ledger")
    ro.close()


def test_missing_db_reports_exists_false_and_creates_nothing(tmp_path, capsys):
    missing = tmp_path / "nope" / "state.sqlite3"
    for flag in ("--status", "--dead-letters"):
        assert main([flag, "--state", str(missing)]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["exists"] is False
    assert not missing.parent.exists()


def test_fake_storage_status_uses_its_own_sqlite(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["--status", "--fake-storage"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["path"].endswith("artifact-service/fake-storage.sqlite3")
    assert main(["--status"]) == 0
    assert json.loads(capsys.readouterr().out)["path"].endswith("artifact-service/state.sqlite3")


def test_run_without_the_fake_flag_exits_2_and_never_imports_nats(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "ARTIFACT_SERVICE_FAKE_STORAGE"}
    env["HOME"] = str(tmp_path)
    code = (
        "import sys; sys.argv=['artifact_service','run']; "
        "from artifact_service.__main__ import main; rc=main(); "
        "assert 'nats' not in sys.modules and 'boto3' not in sys.modules; sys.exit(rc)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 2
    assert "real storage arrives in story 1.4" in proc.stderr
    assert not (tmp_path / ".local").exists()  # nothing was created: no ledger, no connect


def test_no_command_prints_usage_and_exits_2(capsys):
    assert main([]) == 2


@pytest.mark.parametrize("flag", ["--status", "--dead-letters"])
def test_run_cannot_be_combined_with_a_report_flag(flag, tmp_path):
    with pytest.raises(SystemExit) as info:
        main(["run", flag, "--state", str(tmp_path / "s.sqlite3")])
    assert info.value.code == 2


def test_unknown_log_level_falls_back_to_info(monkeypatch):
    import logging

    assert _log_level("verbose") == logging.INFO
    assert _log_level("debug") == logging.DEBUG
    assert _log_level(" warning ") == logging.WARNING
    monkeypatch.setenv("LOG_LEVEL", "verbose")
    assert _log_level() == logging.INFO


def test_from_env_fake_flag_is_case_insensitive_and_picks_the_fake_sqlite(tmp_path):
    for value in ("TRUE", "On", " yes ", "1"):
        settings = Settings.from_env({"ARTIFACT_SERVICE_FAKE_STORAGE": value})
        assert settings.fake_storage is True
        assert settings.resolved_state_path().name == "fake-storage.sqlite3"
    for value in ("", "0", "no", "off"):
        assert Settings.from_env({"ARTIFACT_SERVICE_FAKE_STORAGE": value}).fake_storage is False


def test_from_env_textfile_honours_the_injected_env_not_os_environ(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTIFACT_SERVICE_TEXTFILE", str(tmp_path / "from-os.prom"))
    settings = Settings.from_env({"ARTIFACT_SERVICE_TEXTFILE": str(tmp_path / "injected.prom")})
    assert settings.textfile == tmp_path / "injected.prom"
    assert Settings.from_env({}).textfile.name == "artifact-service.prom"
    assert Settings.from_env({}).textfile != tmp_path / "from-os.prom"
