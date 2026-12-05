"""bloodbank.project.artifact.delete (command + reply) and .deleted (fact): the one door for
deleting an artifact (I-16, story 5.3).

Command and reply share one type and one schema file (AD-3); the fact has its own. Every
envelope must pass both gates every producer answers to: the stdlib contract
(core.validate.assert_contract, which owns the cross-field invariants and mirrors the schema's
shapes) and the JSON Schema (validate_envelope). The positive fixtures live in
fixtures/project.artifact.delete.*.json and fixtures/project.artifact.deleted.*.json; the negatives
mutate them one field at a time. Whatever the schema refuses for these shapes, the stdlib gate must
refuse too.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import validate  # noqa: E402
from core.validate import (  # noqa: E402
    ALLOWED_ENTITIES,
    COMMAND_ACTIONS,
    EVENT_ACTIONS,
    PROJECT_ARTIFACT_DELETE_MAX_BYTES,
    ContractViolation,
    assert_contract,
    project_artifact_delete_idempotency_key,
    project_artifact_location,
    validate_envelope,
)

DELETE = "bloodbank.project.artifact.delete"
DELETED = "bloodbank.project.artifact.deleted"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
STATES = ("deleted", "absent", "superseded", "rejected", "failed")
NS = validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"project.artifact.{name}.json").read_text())


def cmd(host: str = "projects") -> dict:
    return load(f"delete.command.{host}")


def reply(state: str = "deleted") -> dict:
    return load(f"delete.reply.{state}")


def fact(which: str = "projects") -> dict:
    return load(f"deleted.{which}")


def rebind(env: dict) -> dict:
    """Recompute the idempotency_key of a command after a mutation of its data."""
    try:
        env["idempotency_key"] = project_artifact_delete_idempotency_key(env["data"])
    except (KeyError, TypeError, AttributeError):
        pass  # a mutation that broke the payload on purpose keeps the old derived value
    return env


def location_id(host: str, slug: str, url_date, name: str, token_sha=None) -> str:
    return str(uuid.uuid5(NS, project_artifact_location(host, slug, url_date, name, token_sha)))


class Gates(unittest.TestCase):
    type_ = DELETE

    def ok(self, env: dict) -> None:
        assert_contract(env)
        validate_envelope(env)

    def contract_fails(self, env: dict, needle: str) -> None:
        with self.assertRaises(ContractViolation) as cm:
            assert_contract(env)
        self.assertIn(needle, str(cm.exception))

    def schema_errors(self, env: dict) -> list:
        from jsonschema import Draft202012Validator

        validator = Draft202012Validator(
            validate.load_schema_for(self.type_),
            registry=validate._build_registry(),
            format_checker=validate._draft202012_format_checker(Draft202012Validator),
        )
        return list(validator.iter_errors(env))

    def schema_fails(self, env: dict) -> None:
        self.assertTrue(self.schema_errors(env), "JSON Schema accepted an envelope it must refuse")

    def both_fail(self, env: dict, needle: str | None = None) -> None:
        """Refused by the stdlib contract AND by the JSON Schema."""
        if needle is None:
            with self.assertRaises(ContractViolation):
                assert_contract(env)
        else:
            self.contract_fails(env, needle)
        self.schema_fails(env)


class Allowlists(Gates):
    def test_delete_is_a_command_action_and_deleted_an_event_action(self):
        self.assertIn("artifact", ALLOWED_ENTITIES)
        self.assertIn("delete", COMMAND_ACTIONS)
        self.assertIn("deleted", EVENT_ACTIONS)
        self.assertNotIn("delete", EVENT_ACTIONS)  # the tense pair: no imperative on a fact
        self.assertNotIn("deleted", COMMAND_ACTIONS)  # and no past tense on a command

    def test_schema_files_resolve_by_type(self):
        self.assertEqual(validate._schema_path_for(DELETE).name, "artifact.delete.json")
        self.assertEqual(validate._schema_path_for(DELETED).name, "artifact.deleted.json")
        self.assertTrue(validate._schema_path_for(DELETE).is_file())
        self.assertTrue(validate._schema_path_for(DELETED).is_file())

    def test_subjects_follow_the_kind(self):
        self.assertEqual(validate.subject_for(DELETE, "command"), "bloodbank.cmd.project.artifact.delete")
        self.assertEqual(validate.subject_for(DELETE, "reply"), "bloodbank.rpy.project.artifact.delete")
        self.assertEqual(validate.subject_for(DELETED, "event"), "bloodbank.evt.project.artifact.deleted")

    def test_an_imperative_fact_and_a_past_tense_command_are_refused(self):
        wrong_event = fact()
        wrong_event["type"] = DELETE
        wrong_event["subject"] = "bloodbank.evt.project.artifact.delete"
        with self.assertRaises(ContractViolation):
            assert_contract(wrong_event)
        wrong_command = cmd()
        wrong_command["type"] = DELETED
        wrong_command["subject"] = "bloodbank.cmd.project.artifact.deleted"
        with self.assertRaises(ContractViolation):
            assert_contract(wrong_command)


class PositiveFixtures(Gates):
    def test_every_command_fixture_passes_both_gates(self):
        for host in ("projects", "share", "private", "video"):
            with self.subTest(host):
                env = cmd(host)
                self.assertEqual(env["kind"], "command")
                self.assertEqual(env["subject"], "bloodbank.cmd.project.artifact.delete")
                self.assertEqual(env["delivery"], "single_consumer")
                self.assertEqual(env["id"], env["command_id"])
                self.assertEqual(env["ordering_key"], "project:bloodbank")
                self.ok(env)

    def test_the_command_key_is_the_documented_formula(self):
        env = cmd("projects")
        art = env["data"]["artifact"]
        location = f"minio-projects|bloodbank|{art['url_date']}|{art['name']}"
        expected = uuid.uuid5(NS, f"{location}|delete|{env['data']['origin']['requested_at']}")
        self.assertEqual(env["idempotency_key"], str(expected))
        self.assertEqual(env["idempotency_key"], project_artifact_delete_idempotency_key(env["data"]))

    def test_the_share_key_covers_the_token_hash_not_the_token(self):
        env = cmd("share")
        art = env["data"]["artifact"]
        token_sha = hashlib.sha256(art["share_token"].encode()).hexdigest()
        expected = uuid.uuid5(
            NS, f"minio-share|bloodbank||{art['name']}|{token_sha}|delete|{env['data']['origin']['requested_at']}"
        )
        self.assertEqual(env["idempotency_key"], str(expected))
        self.assertNotIn(art["share_token"], env["idempotency_key"])

    def test_private_and_video_have_neither_a_date_nor_a_token(self):
        for host in ("private", "video"):
            art = cmd(host)["data"]["artifact"]
            self.assertEqual(set(art), {"host", "name"})

    def test_the_same_request_time_is_the_same_key_and_a_later_one_is_not(self):
        a, b = cmd(), cmd()
        self.assertEqual(rebind(b)["idempotency_key"], a["idempotency_key"])
        b["data"]["origin"]["requested_at"] = "2026-12-05T10:00:01Z"
        self.assertNotEqual(rebind(b)["idempotency_key"], a["idempotency_key"])
        self.ok(b)

    def test_causationid_may_be_a_uuid(self):
        env = cmd()
        env["causationid"] = str(uuid.uuid4())
        self.ok(env)

    def test_every_reply_state_passes_both_gates(self):
        for state in STATES:
            with self.subTest(state):
                env = reply(state)
                self.assertEqual(env["kind"], "reply")
                self.assertEqual(env["data"]["state"], state)
                self.assertEqual(env["subject"], "bloodbank.rpy.project.artifact.delete")
                self.assertEqual(env["causationid"], env["data"]["command_id"])
                self.assertEqual(env["data"]["command_id"], cmd()["command_id"])
                self.assertEqual(env["data"]["idempotency_key"], cmd()["idempotency_key"])
                self.ok(env)

    def test_the_deleted_reply_names_the_fact(self):
        env = reply("deleted")
        self.assertEqual(env["data"]["event_ids"], [fact()["id"]])
        self.assertEqual(env["data"]["artifact"]["objects_deleted"], fact()["data"]["artifact"]["objects_deleted"])

    def test_the_fact_fixtures_pass_both_gates(self):
        for which in ("projects", "video"):
            with self.subTest(which):
                env = fact(which)
                self.assertEqual(env["kind"], "event")
                self.assertEqual(env["subject"], "bloodbank.evt.project.artifact.deleted")
                self.assertEqual(env["producer"], "artifact-service")
                self.assertEqual(env["data"]["origin"]["basis"], "artifact_service")
                self.ok(env)

    def test_the_fact_id_is_the_command_key_plus_deleted(self):
        env = fact("projects")
        self.assertEqual(env["id"], str(uuid.uuid5(NS, cmd("projects")["idempotency_key"] + "|deleted")))
        self.assertEqual(env["causationid"], cmd("projects")["command_id"])
        video = fact("video")
        self.assertEqual(video["id"], str(uuid.uuid5(NS, cmd("video")["idempotency_key"] + "|deleted")))

    def test_the_share_reply_and_fact_carry_the_hash_only(self):
        token = cmd("share")["data"]["artifact"]["share_token"]
        token_sha = hashlib.sha256(token.encode()).hexdigest()
        artifact = {
            "artifact_id": location_id("minio-share", "bloodbank", None, "contract-probe-artifact-create-share", token_sha),
            "host": "minio-share",
            "name": "contract-probe-artifact-create-share",
            "share_token_sha256": token_sha,
            "objects_deleted": 1,
        }
        env = reply("deleted")
        env["data"]["artifact"] = copy.deepcopy(artifact)
        self.ok(env)
        self.assertNotIn(token, json.dumps(env))
        one = fact()
        one["data"]["artifact"] = copy.deepcopy(artifact)
        self.ok(one)
        self.assertNotIn(token, json.dumps(one))

    def test_a_reply_may_carry_a_zero_object_count(self):
        env = reply("deleted")
        env["data"]["artifact"]["objects_deleted"] = 0  # a live head whose storage was already empty
        self.ok(env)

    def test_the_rejected_and_failed_replies_may_omit_the_artifact(self):
        self.assertNotIn("artifact", reply("rejected")["data"])
        self.assertNotIn("artifact", reply("failed")["data"])
        self.assertTrue(reply("failed")["data"]["error"]["retryable"])


class NegativeCommand(Gates):
    def mutate(self, fn, host="projects", rebound=True):
        env = cmd(host)
        fn(env)
        return rebind(env) if rebound else env

    def test_the_host_conditional_fields(self):
        cases = {
            "projects without a date": ("projects", lambda e: e["data"]["artifact"].pop("url_date")),
            "share without a token": ("share", lambda e: e["data"]["artifact"].pop("share_token")),
            "a date on a share": ("share", lambda e: e["data"]["artifact"].update(url_date="2026-12-04")),
            "a date on a private": ("private", lambda e: e["data"]["artifact"].update(url_date="2026-12-04")),
            "a date on a video": ("video", lambda e: e["data"]["artifact"].update(url_date="2026-12-04")),
            "a token on a projects": ("projects", lambda e: e["data"]["artifact"].update(share_token="a" * 32)),
            "a token on a private": ("private", lambda e: e["data"]["artifact"].update(share_token="a" * 32)),
            "a token on a video": ("video", lambda e: e["data"]["artifact"].update(share_token="a" * 32)),
        }
        for label, (host, fn) in cases.items():
            with self.subTest(label):
                self.both_fail(self.mutate(fn, host))

    def test_bad_host_name_and_date(self):
        for label, fn in {
            "host missing": lambda e: e["data"]["artifact"].pop("host"),
            "host unknown": lambda e: e["data"]["artifact"].update(host="minio-recordings"),
            "host not a string": lambda e: e["data"]["artifact"].update(host=["minio-projects"]),
            "name missing": lambda e: e["data"]["artifact"].pop("name"),
            "name upper case": lambda e: e["data"]["artifact"].update(name="Probe"),
            "name with a slash": lambda e: e["data"]["artifact"].update(name="a/b"),
            "name empty": lambda e: e["data"]["artifact"].update(name=""),
            "name over 200": lambda e: e["data"]["artifact"].update(name="a" * 201),
            "date not padded": lambda e: e["data"]["artifact"].update(url_date="2026-1-4"),
            "date not real": lambda e: e["data"]["artifact"].update(url_date="2026-02-30"),
        }.items():
            with self.subTest(label):
                env = self.mutate(fn)
                if label == "date not real":
                    # a real-calendar check the stdlib gate adds; the schema only sees the shape
                    with self.assertRaises(ContractViolation):
                        assert_contract(env)
                else:
                    self.both_fail(env)

    def test_a_bad_share_token_is_refused(self):
        for token in ("short", "G" * 32, "a" * 65, "A" * 32, 7):
            with self.subTest(token=token):
                self.both_fail(self.mutate(lambda e, t=token: e["data"]["artifact"].update(share_token=t), "share"))

    def test_additional_properties_are_refused_at_every_level(self):
        for label, fn in {
            "data": lambda e: e["data"].update(extra=1),
            "project": lambda e: e["data"]["project"].update(extra=1),
            "artifact": lambda e: e["data"]["artifact"].update(extra=1),
            "an options object": lambda e: e["data"].update(options={"index": True}),
            "a kind": lambda e: e["data"]["artifact"].update(kind="page"),
            "an audience": lambda e: e["data"]["artifact"].update(audience="internal"),
            "origin": lambda e: e["data"]["origin"].update(extra=1),
            "agent": lambda e: e["data"]["origin"]["agent"].update(extra=1),
        }.items():
            with self.subTest(label):
                self.both_fail(self.mutate(fn))

    def test_missing_required_keys(self):
        for label, fn in {
            "project": lambda e: e["data"].pop("project"),
            "artifact": lambda e: e["data"].pop("artifact"),
            "origin": lambda e: e["data"].pop("origin"),
            "schema_version": lambda e: e["data"].pop("schema_version"),
            "slug": lambda e: e["data"]["project"].pop("slug"),
            "project name": lambda e: e["data"]["project"].pop("name"),
            "tool": lambda e: e["data"]["origin"].pop("tool"),
            "machine": lambda e: e["data"]["origin"].pop("machine"),
            "requested_at": lambda e: e["data"]["origin"].pop("requested_at"),
        }.items():
            with self.subTest(label):
                self.both_fail(self.mutate(fn, rebound=False))

    def test_origin_rules(self):
        for label, fn in {
            "tool unknown": lambda e: e["data"]["origin"].update(tool="mc"),
            "tool not a string": lambda e: e["data"]["origin"].update(tool=["publish.py"]),
            "machine with a space": lambda e: e["data"]["origin"].update(machine="big chungus"),
            "machine over 63": lambda e: e["data"]["origin"].update(machine="m" * 64),
            "requested_at not a time": lambda e: e["data"]["origin"].update(requested_at="yesterday"),
        }.items():
            with self.subTest(label):
                self.both_fail(self.mutate(fn, rebound=False))

    def test_the_idempotency_key_is_recomputed(self):
        env = cmd()
        env["idempotency_key"] = str(uuid.uuid4())
        self.contract_fails(env, "idempotency_key must be")
        env = cmd()
        env["data"]["origin"]["requested_at"] = "2026-12-05T10:00:01Z"  # not rebound: the key is stale
        self.contract_fails(env, "idempotency_key must be")
        env = cmd("share")
        env["data"]["artifact"]["share_token"] = "f" * 32  # another token is another location
        self.contract_fails(env, "idempotency_key must be")

    def test_the_envelope_id_is_the_command_id(self):
        env = cmd()
        env["id"] = str(uuid.uuid4())
        self.contract_fails(env, "must equal command_id")
        env = cmd()
        env["command_id"] = "not-a-uuid"
        self.both_fail(env)

    def test_envelope_rules(self):
        for label, fn, needle in (
            ("ordering key", lambda e: e.update(ordering_key="project:other"), "ordering_key"),
            ("delivery", lambda e: e.update(delivery="broadcast"), "single_consumer"),
            ("schemaref", lambda e: e.update(schemaref="bloodbank.project.artifact.delete.v2"), "schemaref"),
            ("dataschema", lambda e: e.update(dataschema="apicurio://holyfields/x/versions/1"), "dataschema"),
            ("causationid", lambda e: e.update(causationid="not-a-uuid"), "causationid"),
            ("correlationid", lambda e: e.update(correlationid="not-a-uuid"), "correlationid"),
            ("specversion", lambda e: e.update(specversion="0.3"), "specversion"),
            ("subject", lambda e: e.update(subject="bloodbank.cmd.project.artifact.create"), "subject"),
        ):
            with self.subTest(label):
                env = cmd()
                fn(env)
                self.contract_fails(env, needle)
                if label != "ordering key":  # a cross-field rule (slug): the stdlib gate owns it
                    self.schema_fails(env)

    def test_a_missing_causationid_key_is_refused(self):
        env = cmd()
        del env["causationid"]
        self.both_fail(env)

    def test_hygiene(self):
        for label, fn in {
            "absolute path in agent_name": lambda e: e["data"]["origin"]["agent"].update(agent_name="/home/x/run"),
            "share url in session_id": lambda e: e["data"]["origin"]["agent"].update(
                session_id="https://s3.delo.sh/share/abc/x/"
            ),
        }.items():
            with self.subTest(label):
                with self.assertRaises(ContractViolation):
                    assert_contract(self.mutate(fn))

    def test_a_command_over_512_kib_is_refused(self):
        env = cmd()
        env["data"]["origin"]["agent"]["agent_name"] = "x" * 120
        env["data"]["origin"]["agent"]["session_id"] = "y" * 160
        self.ok(env)
        self.assertEqual(PROJECT_ARTIFACT_DELETE_MAX_BYTES, 524288)
        env["data"]["project"]["name"] = "n" * (PROJECT_ARTIFACT_DELETE_MAX_BYTES + 1)
        self.contract_fails(env, "at most 524288")


class NegativeReply(Gates):
    def mutate(self, state, fn):
        env = reply(state)
        fn(env)
        return env

    def test_the_state_rules(self):
        cases = {
            "deleted without event_ids": ("deleted", lambda e: e["data"].pop("event_ids")),
            "deleted with empty event_ids": ("deleted", lambda e: e["data"].update(event_ids=[])),
            "deleted without an artifact": ("deleted", lambda e: e["data"].pop("artifact")),
            "deleted with an error": ("deleted", lambda e: e["data"].update(error={"code": "x", "message": "m", "retryable": False})),
            "absent with event_ids": ("absent", lambda e: e["data"].update(event_ids=[str(uuid.uuid4())])),
            "absent without an artifact": ("absent", lambda e: e["data"].pop("artifact")),
            "superseded with event_ids": ("superseded", lambda e: e["data"].update(event_ids=[str(uuid.uuid4())])),
            "superseded without an artifact": ("superseded", lambda e: e["data"].pop("artifact")),
            "rejected without an error": ("rejected", lambda e: e["data"].pop("error")),
            "rejected retryable": ("rejected", lambda e: e["data"]["error"].update(retryable=True)),
            "rejected with event_ids": ("rejected", lambda e: e["data"].update(event_ids=[str(uuid.uuid4())])),
            "failed without an error": ("failed", lambda e: e["data"].pop("error")),
            "an unknown state": ("deleted", lambda e: e["data"].update(state="published")),
            "the interim accepted state": ("deleted", lambda e: e["data"].update(state="accepted")),
            "a duplicate state": ("deleted", lambda e: e["data"].update(state="duplicate")),
        }
        for label, (state, fn) in cases.items():
            with self.subTest(label):
                self.both_fail(self.mutate(state, fn))

    def test_artifact_rules(self):
        cases = {
            "a negative count": lambda a: a.update(objects_deleted=-1),
            "a fractional count": lambda a: a.update(objects_deleted=1.5),
            "a boolean count": lambda a: a.update(objects_deleted=True),
            "no count": lambda a: a.pop("objects_deleted"),
            "no date on projects": lambda a: a.pop("url_date"),
            "a share hash on projects": lambda a: a.update(share_token_sha256="a" * 64),
            "an entry_url": lambda a: a.update(entry_url="https://s3.delo.sh/projects/x"),
            "a kind": lambda a: a.update(kind="page"),
            "an unknown host": lambda a: a.update(host="minio-recordings"),
            "a share host without a hash": lambda a: a.update(host="minio-share"),
            "a private host with a date": lambda a: a.update(host="minio-private"),
            "a bad name": lambda a: a.update(name="Bad Name"),
        }
        for label, fn in cases.items():
            with self.subTest(label):
                env = reply("deleted")
                fn(env["data"]["artifact"])
                if label in {"a private host with a date", "a share host without a hash", "a bad name"}:
                    with self.assertRaises(ContractViolation):
                        assert_contract(env)
                else:
                    self.both_fail(env)

    def test_the_artifact_id_is_recomputed(self):
        env = reply("deleted")
        env["data"]["artifact"]["artifact_id"] = str(uuid.uuid4())
        self.contract_fails(env, "artifact_id must be")
        env = reply("deleted")
        env["data"]["artifact"]["name"] = "another-name"  # the id no longer names it
        self.contract_fails(env, "artifact_id must be")

    def test_the_share_token_never_travels_in_a_reply(self):
        env = reply("deleted")
        env["data"]["artifact"].update(share_token="a" * 32)
        self.both_fail(env)

    def test_causation_and_ids(self):
        env = reply("deleted")
        env["causationid"] = str(uuid.uuid4())
        self.contract_fails(env, "causationid must equal data.command_id")
        env = reply("deleted")
        env["data"]["command_id"] = "not-a-uuid"
        self.both_fail(env)
        env = reply("deleted")
        env["data"]["idempotency_key"] = "nope"
        self.both_fail(env)

    def test_producer_and_bucket(self):
        env = reply("deleted")
        env["producer"] = "artifacts-skill"
        self.both_fail(env)
        env = reply("deleted")
        env["service"] = "artifacts"
        self.both_fail(env)
        env = reply("deleted")
        env["ordering_key"] = "bloodbank"
        self.both_fail(env)

    def test_additional_properties(self):
        for label, fn in {
            "data": lambda e: e["data"].update(indexes={}),
            "url_changed": lambda e: e["data"].update(url_changed=True),
            "a project object": lambda e: e["data"].update(project={"slug": "bloodbank", "name": "bloodbank"}),
        }.items():
            with self.subTest(label):
                self.both_fail(self.mutate("deleted", fn))
        env = reply("rejected")
        env["data"]["error"]["extra"] = 1
        self.both_fail(env)

    def test_error_rules(self):
        for label, fn in {
            "an upper-case code": lambda e: e["data"]["error"].update(code="Bad"),
            "an empty message": lambda e: e["data"]["error"].update(message=""),
            "a path in the message": lambda e: e["data"]["error"].update(message="see /home/x/y"),
            "a non-boolean retryable": lambda e: e["data"]["error"].update(retryable="no"),
        }.items():
            with self.subTest(label):
                self.both_fail(self.mutate("rejected", fn))


class NegativeFact(Gates):
    type_ = DELETED

    def mutate(self, fn, which="projects"):
        env = fact(which)
        fn(env)
        return env

    def test_a_fact_carries_no_url_token_or_path(self):
        for label, fn in {
            "an entry_url": lambda e: e["data"]["artifact"].update(entry_url="https://s3.delo.sh/projects/x/y"),
            "a share_token": lambda e: e["data"]["artifact"].update(share_token="a" * 32),
            "a url key": lambda e: e["data"]["artifact"].update(url="https://v.delo.sh/x"),
            "a path key": lambda e: e["data"]["artifact"].update(path="/home/x/y"),
            "files": lambda e: e["data"]["artifact"].update(files=[]),
            "a path in the machine": lambda e: e["data"]["origin"].update(machine="/home/x"),
        }.items():
            with self.subTest(label):
                self.both_fail(self.mutate(fn))
        env = fact()
        env["data"]["origin"]["agent"]["agent_name"] = "/tmp/x/y"  # hygiene is the stdlib gate's rule
        with self.assertRaises(ContractViolation):
            assert_contract(env)

    def test_a_share_url_anywhere_is_refused(self):
        env = fact()
        env["data"]["origin"]["agent"]["session_id"] = "https://s3.delo.sh/share/abc/def/"
        with self.assertRaises(ContractViolation):
            assert_contract(env)

    def test_the_host_conditional_fields(self):
        for label, fn in {
            "a date on a video": lambda e: e["data"]["artifact"].update(url_date="2026-12-04"),
            "a hash on a video": lambda e: e["data"]["artifact"].update(share_token_sha256="a" * 64),
        }.items():
            with self.subTest(label):
                self.both_fail(self.mutate(fn, "video"))
        for label, fn in {
            "no date on projects": lambda e: e["data"]["artifact"].pop("url_date"),
            "a hash on projects": lambda e: e["data"]["artifact"].update(share_token_sha256="a" * 64),
        }.items():
            with self.subTest(label):
                self.both_fail(self.mutate(fn))

    def test_the_artifact_id_is_recomputed(self):
        env = fact()
        env["data"]["artifact"]["artifact_id"] = str(uuid.uuid4())
        self.contract_fails(env, "artifact_id must be")

    def test_only_the_service_may_emit_it(self):
        for label, fn in {
            "producer": lambda e: e.update(producer="artifacts-skill"),
            "service": lambda e: e.update(service="artifacts"),
            "actor id": lambda e: e["actor"].update(agent_id="bloodbank.skill.artifacts"),
            "actor type": lambda e: e["actor"].update(type="agent"),
            "basis": lambda e: e["data"]["origin"].update(basis="skill_publish"),
        }.items():
            with self.subTest(label):
                self.both_fail(self.mutate(fn))

    def test_causation_must_be_the_command(self):
        env = fact()
        env["causationid"] = None
        self.both_fail(env)
        env = fact()
        env["causationid"] = "not-a-uuid"
        self.both_fail(env)

    def test_shapes(self):
        for label, fn in {
            "an extra data key": lambda e: e["data"].update(extra=1),
            "an extra project key": lambda e: e["data"]["project"].update(extra=1),
            "an extra origin key": lambda e: e["data"]["origin"].update(published_at="2026-12-05T10:00:00Z"),
            "no objects_deleted": lambda e: e["data"]["artifact"].pop("objects_deleted"),
            "a negative objects_deleted": lambda e: e["data"]["artifact"].update(objects_deleted=-3),
            "an unknown tool": lambda e: e["data"]["origin"].update(tool="mc"),
            "a bad deleted_at": lambda e: e["data"]["origin"].update(deleted_at="soon"),
            "no deleted_at": lambda e: e["data"]["origin"].pop("deleted_at"),
            "a bad schema_version": lambda e: e["data"].update(schema_version=2),
        }.items():
            with self.subTest(label):
                self.both_fail(self.mutate(fn))
        env = fact()
        env["ordering_key"] = "project:other"  # a cross-field rule (slug): the stdlib gate owns it
        with self.assertRaises(ContractViolation):
            assert_contract(env)


class BbEmitCheck(unittest.TestCase):
    """`bb emit --check --type bloodbank.project.artifact.delete` derives what the validator demands."""

    def run_check(self, data: dict, *extra: str) -> subprocess.CompletedProcess:
        bb_emit = Path(__file__).resolve().parents[3] / "bin" / "bb-emit"
        env = {k: v for k, v in os.environ.items()
               if k not in ("BLOODBANK_CORRELATION_ID", "BLOODBANK_CAUSATION_ID")}
        return subprocess.run([sys.executable, str(bb_emit), "--check", "--type", DELETE, *extra],
                              input=json.dumps(data), capture_output=True, text=True, timeout=60, env=env)

    def test_a_delete_payload_is_a_command_with_the_delete_key(self):
        for host in ("projects", "share", "private", "video"):
            with self.subTest(host):
                env = cmd(host)
                proc = self.run_check(env["data"])
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertTrue(proc.stdout.startswith(f"PASS  {DELETE}"))
                rows = {}
                for line in proc.stdout.splitlines():
                    parts = line.strip().split(None, 1)
                    if len(parts) == 2:
                        rows[parts[0]] = parts[1]
                self.assertEqual(rows["kind"], "command")
                self.assertEqual(rows["subject"], "bloodbank.cmd.project.artifact.delete")
                self.assertEqual(rows["idempotency_key"], env["idempotency_key"])
                self.assertEqual(rows["schemaref"], "bloodbank.project.artifact.delete.v1")

    def test_print_ids_shows_id_equal_to_command_id(self):
        env = cmd()
        proc = self.run_check(env["data"], "--print-ids", "--command-id", env["command_id"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ids = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(ids["id"], env["command_id"])
        self.assertEqual(ids["idempotency_key"], env["idempotency_key"])

    def test_a_broken_payload_fails_the_check(self):
        data = cmd("share")["data"]
        data["artifact"].pop("share_token")
        self.assertEqual(self.run_check(data).returncode, 1)


if __name__ == "__main__":
    unittest.main()
