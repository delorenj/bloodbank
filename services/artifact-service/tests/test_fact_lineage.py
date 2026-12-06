"""DW-2: every fact the service publishes names the command that caused it (docs/event-naming.md 11.4).

One envelope cannot see its command, so the validator cannot check this; these tests do, for every
fact kind the service emits (published on each host, video and gallery, and deleted on each host).
Each command carries a correlationid distinct from its command_id and a non-fixture machine and
agent (``with_distinct_lineage``), so a fact that takes any lineage field from the wrong place fails.
"""
from __future__ import annotations

import pytest

from artifact_service import contract
from conftest import (
    assert_fact_lineage,
    assert_wire_valid,
    make_command,
    make_delete_command,
    make_gallery_command,
    make_video_command,
    with_distinct_lineage,
)


def facts_of(r, kind: str) -> list[dict]:
    return [d for d in r.bus.fact_docs() if d["type"] == kind]


def test_the_lineage_probe_differs_from_the_fixture_on_every_field():
    plain, probe = make_command(), with_distinct_lineage(make_command())
    assert plain["correlationid"] == plain["command_id"]  # the builders' default: a too-weak probe
    assert probe["correlationid"] != probe["command_id"]
    for field in ("machine", "agent"):
        assert probe["data"]["origin"][field] != plain["data"]["origin"][field]
    assert probe["idempotency_key"] == plain["idempotency_key"]  # origin is no part of the key


@pytest.mark.parametrize("host", ["minio-projects", "minio-share", "minio-private"])
def test_a_published_fact_carries_its_commands_lineage(r, host):
    env = with_distinct_lineage(make_command(share=host == "minio-share", private=host == "minio-private"))
    assert r.deliver(env)[0].state == "published"
    (fact,) = facts_of(r, contract.FACT_TYPE)
    assert fact["data"]["artifact"]["host"] == host
    assert_fact_lineage(fact, env)
    assert_wire_valid(r.bus)


def test_a_video_fact_carries_its_commands_lineage(rig):
    v = rig(video=True)
    env = with_distinct_lineage(make_video_command(v))
    assert v.deliver(env)[0].state == "published"
    (fact,) = facts_of(v, contract.FACT_TYPE)
    assert fact["data"]["artifact"]["host"] == "r2-video"
    assert_fact_lineage(fact, env)
    assert_wire_valid(v.bus)


def test_a_gallery_fact_carries_its_commands_lineage(rig):
    g = rig(video=True)
    g.runner.content_keyed = True
    env = with_distinct_lineage(make_gallery_command(g))
    assert g.deliver(env)[0].state == "published"
    (fact,) = facts_of(g, contract.FACT_TYPE)
    assert fact["data"]["artifact"]["kind"] == "gallery"
    assert_fact_lineage(fact, env)
    assert_wire_valid(g.bus)


@pytest.mark.parametrize("host", ["minio-projects", "minio-share", "minio-private"])
def test_a_deleted_fact_carries_the_delete_commands_lineage_not_the_creates(r, host):
    create = with_distinct_lineage(make_command(share=host == "minio-share", private=host == "minio-private"))
    assert r.deliver(create)[0].state == "published"
    env = with_distinct_lineage(make_delete_command(host=host))
    env["data"]["origin"]["machine"] = "delete-probe-host"  # differs from the create's too
    assert r.deliver(env)[0].state == "deleted"
    (fact,) = facts_of(r, contract.DELETED_TYPE)
    assert fact["correlationid"] != create["correlationid"]
    assert_fact_lineage(fact, env)
    assert_wire_valid(r.bus)


def test_a_video_deleted_fact_carries_its_commands_lineage(rig):
    v = rig(video=True)
    assert v.deliver(with_distinct_lineage(make_video_command(v)))[0].state == "published"
    env = with_distinct_lineage(make_delete_command(host="r2-video", name="contract-probe-video"))
    assert v.deliver(env)[0].state == "deleted"
    (fact,) = facts_of(v, contract.DELETED_TYPE)
    assert_fact_lineage(fact, env)
    assert_wire_valid(v.bus)
