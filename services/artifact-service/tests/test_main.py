"""The CLI: run needs S3 credentials (or the fake flag); --status/--dead-letters read the db read-only."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from artifact_service import ledger as ledger_mod
from artifact_service.__main__ import VideoPorts, _log_level, build_video_ports, main
from artifact_service.runtime import Settings
from artifact_service.pipeline import MAX_DELIVER
from artifact_service.adapters import r2_store, s3_store
from artifact_service.adapters.https_verify import HttpsVerifier
from artifact_service.adapters.s3_store import RoutingVerifier, S3Staging, S3Store, S3Verifier
from artifact_service.fake_storage import MemoryStore, MemoryVerifier
from artifact_service.hubs import HUB_TOKEN_ENV, StoreHubs
from artifact_service.policy import ContentPolicy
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


def test_run_without_credentials_exits_2_names_the_env_vars_and_creates_nothing(tmp_path):
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"ARTIFACT_SERVICE_FAKE_STORAGE", "ARTIFACT_SERVICE_S3_ACCESS_KEY", "ARTIFACT_SERVICE_S3_SECRET_KEY"}
    }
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
    assert "ARTIFACT_SERVICE_S3_ACCESS_KEY" in proc.stderr and "ARTIFACT_SERVICE_S3_SECRET_KEY" in proc.stderr
    assert not (tmp_path / ".local").exists()  # nothing was created: no ledger, no connect


def test_run_with_half_the_credentials_still_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ARTIFACT_SERVICE_FAKE_STORAGE", raising=False)
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_ACCESS_KEY", "only-the-access-key")
    monkeypatch.delenv("ARTIFACT_SERVICE_S3_SECRET_KEY", raising=False)
    assert main(["run"]) == 2
    err = capsys.readouterr().err
    assert "only-the-access-key" not in err and "ARTIFACT_SERVICE_S3_SECRET_KEY" in err
    assert not (tmp_path / ".local").exists()


def test_s3_endpoint_setting_defaults_and_reads_the_env():
    assert Settings.from_env({}).s3_endpoint == "https://s3.delo.sh"
    assert Settings.from_env({"ARTIFACT_SERVICE_S3_ENDPOINT": "https://x.example"}).s3_endpoint == "https://x.example"
    assert not any("key" in f.lower() or "secret" in f.lower() for f in Settings.__dataclass_fields__)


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


# ---------------------------------------------------------------- the wiring of `run`

VIDEO_ENV = (
    r2_store.R2_ACCESS_KEY_ENV,
    r2_store.R2_SECRET_KEY_ENV,
    r2_store.R2_ENDPOINT_ENV,
    r2_store.CF_PURGE_TOKEN_ENV,
    r2_store.CF_ZONE_ID_ENV,
)
VIDEO_VALUES = dict(zip(VIDEO_ENV, ("r2-ak", "r2-sk", "https://acct.r2.example", "cf-token", "cf-zone")))

ENV_OP = ROOT.parents[1] / "ops" / "systemd" / "artifact-service" / "artifact-service.env.op"


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """`run` with make_client and the nats Runtime replaced: records what `_run` wires together."""
    import types

    seen: dict = {"make_client": []}
    sentinel = object()

    def fake_make_client(env, endpoint=None):
        seen["make_client"].append({"env": dict(env), "endpoint": endpoint})
        return sentinel

    class FakeRuntime:
        def __init__(self, settings, ledger, store, verifier, policy, hubs=None, staging=None, **video):
            seen["runtime"] = types.SimpleNamespace(
                settings=settings, store=store, verifier=verifier, policy=policy, hubs=hubs, staging=staging,
                video=video,
            )

        async def run(self):
            return 0

    module = types.ModuleType("artifact_service.adapters.nats_bus")
    module.Runtime = FakeRuntime
    monkeypatch.setitem(sys.modules, "artifact_service.adapters.nats_bus", module)
    monkeypatch.setattr(s3_store, "make_client", fake_make_client)
    monkeypatch.setenv("ARTIFACT_SERVICE_STATE", str(tmp_path / "state.sqlite3"))
    monkeypatch.delenv("ARTIFACT_SERVICE_FAKE_STORAGE", raising=False)
    monkeypatch.delenv(HUB_TOKEN_ENV, raising=False)
    for name in VIDEO_ENV:
        monkeypatch.delenv(name, raising=False)
    seen["client"] = sentinel
    return seen


def test_run_with_credentials_wires_s3_store_and_https_verifier(wired, monkeypatch):
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_SECRET_KEY", "sk")
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_ENDPOINT", "https://minio.example")
    monkeypatch.setenv("ARTIFACT_SERVICE_PUBLIC_BASE", "https://public.example")
    monkeypatch.setenv(HUB_TOKEN_ENV, HUB_TOKEN)
    assert main(["run"]) == 0
    (call,) = wired["make_client"]
    assert call["endpoint"] == "https://minio.example"
    assert call["env"]["ARTIFACT_SERVICE_S3_ACCESS_KEY"] == "ak"
    runtime = wired["runtime"]
    assert isinstance(runtime.store, S3Store) and runtime.store._client is wired["client"]
    assert isinstance(runtime.verifier, RoutingVerifier)
    assert isinstance(runtime.verifier._public, HttpsVerifier)
    assert runtime.verifier._public._base == "https://public.example"
    # minio-private has no anonymous read: its verifier is the authenticated one, on the same client
    assert isinstance(runtime.verifier._private, S3Verifier)
    assert runtime.verifier._private._client is wired["client"]
    assert isinstance(runtime.policy, ContentPolicy)
    assert isinstance(runtime.staging, S3Staging) and runtime.staging._client is wired["client"]
    assert runtime.staging.bucket == "artifact-staging"
    assert isinstance(runtime.hubs, StoreHubs) and runtime.hubs._store is runtime.store
    assert runtime.hubs._base == "https://public.example"
    assert runtime.settings.s3_endpoint == "https://minio.example"
    assert HUB_TOKEN not in repr(runtime.settings) and HUB_TOKEN not in repr(runtime.hubs)


def test_run_with_the_fake_flag_wires_memory_storage_and_never_builds_a_client(wired):
    assert main(["run", "--fake-storage"]) == 0
    assert wired["make_client"] == []
    runtime = wired["runtime"]
    assert isinstance(runtime.store, MemoryStore)
    assert isinstance(runtime.verifier, MemoryVerifier) and runtime.verifier._store is runtime.store
    assert isinstance(runtime.policy, ContentPolicy)
    assert runtime.hubs is None  # fake storage without a hub token: no hubs
    assert runtime.staging is None  # refs stay staging_unavailable under the fake


def test_run_with_the_fake_flag_and_a_hub_token_wires_hubs_over_the_memory_store(wired, monkeypatch):
    monkeypatch.setenv(HUB_TOKEN_ENV, HUB_TOKEN)
    assert main(["run", "--fake-storage"]) == 0
    runtime = wired["runtime"]
    assert isinstance(runtime.hubs, StoreHubs) and runtime.hubs._store is runtime.store


@pytest.mark.parametrize("bad", ["", "   ", "short", "ZZZZZZZZZZZZZZZZ", "ABCDEF0123456789", "0123456789abcdef" * 5])
def test_real_storage_with_a_missing_or_malformed_hub_token_exits_2_before_nats(wired, monkeypatch, capsys, bad):
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_SECRET_KEY", "sk")
    monkeypatch.setenv(HUB_TOKEN_ENV, bad)
    assert main(["run"]) == 2
    err = capsys.readouterr().err
    assert HUB_TOKEN_ENV in err and (bad.strip() == "" or bad not in err)
    assert "runtime" not in wired  # the Runtime (the nats import) was never built
    assert not (Path(os.environ["ARTIFACT_SERVICE_STATE"])).exists()  # no ledger


def test_a_malformed_hub_token_is_refused_even_with_the_fake_flag(wired, monkeypatch, capsys):
    monkeypatch.setenv(HUB_TOKEN_ENV, "not-hex-at-all-!!")
    assert main(["run", "--fake-storage"]) == 2
    assert "not-hex-at-all" not in capsys.readouterr().err
    assert "runtime" not in wired


def test_run_without_a_hub_token_exits_2_names_the_env_var_and_creates_nothing(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in {"ARTIFACT_SERVICE_FAKE_STORAGE", HUB_TOKEN_ENV}}
    env.update(HOME=str(tmp_path), ARTIFACT_SERVICE_S3_ACCESS_KEY="ak", ARTIFACT_SERVICE_S3_SECRET_KEY="sk")
    code = (
        "import sys, types; sys.argv=['artifact_service','run']; "
        "from artifact_service.adapters import s3_store; s3_store.make_client = lambda env, endpoint=None: object(); "
        "from artifact_service.__main__ import main; rc=main(); "
        "assert 'nats' not in sys.modules and 'boto3' not in sys.modules; sys.exit(rc)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 2
    assert HUB_TOKEN_ENV in proc.stderr
    assert not (tmp_path / ".local").exists()  # no ledger, no connect


def test_run_installs_the_log_scrub_and_clamps_third_party_loggers(wired, monkeypatch):
    import logging

    monkeypatch.setenv("ARTIFACT_SERVICE_S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_SECRET_KEY", "super-secret-key-value")
    monkeypatch.setenv(HUB_TOKEN_ENV, HUB_TOKEN)
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    assert main(["run"]) == 0
    from artifact_service.logscrub import RedactingFilter

    assert any(
        isinstance(f, RedactingFilter) for h in logging.getLogger().handlers for f in h.filters
    )
    for name in ("botocore", "boto3", "urllib3", "s3transfer", "nats"):
        assert logging.getLogger(name).level == logging.WARNING


HUB_TOKEN = "0123456789abcdef" * 2  # a dummy, built so no literal looks like a credential


def test_env_file_carries_the_env_names_the_code_reads():
    values = {}
    for line in ENV_OP.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    assert values[s3_store.ACCESS_KEY_ENV].startswith("op://DeLoSecrets/")
    assert values[s3_store.SECRET_KEY_ENV].startswith("op://DeLoSecrets/")
    assert values[s3_store.ENDPOINT_ENV]
    assert values[HUB_TOKEN_ENV] == "op://DeLoSecrets/osv2ikrkqowlquv6vkyn3xx6au/credential"
    # Story 5.4 (DW-32): the service's OWN item (R2 writer token + Cache Purge token), never the shared item
    # legacy video.py writes with (yd5q...) nor the read-only agent item.
    for name in VIDEO_ENV:
        assert values[name].startswith("op://DeLoSecrets/he4o3os42dxug2wms35uz1cwrc/")
        assert "yd5qvshbstx2kfn2gualwm2jwa" not in values[name]
        assert "3ntydxz0btynchuy8d55vcjovi" not in values[name]
    assert values[r2_store.R2_ACCESS_KEY_ENV].endswith("/access_key_id")
    assert values[r2_store.R2_SECRET_KEY_ENV].endswith("/secret_access_key")
    assert values[r2_store.R2_ENDPOINT_ENV].endswith("/endpoint")
    assert values[r2_store.CF_PURGE_TOKEN_ENV].endswith("/purge_token")
    assert values[r2_store.CF_ZONE_ID_ENV].endswith("/zone_id")
    assert values["ARTIFACT_SERVICE_VIDEO_BASE"] == "https://v.delo.sh"


# ---------------------------------------------------------------- video wiring (story 3.3)


def _video_settings(tmp_path, **kw):
    return Settings.from_env({"ARTIFACT_SERVICE_STATE": str(tmp_path / "s.sqlite3"), **kw})


def test_video_settings_read_the_env_with_defaults(tmp_path):
    base = Settings.from_env({"ARTIFACT_SERVICE_STATE": str(tmp_path / "s.sqlite3")})
    assert base.video_base == "https://v.delo.sh"
    assert base.resolved_video_work_root() == tmp_path / "video-work"
    custom = Settings.from_env(
        {"ARTIFACT_SERVICE_VIDEO_BASE": "https://v.example", "ARTIFACT_SERVICE_VIDEO_WORK": str(tmp_path / "w")}
    )
    assert custom.video_base == "https://v.example" and custom.resolved_video_work_root() == tmp_path / "w"


def test_all_five_values_wire_the_four_video_ports(tmp_path):
    from artifact_service.adapters.https_verify import HttpsVideoCheck
    from artifact_service.adapters.r2_store import CloudflarePurge, R2VideoSink
    from artifact_service.video import VideoEncoder

    client = object()
    seen = []
    ports = build_video_ports(_video_settings(tmp_path), VIDEO_VALUES, client_factory=lambda env: (seen.append(dict(env)), client)[1])
    assert isinstance(ports, VideoPorts)
    assert isinstance(ports.video, R2VideoSink) and ports.video._client is client and ports.video.bucket == "video"
    assert isinstance(ports.encoder, VideoEncoder)
    assert isinstance(ports.purger, CloudflarePurge)
    assert isinstance(ports.video_check, HttpsVideoCheck)
    assert seen == [VIDEO_VALUES]


@pytest.mark.parametrize("missing", VIDEO_ENV)
def test_any_missing_value_leaves_video_unwired_without_exiting(tmp_path, caplog, missing):
    env = {k: v for k, v in VIDEO_VALUES.items() if k != missing}
    with caplog.at_level("INFO", logger="artifact_service"):
        assert build_video_ports(_video_settings(tmp_path), env, client_factory=lambda e: object() if all(
            e.get(n) for n in VIDEO_ENV[:3]) else r2_store.make_r2_client(e)) is None
    assert "video=off" in caplog.text
    assert "r2-sk" not in caplog.text and "cf-token" not in caplog.text


def test_nothing_configured_is_one_info_line(tmp_path, caplog):
    with caplog.at_level("INFO", logger="artifact_service"):
        assert build_video_ports(_video_settings(tmp_path), {}) is None
    (rec,) = [r for r in caplog.records if "video=off" in r.getMessage()]
    assert rec.levelname == "INFO"


def test_a_partial_set_is_an_error_log_not_an_exit(tmp_path, caplog):
    for env in ({k: v for k, v in VIDEO_VALUES.items() if k != r2_store.R2_SECRET_KEY_ENV},
                {k: v for k, v in VIDEO_VALUES.items() if k != r2_store.CF_ZONE_ID_ENV}):
        caplog.clear()
        with caplog.at_level("INFO", logger="artifact_service"):
            assert build_video_ports(_video_settings(tmp_path), env) is None
        assert any(r.levelname == "ERROR" and "video=off" in r.getMessage() for r in caplog.records)


def test_fake_storage_never_wires_video(tmp_path):
    settings = Settings.from_env({"ARTIFACT_SERVICE_FAKE_STORAGE": "1", "ARTIFACT_SERVICE_STATE": str(tmp_path / "s")})
    assert build_video_ports(settings, VIDEO_VALUES, client_factory=lambda e: object()) is None


def test_run_with_the_five_values_passes_the_video_ports_to_the_runtime(wired, monkeypatch):
    from artifact_service.adapters.r2_store import CloudflarePurge, R2VideoSink

    monkeypatch.setenv("ARTIFACT_SERVICE_S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_SECRET_KEY", "sk")
    monkeypatch.setenv(HUB_TOKEN_ENV, HUB_TOKEN)
    for name, value in VIDEO_VALUES.items():
        monkeypatch.setenv(name, value)
    made = object()
    monkeypatch.setattr(r2_store, "make_r2_client", lambda env: made)
    assert main(["run"]) == 0
    video = wired["runtime"].video
    assert set(video) == {"video", "encoder", "purger", "video_check"}
    assert isinstance(video["video"], R2VideoSink) and video["video"]._client is made
    assert isinstance(video["purger"], CloudflarePurge)


def test_run_without_video_values_passes_no_video_ports(wired, monkeypatch):
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_SECRET_KEY", "sk")
    monkeypatch.setenv(HUB_TOKEN_ENV, HUB_TOKEN)
    assert main(["run"]) == 0
    assert wired["runtime"].video == {}


def test_run_with_a_partial_video_set_still_serves_page_and_file(wired, monkeypatch, capsys):
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("ARTIFACT_SERVICE_S3_SECRET_KEY", "sk")
    monkeypatch.setenv(HUB_TOKEN_ENV, HUB_TOKEN)
    monkeypatch.setenv(r2_store.R2_ACCESS_KEY_ENV, "only-this")
    assert main(["run"]) == 0
    assert wired["runtime"].video == {}
    assert "only-this" not in capsys.readouterr().err
