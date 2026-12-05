"""bloodbank.project.artifact.published: the publish fact of the artifacts skill.

Every envelope must pass both gates every producer answers to: the stdlib
contract (core.validate.assert_contract, which owns the cross-field invariants)
and the JSON Schema (validate_envelope). The valid sample
(fixtures/project.artifact.published.sample.json) is the envelope the
artifacts skill tests against; the negatives mutate it one field at a time.
"""
from __future__ import annotations

import copy
import json
import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import validate  # noqa: E402
from core.validate import (  # noqa: E402
    ContractViolation,
    EnvelopeInvalid,
    assert_contract,
    project_artifact_manifest_sha256,
    project_artifact_published_ids,
    validate_envelope,
)

TYPE = "bloodbank.project.artifact.published"
SAMPLE = Path(__file__).resolve().parent / "fixtures" / "project.artifact.published.sample.json"
SERVICE = Path(__file__).resolve().parent / "fixtures" / "project.artifact.published.service.json"
SHA_A = "a" * 64
SHA_B = "b" * 64


def sample() -> dict:
    return json.loads(SAMPLE.read_text())


def service_sample() -> dict:
    return json.loads(SERVICE.read_text())


def project_artifact_location_of(art: dict) -> str:
    return validate.project_artifact_location(
        art["host"], "bloodbank", art.get("url_date"), art["name"], art.get("share_token_sha256")
    )


def rebind(env: dict) -> dict:
    """Recompute everything derived (manifest, counts, ids) after a mutation."""
    art = env["data"]["artifact"]
    art["file_count"] = len(art["files"])
    art["bytes_total"] = sum(f["bytes"] for f in art["files"])
    art["manifest_sha256"] = project_artifact_manifest_sha256(art["files"])
    art["artifact_id"], env["id"] = project_artifact_published_ids(env["data"])
    if env["producer"] == "artifacts-skill":
        env["correlationid"] = env["id"]
    env["ordering_key"] = "project:" + env["data"]["project"]["slug"]
    return env


def share_sample() -> dict:
    env = sample()
    art = env["data"]["artifact"]
    del art["entry_url"], art["url_date"]
    art["host"] = "minio-share"
    art["share_token_sha256"] = SHA_A
    return rebind(env)


def private_sample() -> dict:
    return json.loads((SAMPLE.parent / "project.artifact.published.private.json").read_text())


def video_sample() -> dict:
    env = sample()
    art = env["data"]["artifact"]
    del art["url_date"]
    art.update(
        host="r2-video",
        kind="video",
        entry_url="https://v.delo.sh/tok123/demo.mp4",
        files=[{"path": "demo.mp4", "sha256": SHA_B, "bytes": 5_000_000_000, "media_type": "video/mp4"}],
    )
    env["data"]["origin"]["tool"] = "video.py"
    return rebind(env)


class Gates(unittest.TestCase):
    def ok(self, env: dict) -> None:
        assert_contract(env)
        validate_envelope(env)

    def contract_fails(self, env: dict, needle: str) -> None:
        with self.assertRaises(ContractViolation) as cm:
            assert_contract(env)
        self.assertIn(needle, str(cm.exception))

    def schema_errors(self, env: dict) -> list:
        """JSON Schema only (validate_envelope runs assert_contract first)."""
        from jsonschema import Draft202012Validator

        validator = Draft202012Validator(
            validate.load_schema_for(TYPE),
            registry=validate._build_registry(),
            format_checker=validate._draft202012_format_checker(Draft202012Validator),
        )
        return list(validator.iter_errors(env))

    def schema_fails(self, env: dict) -> None:
        self.assertTrue(self.schema_errors(env), "JSON Schema accepted an envelope it must refuse")


class ValidSamples(Gates):
    def test_sample_passes_both_gates(self):
        self.ok(sample())

    def test_sample_ids_are_derived(self):
        env = sample()
        artifact_id, event_id = project_artifact_published_ids(env["data"])
        self.assertEqual(env["data"]["artifact"]["artifact_id"], artifact_id)
        self.assertEqual(env["id"], event_id)
        self.assertEqual(env["subject"], "bloodbank.evt.project.artifact.published")
        self.assertEqual(env["ordering_key"], "project:bloodbank")

    def test_share_host_valid_without_url(self):
        env = share_sample()
        self.assertNotIn("entry_url", env["data"]["artifact"])
        self.ok(env)

    def test_private_host_valid_without_any_url_field(self):
        env = private_sample()
        art = env["data"]["artifact"]
        self.assertEqual(art["host"], "minio-private")
        for key in ("entry_url", "url_date", "share_token_sha256"):
            self.assertNotIn(key, art)
        self.assertEqual(project_artifact_published_ids(env["data"]), (art["artifact_id"], env["id"]))
        self.assertEqual(
            project_artifact_location_of(art), f"minio-private|bloodbank||{art['name']}"
        )
        self.ok(env)

    def test_private_fact_matches_the_private_command_and_reply(self):
        create = SAMPLE.parent / "project.artifact.create.command.private.json"
        cmd = json.loads(create.read_text())
        env = private_sample()
        self.assertEqual(env["id"], cmd["idempotency_key"])
        self.assertEqual(env["causationid"], cmd["command_id"])
        self.assertEqual(env["data"]["artifact"]["manifest_sha256"], cmd["data"]["artifact"]["manifest_sha256"])

    def test_video_host_valid(self):
        self.ok(video_sample())

    def test_video_fact_fixture_from_the_service_passes(self):
        """Story 3.1: the r2-video fact the service emits for a video command (output manifest)."""
        env = json.loads((SAMPLE.parent / "project.artifact.published.video.json").read_text())
        art = env["data"]["artifact"]
        self.assertEqual((art["host"], art["kind"]), ("r2-video", "video"))
        self.assertEqual(env["data"]["origin"]["basis"], "artifact_service")
        self.assertEqual(project_artifact_published_ids(env["data"]), (art["artifact_id"], env["id"]))
        self.ok(env)

    def test_backfill_with_etag_and_null_sha(self):
        env = sample()
        env["data"]["origin"]["basis"] = "skill_backfill"
        env["data"]["artifact"]["files"][0].update(sha256=None, etag="d41d8cd98f00b204e9800998ecf8427e")
        self.ok(rebind(env))

    def test_republish_same_bytes_same_id_changed_bytes_new_id(self):
        a = sample()
        b = copy.deepcopy(a)
        b["data"]["origin"]["published_at"] = "2026-12-05T01:00:00Z"
        self.assertEqual(project_artifact_published_ids(a["data"]), project_artifact_published_ids(b["data"]))
        c = copy.deepcopy(a)
        c["data"]["artifact"]["files"][0]["sha256"] = SHA_B
        rebind(c)
        self.assertEqual(c["data"]["artifact"]["artifact_id"], a["data"]["artifact"]["artifact_id"])
        self.assertNotEqual(c["id"], a["id"])
        self.ok(c)

    def test_manifest_sorts_lines_not_paths(self):
        # 'a b' sorts after 'a' by path but its LINE ('a b <sha>') sorts before 'a <sha>'
        # whenever the digest starts with a char > 'b'.
        files = [
            {"path": "a", "sha256": "f" * 64, "bytes": 1, "media_type": "text/plain"},
            {"path": "a b", "sha256": "0" * 64, "bytes": 1, "media_type": "text/plain"},
        ]
        import hashlib

        lines = sorted([f"a {'f' * 64}\n", f"a b {'0' * 64}\n"])
        self.assertEqual(
            project_artifact_manifest_sha256(files), hashlib.sha256("".join(lines).encode()).hexdigest()
        )

    def test_legacy_ids_unchanged_for_every_non_share_host(self):
        # The share term must never move an existing id: these literals are what the first
        # version of the formula produced for the checked-in sample and for a video.
        env = sample()
        self.assertEqual(env["id"], "0661481e-4172-558d-8445-435e9ab88754")
        self.assertEqual(env["data"]["artifact"]["artifact_id"], "37d9683c-ada5-5c94-a071-40e8cb1c0018")
        self.assertEqual(project_artifact_published_ids(env["data"]), (env["data"]["artifact"]["artifact_id"], env["id"]))
        art = env["data"]["artifact"]
        legacy = uuid.uuid5(
            validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE,
            f"minio-projects|bloodbank|{art['url_date']}|{art['name']}",
        )
        self.assertEqual(art["artifact_id"], str(legacy))
        video = video_sample()
        va = video["data"]["artifact"]
        self.assertEqual(
            va["artifact_id"],
            str(uuid.uuid5(validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, f"r2-video|bloodbank||{va['name']}")),
        )

    def test_share_ids_include_the_token_hash(self):
        env = share_sample()
        art = env["data"]["artifact"]
        location = f"minio-share|bloodbank||{art['name']}|{SHA_A}"
        self.assertEqual(art["artifact_id"], str(uuid.uuid5(validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, location)))
        self.assertEqual(
            env["id"],
            str(uuid.uuid5(validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, f"{location}|{art['manifest_sha256']}")),
        )
        self.ok(env)

    def test_same_bytes_under_a_new_share_token_is_a_new_event(self):
        a = share_sample()
        b = share_sample()
        b["data"]["artifact"]["share_token_sha256"] = SHA_B
        rebind(b)
        self.assertNotEqual(a["id"], b["id"])
        self.assertNotEqual(a["data"]["artifact"]["artifact_id"], b["data"]["artifact"]["artifact_id"])
        self.ok(b)

    def test_old_share_id_formula_is_refused(self):
        env = share_sample()
        art = env["data"]["artifact"]
        old_location = f"minio-share|bloodbank||{art['name']}"
        art["artifact_id"] = str(uuid.uuid5(validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, old_location))
        env["id"] = str(uuid.uuid5(validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, f"{old_location}|{art['manifest_sha256']}"))
        self.contract_fails(env, "artifact_id")

    def test_service_fact_passes_both_gates(self):
        env = service_sample()
        self.assertEqual(env["producer"], "artifact-service")
        self.assertEqual(env["service"], "artifact-service")
        self.assertEqual(env["data"]["origin"]["basis"], "artifact_service")
        self.assertEqual(env["actor"]["agent_id"], "bloodbank.service.artifact-service")
        self.ok(env)

    def test_service_fact_for_a_share_and_for_the_sidecar_tool(self):
        env = service_sample()
        art = env["data"]["artifact"]
        del art["entry_url"], art["url_date"]
        art["host"] = "minio-share"
        art["share_token_sha256"] = SHA_A
        env["data"]["origin"]["tool"] = "artifact-sidecar"
        self.ok(rebind(env))

    def test_sidecar_tool_accepted_on_a_skill_fact_too(self):
        env = sample()
        env["data"]["origin"]["tool"] = "artifact-sidecar"
        self.ok(env)

    def test_existing_fixture_is_unchanged_and_valid(self):
        env = sample()
        self.assertEqual(env["producer"], "artifacts-skill")
        self.assertEqual(env["service"], "artifacts")
        self.assertEqual(env["data"]["origin"]["basis"], "skill_publish")
        self.ok(env)

    def test_contract_lists_published_for_project_artifact(self):
        self.assertIn("published", validate.EVENT_ACTIONS)
        self.assertIn("artifact", validate.ALLOWED_ENTITIES)
        self.assertIn("project", validate.ALLOWED_DOMAINS)


class NegativeContract(Gates):
    def mutate(self, fn, base=sample):
        env = base()
        fn(env)
        return env

    def test_share_with_entry_url_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(entry_url="https://s3.delo.sh/share/abc/x/index.html"), share_sample)
        self.contract_fails(env, "entry_url is forbidden")
        self.schema_fails(env)

    def test_share_url_hidden_in_title_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(title="see https://s3.delo.sh/share/abc/x/"), share_sample)
        self.contract_fails(env, "share-bucket URL")

    def test_share_without_token_hash_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].pop("share_token_sha256"), share_sample)
        self.contract_fails(env, "share_token_sha256")
        self.schema_fails(env)

    def test_private_with_any_url_field_refused(self):
        for key, value, needle in (
            ("entry_url", "https://s3.delo.sh/artifact-private/bloodbank/x/index.html", "entry_url is forbidden"),
            ("url_date", "2026-12-05", "url_date"),
            ("share_token_sha256", SHA_A, "only for host 'minio-share'"),
        ):
            with self.subTest(key=key):
                env = self.mutate(lambda e, key=key, value=value: e["data"]["artifact"].update({key: value}), private_sample)
                self.contract_fails(env, needle)
                self.schema_fails(env)

    def test_private_video_and_gallery_kinds_refused(self):
        for kind in ("video", "gallery"):
            with self.subTest(kind=kind):
                env = self.mutate(lambda e, kind=kind: e["data"]["artifact"].update(kind=kind), private_sample)
                self.contract_fails(env, "minio-private")
                self.schema_fails(env)

    def test_token_hash_on_other_host_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(share_token_sha256=SHA_A))
        self.contract_fails(env, "only for host 'minio-share'")
        self.schema_fails(env)

    def test_projects_without_entry_url_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].pop("entry_url"))
        self.contract_fails(env, "entry_url is required")
        self.schema_fails(env)

    def test_http_entry_url_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(entry_url="http://s3.delo.sh/projects/x/y/index.html"))
        self.contract_fails(env, "https")
        self.schema_fails(env)

    def test_video_without_entry_url_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].pop("entry_url"), video_sample)
        self.contract_fails(env, "entry_url is required")
        self.schema_fails(env)

    def test_url_date_iff_projects(self):
        env = self.mutate(lambda e: e["data"]["artifact"].pop("url_date"))
        self.contract_fails(env, "url_date")
        self.schema_fails(env)
        env = self.mutate(lambda e: e["data"]["artifact"].update(url_date="2026-12-04"), video_sample)
        self.contract_fails(env, "url_date")
        self.schema_fails(env)

    def test_bad_calendar_date_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(url_date="2026-13-45"))
        self.contract_fails(env, "url_date")

    def test_file_count_mismatch(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(file_count=3))
        self.contract_fails(env, "file_count")

    def test_bytes_total_mismatch(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(bytes_total=999))
        self.contract_fails(env, "bytes_total")

    def test_manifest_mismatch(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(manifest_sha256=SHA_B))
        self.contract_fails(env, "manifest_sha256")

    def test_changed_file_without_new_manifest(self):
        env = self.mutate(lambda e: e["data"]["artifact"]["files"][0].update(sha256=SHA_B))
        self.contract_fails(env, "manifest_sha256")

    def test_null_sha_without_etag(self):
        env = self.mutate(lambda e: e["data"]["artifact"]["files"][0].update(sha256=None))
        self.contract_fails(env, "etag")

    def test_unsafe_paths(self):
        for bad in ("/index.html", "../x.html", "a/../b.html"):
            env = self.mutate(lambda e, bad=bad: e["data"]["artifact"]["files"][0].update(path=bad))
            self.contract_fails(env, "path")
            self.schema_fails(env)

    def test_duplicate_paths(self):
        def dup(e):
            e["data"]["artifact"]["files"][1]["path"] = e["data"]["artifact"]["files"][0]["path"]

        self.contract_fails(self.mutate(dup), "twice")

    def test_too_many_files(self):
        def many(e):
            e["data"]["artifact"]["files"] = [
                {"path": f"f{i}.txt", "sha256": SHA_A, "bytes": 1, "media_type": "text/plain"} for i in range(256)
            ]
            rebind(e)

        env = self.mutate(many)
        self.contract_fails(env, "at most 255")
        self.schema_fails(env)

    def test_basis_enum(self):
        env = self.mutate(lambda e: e["data"]["origin"].update(basis="agent_tool_write"))
        self.contract_fails(env, "basis")
        self.schema_fails(env)

    def test_tool_enum(self):
        env = self.mutate(lambda e: e["data"]["origin"].update(tool="curl"))
        self.contract_fails(env, "tool")
        self.schema_fails(env)

    def test_absolute_path_anywhere(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(title="built in /home/delorenj/code/x"))
        self.contract_fails(env, "absolute filesystem path")
        self.schema_fails(env)
        env = self.mutate(lambda e: e["data"]["origin"]["agent"].update(session_id="/tmp/x/session"))
        self.contract_fails(env, "absolute filesystem path")

    def test_ordering_key_bound_to_slug(self):
        env = self.mutate(lambda e: e.update(ordering_key="project:other"))
        self.contract_fails(env, "ordering_key")

    def test_artifact_id_must_be_derived(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(artifact_id=str(uuid.uuid4())))
        self.contract_fails(env, "artifact_id")

    def test_envelope_id_must_be_derived(self):
        env = self.mutate(lambda e: e.update(id=str(uuid.uuid4())))
        self.contract_fails(env, "envelope.id")

    def test_artifact_service_basis_needs_the_service_producer(self):
        env = self.mutate(lambda e: e["data"]["origin"].update(basis="artifact_service"))
        self.contract_fails(env, "artifact_service")
        self.schema_fails(env)

    def test_artifact_service_basis_needs_a_uuid_causationid(self):
        env = self.mutate(lambda e: e.update(causationid=None), service_sample)
        self.contract_fails(env, "causationid")
        self.schema_fails(env)
        env = self.mutate(lambda e: e.update(causationid="not-a-uuid"), service_sample)
        with self.assertRaises(ContractViolation):
            assert_contract(env)
        self.schema_fails(env)

    def test_service_producer_needs_the_service_basis(self):
        for basis in ("skill_publish", "skill_backfill"):
            env = self.mutate(lambda e, basis=basis: e["data"]["origin"].update(basis=basis), service_sample)
            self.contract_fails(env, "artifact_service")
            self.schema_fails(env)

    def test_producer_and_service_are_paired(self):
        env = self.mutate(lambda e: e.update(service="artifacts"), service_sample)
        self.contract_fails(env, "service must be")
        self.schema_fails(env)
        env = self.mutate(lambda e: e.update(service="artifact-service"))
        self.contract_fails(env, "service must be")
        self.schema_fails(env)
        env = self.mutate(lambda e: e.update(producer="someone-else"))
        self.contract_fails(env, "producer")
        self.schema_fails(env)

    def test_share_token_key_refused_in_a_fact(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(share_token="0" * 32), share_sample)
        self.contract_fails(env, "share_token")
        self.schema_fails(env)
        env = self.mutate(lambda e: e["data"].update(share_token="0" * 32), service_sample)
        self.contract_fails(env, "share_token")
        self.schema_fails(env)

    def test_share_url_in_a_service_fact_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(title="at https://s3.delo.sh/share/abc/x/"), service_sample)
        self.contract_fails(env, "share-bucket URL")

    def test_unknown_tool_still_refused(self):
        env = self.mutate(lambda e: e["data"]["origin"].update(tool="artifact-service"), service_sample)
        self.contract_fails(env, "tool")
        self.schema_fails(env)

    def test_unknown_fields_refused_at_every_level(self):
        for path in (("data",), ("data", "project"), ("data", "artifact"), ("data", "artifact", "files", 0),
                     ("data", "origin"), ("data", "origin", "agent")):
            env = sample()
            node = env
            for key in path:
                node = node[key]
            node["surprise"] = 1
            self.schema_fails(env)

    def test_producer_and_service_fixed(self):
        self.schema_fails(self.mutate(lambda e: e.update(producer="someone-else")))
        self.schema_fails(self.mutate(lambda e: e.update(service="other")))

    def test_causation_optional_but_uuid_or_null(self):
        env = self.mutate(lambda e: e.update(causationid=str(uuid.uuid4())))
        self.ok(env)
        self.schema_fails(self.mutate(lambda e: e.update(causationid="not-a-uuid")))

    def test_missing_required_blocks(self):
        for key in ("project", "artifact", "origin"):
            env = sample()
            del env["data"][key]
            with self.assertRaises((ContractViolation, EnvelopeInvalid)):
                assert_contract(env)
                validate_envelope(env)


class StdlibGateMirrorsSchema(Gates):
    """assert_contract alone (the artifacts skill's gate) must refuse what the schema refuses."""

    def mut(self, fn):
        env = sample()
        fn(env)
        return rebind(env)

    def both_fail(self, fn):
        env = self.mut(fn)
        with self.assertRaises(ContractViolation):
            assert_contract(env)
        self.schema_fails(env)

    def test_media_type_shapes(self):
        for bad in ("Text/Plain", "text/html; charset=utf-8", None):
            self.both_fail(lambda e, bad=bad: e["data"]["artifact"]["files"][0].update(media_type=bad))

    def test_length_and_pattern_limits(self):
        self.both_fail(lambda e: e["data"]["artifact"].update(name="a" * 201))
        self.both_fail(lambda e: e["data"]["artifact"].update(title="t" * 301))
        self.both_fail(lambda e: e["data"]["artifact"].update(title=None))
        self.both_fail(lambda e: e["data"]["project"].update(name=""))
        self.both_fail(lambda e: e["data"]["origin"].update(machine="a" * 64))
        self.both_fail(lambda e: e["data"]["artifact"].update(url_date="2026-1-5"))

    def test_slug_pattern(self):
        for bad in ("Foo", "foo_bar", "foo.bar"):
            self.both_fail(lambda e, bad=bad: e["data"]["project"].update(slug=bad))

    def test_unknown_keys_and_agent_shape(self):
        self.both_fail(lambda e: e["data"]["origin"]["agent"].update(x="1"))
        self.both_fail(lambda e: e["data"]["origin"].update(agent=None))
        self.both_fail(lambda e: e["data"].update(extra=1))
        self.both_fail(lambda e: e["data"].update(schema_version=True))

    def test_sha256_key_required(self):
        self.both_fail(lambda e: e["data"]["artifact"]["files"][0].pop("sha256"))

    def test_envelope_ids_must_be_uuids(self):
        for field in ("correlationid", "causationid"):
            env = sample()
            env[field] = "garbage"
            with self.assertRaises(ContractViolation):
                assert_contract(env)

    def test_share_urls_any_case_any_host_and_presigned(self):
        for url in (
            "https://S3.DELO.SH/SHARE/abcd/index.html",
            "https://minio.delo.sh/share/abcd/index.html",
            "https://s3.delo.sh/projects/x/y?X-Amz-Signature=abc",
        ):
            env = self.mut(lambda e, url=url: e["data"]["artifact"].update(entry_url=url))
            with self.assertRaises(ContractViolation):
                assert_contract(env)


if __name__ == "__main__":
    unittest.main()
