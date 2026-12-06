"""DW-21, DW-40, DW-41: an existing location's identity comes from the ledger, never from the sender.

A share URL is token + name and an r2-video URL is token + name, whatever project sent the command, so
the location row remembers the project that first published it (slug, project name, artifact id) and
every later command at that location answers with it: a second project's republish is `duplicate` for
the same bytes and announces the same artifact id for new ones, and a delete from any project carries the
id of the fact it retires, so a consumer joins create to delete on one key.

Decision for DW-21 (map, not reject): the spine's AD-12 already makes a share and an r2-video one ordering
location, and video.py takes its slug from the current directory, so rejecting a second slug would break
"republish this URL from another directory" and the one-name-one-URL rule (OQ-3). Mapping needs no client
change and re-ids nothing already published.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from artifact_service import contract
from artifact_service.ledger import Ledger
from conftest import (
    assert_wire_valid,
    make_command,
    make_delete_command,
    make_video_command,
)

TOKEN = "0123456789abcdef" * 2  # the fixtures' fake share token
SHARE_NAME = "contract-probe-artifact-create"
VIDEO_NAME = "contract-probe-video"
V_TOKEN = "1" * 32

PAGE_A = {"index.html": "<p>from alpha</p>\n"}
PAGE_B = {"index.html": "<p>from beta, newer</p>\n"}


@pytest.fixture
def v(rig):
    return rig(video=True)


def share(slug, files=PAGE_A, at="2026-12-04T16:00:00Z", **kw):
    return make_command(files=files, share=True, token=TOKEN, slug=slug, requested_at=at, **kw)


def facts(r, type_):
    return [d for d in r.bus.fact_docs() if d["type"] == type_]


def create_replies(r):
    return [
        d for d in r.bus.reply_docs()
        if d["type"] == contract.COMMAND_TYPE and d["data"]["state"] != "accepted"
    ]


def delete_replies(r):
    return [d for d in r.bus.reply_docs() if d["type"] == contract.DELETE_TYPE]


def share_location():
    return contract.validate_command(share("alpha")).location


# ---------------------------------------------------------------- DW-21: one share URL, one id


def test_a_second_slug_republishing_the_same_share_bytes_is_a_duplicate_of_the_first(r):
    a, b = share("alpha"), share("beta", at="2026-12-04T16:05:00Z")
    va, vb = contract.validate_command(a), contract.validate_command(b)
    assert va.artifact_id != vb.artifact_id and va.dedupe_key != vb.idempotency_key  # the wire ids differ
    assert r.deliver(a)[0].state == "published"
    outcome, _ = r.deliver(b)
    assert outcome.state == "duplicate"
    (fact,) = facts(r, contract.FACT_TYPE)  # no second artifact is announced
    first, second = create_replies(r)
    assert first["data"]["artifact"]["artifact_id"] == second["data"]["artifact"]["artifact_id"] == va.artifact_id
    assert second["data"]["event_ids"] == [fact["id"]]
    assert second["data"]["idempotency_key"] == b["idempotency_key"]  # a reply answers the key it was sent
    assert second["ordering_key"] == "project:alpha"
    assert fact["data"]["project"]["slug"] == "alpha"
    assert r.ledger.row(b["command_id"])["artifact_id"] == va.artifact_id
    assert_wire_valid(r.bus)


def test_a_second_slug_publishing_new_share_bytes_announces_the_same_artifact_id(r):
    a, b = share("alpha"), share("beta", files=PAGE_B, at="2026-12-04T16:05:00Z")
    va = contract.validate_command(a)
    assert r.deliver(a)[0].state == "published"
    assert r.deliver(b)[0].state == "published"
    f1, f2 = facts(r, contract.FACT_TYPE)
    assert f1["data"]["artifact"]["artifact_id"] == f2["data"]["artifact"]["artifact_id"] == va.artifact_id
    assert f2["data"]["project"] == f1["data"]["project"]  # the project that owns the URL, not the sender
    assert f1["id"] != f2["id"]  # new bytes are a new event of the one artifact
    head = r.ledger.head(share_location())
    assert (head["slug"], head["artifact_id"]) == ("alpha", va.artifact_id)
    assert head["head_key"] == contract.validate_command(b).with_identity(*contract.head_identity(head)).dedupe_key
    # every ledger row of the location carries the head's id (parity joins on it)
    assert {r.ledger.row(c["command_id"])["artifact_id"] for c in (a, b)} == {va.artifact_id}
    assert_wire_valid(r.bus)


def test_a_late_resend_from_another_slug_is_superseded_under_the_locations_id(r):
    a, b = share("alpha", at="2026-12-04T12:00:00Z"), share("beta", files=PAGE_B, at="2026-12-04T11:00:00Z")
    assert r.deliver(a, seq=10)[0].state == "published"
    assert r.deliver(b, seq=11, headers={"Bb-Resend": "2"})[0].state == "superseded"
    reply = create_replies(r)[-1]
    assert reply["data"]["artifact"]["artifact_id"] == contract.validate_command(a).artifact_id
    assert_wire_valid(r.bus)


def test_a_deleted_share_is_free_again_so_the_next_slug_claims_it(r):
    a = share("alpha")
    assert r.deliver(a)[0].state == "published"
    assert r.deliver(make_delete_command(host="minio-share", slug="alpha", token=TOKEN))[0].state == "deleted"
    b = share("beta", at="2026-12-04T18:00:00Z")
    assert r.deliver(b)[0].state == "published"
    assert facts(r, contract.FACT_TYPE)[-1]["data"]["project"]["slug"] == "beta"
    head = r.ledger.head(share_location())
    assert (head["slug"], head["artifact_id"], head["deleted"]) == ("beta", contract.validate_command(b).artifact_id, 0)
    assert_wire_valid(r.bus)


def test_a_head_with_no_recoverable_identity_keeps_the_senders(r):
    """A location row written before the identity columns and not named by any fact: today's behaviour."""
    a, b = share("alpha"), share("beta", files=PAGE_B, at="2026-12-04T16:05:00Z")
    assert r.deliver(a)[0].state == "published"
    db = sqlite3.connect(r.db)
    db.execute("UPDATE location SET slug = NULL, project_name = NULL")
    db.commit()
    db.close()
    assert r.deliver(b)[0].state == "published"
    assert facts(r, contract.FACT_TYPE)[-1]["data"]["artifact"]["artifact_id"] == contract.validate_command(b).artifact_id
    assert_wire_valid(r.bus)


def test_the_same_slug_is_untouched_by_identity_resolution(r):
    a = share("alpha")
    view = contract.validate_command(a)
    assert view.dedupe_key == view.idempotency_key  # share: the head key formula is the wire key
    assert r.deliver(a)[0].state == "published"
    assert r.deliver(share("alpha", at="2026-12-04T16:30:00Z"))[0].state == "duplicate"
    head = r.ledger.head(view.location)
    assert contract.head_identity(head) == ("alpha", "alpha", view.artifact_id)


# ---------------------------------------------------------------- DW-41: a share delete from another project


def test_a_share_delete_from_another_project_retires_the_id_that_was_published(r):
    a = share("alpha")
    assert r.deliver(a)[0].state == "published"
    published = facts(r, contract.FACT_TYPE)[0]
    outcome, _ = r.deliver(make_delete_command(host="minio-share", slug="beta", token=TOKEN))
    assert outcome.state == "deleted"
    (gone,) = facts(r, contract.DELETED_TYPE)
    (reply,) = delete_replies(r)
    for doc in (gone, reply):
        assert doc["data"]["artifact"]["artifact_id"] == published["data"]["artifact"]["artifact_id"]
        assert doc["ordering_key"] == "project:alpha"
    assert gone["data"]["project"]["slug"] == "alpha"
    assert reply["data"]["artifact"]["share_token_sha256"] == published["data"]["artifact"]["share_token_sha256"]
    assert r.ledger.row(reply["data"]["command_id"])["artifact_id"] == published["data"]["artifact"]["artifact_id"]
    head = r.ledger.head(share_location())
    assert (head["deleted"], head["slug"], head["artifact_id"]) == (1, "alpha", published["data"]["artifact"]["artifact_id"])
    assert r.store.keys("minio-share") == []
    assert_wire_valid(r.bus)


def test_a_delete_of_an_already_deleted_share_from_another_project_is_absent_under_the_same_id(r):
    assert r.deliver(share("alpha"))[0].state == "published"
    assert r.deliver(make_delete_command(host="minio-share", slug="alpha", token=TOKEN))[0].state == "deleted"
    outcome, _ = r.deliver(make_delete_command(host="minio-share", slug="beta", token=TOKEN, requested_at="2026-12-04T19:00:00Z"))
    assert outcome.state == "absent"
    assert delete_replies(r)[-1]["data"]["artifact"]["artifact_id"] == contract.validate_command(share("alpha")).artifact_id
    assert len(facts(r, contract.DELETED_TYPE)) == 1
    assert_wire_valid(r.bus)


def test_a_delete_of_a_share_nothing_published_names_the_senders_own_id(r):
    outcome, _ = r.deliver(make_delete_command(host="minio-share", slug="beta", token=TOKEN))
    assert outcome.state == "absent"
    own = contract.validate_delete(make_delete_command(host="minio-share", slug="beta", token=TOKEN))
    assert delete_replies(r)[0]["data"]["artifact"]["artifact_id"] == own.artifact_id
    assert_wire_valid(r.bus)


def test_a_late_delete_resend_from_another_slug_is_superseded_under_the_locations_id(r):
    assert r.deliver(share("alpha", at="2026-12-04T12:00:00Z"), seq=10)[0].state == "published"
    late = make_delete_command(host="minio-share", slug="beta", token=TOKEN, requested_at="2026-12-04T11:00:00Z")
    assert r.deliver(late, seq=11, headers={"Bb-Resend": "2"})[0].state == "superseded"
    assert delete_replies(r)[0]["data"]["artifact"]["artifact_id"] == contract.validate_command(share("alpha")).artifact_id
    assert_wire_valid(r.bus)


@pytest.mark.parametrize("host", ["minio-projects", "minio-private"])
def test_a_slug_carrying_location_never_borrows_another_projects_identity(r, host):
    """The slug is in the location of these hosts, so another project's delete is a different location."""
    private = host == "minio-private"
    assert r.deliver(make_command(slug="alpha", private=private))[0].state == "published"
    outcome, _ = r.deliver(make_delete_command(host=host, slug="beta"))
    assert outcome.state == "absent"
    assert r.store.keys(host)  # alpha's objects stand
    own = contract.validate_delete(make_delete_command(host=host, slug="beta"))
    assert delete_replies(r)[0]["data"]["artifact"]["artifact_id"] == own.artifact_id


# ---------------------------------------------------------------- DW-40: r2-video, the same rule


def test_an_r2_video_delete_from_another_directory_retires_the_id_that_was_published(v):
    create = make_video_command(v, slug="alpha", token=V_TOKEN)
    assert v.deliver(create)[0].state == "published"
    published = facts(v, contract.FACT_TYPE)[0]
    outcome, _ = v.deliver(make_delete_command(host="r2-video", name=VIDEO_NAME, slug="beta"))
    assert outcome.state == "deleted"
    (gone,) = facts(v, contract.DELETED_TYPE)
    (reply,) = delete_replies(v)
    for doc in (gone, reply):
        assert doc["data"]["artifact"]["artifact_id"] == published["data"]["artifact"]["artifact_id"]
        assert doc["ordering_key"] == "project:alpha"
    assert gone["data"]["project"]["slug"] == "alpha"
    assert v.vsink.keys() == []
    assert_wire_valid(v.bus)


def test_a_second_directory_publishing_an_r2_video_name_announces_the_same_artifact_id(v):
    a = make_video_command(v, slug="alpha", token=V_TOKEN)
    b = make_video_command(v, slug="beta", token=V_TOKEN, requested_at="2026-12-04T16:20:00Z", title="From beta")
    assert v.deliver(a)[0].state == "published"
    assert v.deliver(b)[0].state == "published"
    ids = {d["data"]["artifact"]["artifact_id"] for d in facts(v, contract.FACT_TYPE)}
    assert ids == {contract.validate_command(a).artifact_id}
    accepted = [d for d in v.bus.reply_docs() if d["data"]["state"] == "accepted"]
    assert {d["data"]["artifact"]["artifact_id"] for d in accepted} <= ids | {contract.validate_command(a).artifact_id}
    assert accepted[-1]["data"]["artifact"]["artifact_id"] == contract.validate_command(a).artifact_id
    assert_wire_valid(v.bus)


def test_the_same_r2_video_bytes_from_another_directory_are_a_duplicate(v):
    a = make_video_command(v, slug="alpha", token=V_TOKEN)
    b = make_video_command(v, slug="beta", token=V_TOKEN, requested_at="2026-12-04T16:20:00Z")
    assert v.deliver(a)[0].state == "published"
    assert v.deliver(b)[0].state == "duplicate"
    assert len(facts(v, contract.FACT_TYPE)) == 1
    assert_wire_valid(v.bus)


# ---------------------------------------------------------------- parity and the vault sink see one id


def _load(name, path):
    """Load a hyphenated or sibling-service script as a module (registered first: dataclasses need it)."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    here = str(Path(path).parent)
    sys.path.insert(0, here)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(here)
    return module


BLOODBANK = Path(__file__).resolve().parents[3]


def test_parity_reads_one_id_per_location_after_a_cross_slug_publish_and_delete(r):
    """ops/live/artifact-parity.py joins `location.artifact_id` to `ledger.artifact_id` (a location whose
    id has no ledger row is a `direct_write`); a cross-slug republish and delete must keep both sides equal."""
    ap = _load("artifact_parity_identity", BLOODBANK / "ops/live/artifact-parity.py")
    assert r.deliver(share("alpha"))[0].state == "published"
    assert r.deliver(share("beta", files=PAGE_B, at="2026-12-04T16:05:00Z"))[0].state == "published"
    assert r.deliver(make_delete_command(host="minio-share", slug="gamma", token=TOKEN))[0].state == "deleted"
    locations, newest = ap.read_service_locations(ap.Sources(), r.db)
    ((location_id, deleted),) = locations.values()
    assert deleted is True
    assert set(newest) == {location_id}  # every ledger row names the location's id, so none is orphaned
    db = sqlite3.connect(r.db)
    assert {row[0] for row in db.execute("select artifact_id from ledger")} == {location_id}
    db.close()


def test_the_vault_projector_keeps_one_note_for_one_share_url_across_slugs(r, tmp_path):
    projector = _load("artifact_vault_projector_main", BLOODBANK / "services/artifact-vault-projector/main.py")
    assert r.deliver(share("alpha"))[0].state == "published"
    assert r.deliver(share("beta", files=PAGE_B, at="2026-12-04T16:05:00Z"))[0].state == "published"
    published = facts(r, contract.FACT_TYPE)
    assert len({f["data"]["artifact"]["artifact_id"] for f in published}) == 1
    vault = tmp_path / "vault"
    (vault / "Projects" / "Alpha").mkdir(parents=True)
    writer = projector.VaultWriter(vault, {"alpha": "Projects/Alpha"})
    state = projector.ProjectorState(tmp_path / "state.sqlite3")
    try:
        sink = projector.Projector(
            state=state, writer=writer, store_root=tmp_path / "store", tz="America/New_York",
            fetcher=None, projects_base_url="https://s3.delo.sh/projects",
        )
        results = [sink.handle(json.loads(json.dumps(f)))["kind"] for f in published]
        assert results[0] == "projected" and all(k in ("projected", "duplicate") for k in results)
        notes = sorted(p.name for p in vault.rglob("*.md"))
        assert notes == [f"{SHARE_NAME}.md"]  # one note, in the owning project's folder
        assert list(vault.rglob("*.md"))[0].parent.parent.name == "Alpha"
        rows = {row["artifact_id"] if "artifact_id" in row.keys() else None for row in state._db.execute("SELECT * FROM projections")}
        assert len(rows) <= 1
    finally:
        state.close()


# ---------------------------------------------------------------- DW-22: a terminal fate for an orphan


def _failed_orphan(r):
    """A command whose staged blob was never kept: retryable `failed`, nothing the service can rescue."""
    files = {"index.html": "<p>x</p>\n", "blob.bin": b"B" * 4096}
    env = make_command(files=files, refs={"blob.bin"})
    outcome, _ = r.deliver(env)
    assert (outcome.state, outcome.code) == ("failed", "staged_blob_missing")
    assert r.ledger.row(env["command_id"])["final"] == 0
    return env, files


def _later(r, days):
    from dataclasses import replace
    from datetime import timedelta

    ports = r.pipeline.ports
    r.pipeline.ports = replace(ports, clock=lambda: ports.clock() + timedelta(days=days))


def test_a_failed_orphan_is_swept_to_abandoned_after_the_rescue_window(r):
    env, _ = _failed_orphan(r)
    assert r.pipeline.sweep_orphans() == []  # fresh: a client may still resend it
    _later(r, 13)
    assert r.pipeline.sweep_orphans() == []
    _later(r, 2)
    assert r.pipeline.sweep_orphans() == [env["command_id"]]
    row = r.ledger.row(env["command_id"])
    assert (row["state"], row["final"]) == ("abandoned", 1)
    assert json.loads(row["reply_json"])["data"]["error"]["code"] == "staged_blob_missing"
    assert r.pipeline.sweep_orphans() == []
    assert r.ledger.counts()["ledger"] == {"abandoned": 1}


def test_a_resend_of_an_abandoned_command_still_runs_and_publishes(r):
    env, files = _failed_orphan(r)
    _later(r, 15)
    r.pipeline.sweep_orphans()
    r.stage(files, {"blob.bin"})
    outcome, _ = r.deliver(env, n=2)
    assert outcome.state == "published"
    assert r.ledger.row(env["command_id"])["state"] == "published"


def test_the_sweep_leaves_final_rows_and_other_non_final_states_alone(r):
    assert r.deliver(make_command())[0].state == "published"
    env, _ = _failed_orphan(r)
    _later(r, 30)
    assert r.pipeline.sweep_orphans() == [env["command_id"]]
    assert sorted(r.states())[-1] in ("published", "failed")
    assert r.ledger.counts()["ledger"] == {"abandoned": 1, "published": 1}
