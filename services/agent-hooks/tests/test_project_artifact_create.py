"""bloodbank.project.artifact.create: the one door for creating an artifact (I-16, story 1.1).

Command and reply share one type and one schema file (AD-3). Every envelope must pass both gates
every producer answers to: the stdlib contract (core.validate.assert_contract, which owns the
cross-field invariants and mirrors the schema's shapes) and the JSON Schema (validate_envelope).
The positive fixtures live in fixtures/project.artifact.create.*.json; the negatives mutate them
one field at a time. Whatever the schema refuses for these shapes, the stdlib gate must refuse too.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import validate  # noqa: E402
from core.validate import (  # noqa: E402
    COMMAND_ACTIONS,
    ALLOWED_ENTITIES,
    PROJECT_ARTIFACT_CREATE_MAX_BYTES,
    ContractViolation,
    assert_contract,
    project_artifact_create_idempotency_key,
    project_artifact_idempotency_key,
    project_artifact_create_host,
    project_artifact_location,
    project_artifact_manifest_sha256,
    project_artifact_published_ids,
    project_artifact_video_options_sha256,
    validate_envelope,
)

TYPE = "bloodbank.project.artifact.create"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
STATES = ("accepted", "published", "duplicate", "superseded", "rejected", "failed")
SHA_A = "a" * 64
SHA_B = "b" * 64


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"project.artifact.create.{name}.json").read_text())


def inline_cmd() -> dict:
    return load("command.inline")


def ref_cmd() -> dict:
    return load("command.ref")


def share_cmd() -> dict:
    return load("command.share")


def private_cmd() -> dict:
    return load("command.private")


def private_reply() -> dict:
    return load("reply.private.published")


def video_cmd() -> dict:
    return load("command.video")


def gallery_cmd() -> dict:
    return load("command.gallery")


def reply(state: str = "published") -> dict:
    return load(f"reply.{state}")


def video_reply() -> dict:
    return load("reply.video.published")


def video_fact() -> dict:
    return json.loads((FIXTURES / "project.artifact.published.video.json").read_text())


def rebind(env: dict) -> dict:
    """Recompute everything derived on a command (manifest, idempotency_key) after a mutation."""
    art = env["data"]["artifact"]
    try:
        art["manifest_sha256"] = project_artifact_manifest_sha256(art["files"])
        env["idempotency_key"] = project_artifact_create_idempotency_key(env["data"])
    except (KeyError, TypeError, AttributeError):
        pass  # a mutation that broke the payload on purpose keeps the old derived values
    return env


def reply_key(env: dict, **over) -> dict:
    """Recompute a reply's artifact_id and idempotency_key from its artifact after a mutation."""
    art = env["data"]["artifact"]
    art["artifact_id"] = str(
        uuid.uuid5(
            validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE,
            project_artifact_location(
                art["host"], "bloodbank", art.get("url_date"), art["name"], art.get("share_token_sha256")
            ),
        )
    )
    env["data"]["idempotency_key"] = project_artifact_idempotency_key(
        art["host"], "bloodbank", art.get("url_date"), art["name"], art["manifest_sha256"],
        art.get("share_token_sha256"),
    )
    return env


def share_reply(state: str = "published") -> dict:
    env = reply(state)
    art = env["data"]["artifact"]
    del art["entry_url"], art["url_date"]
    art["host"] = "minio-share"
    art["share_token_sha256"] = hashlib.sha256(
        share_cmd()["data"]["artifact"]["share_token"].encode()
    ).hexdigest()
    env["data"].pop("indexes", None)
    return reply_key(env)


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

    def both_fail(self, env: dict, needle: str | None = None) -> None:
        """Refused by the stdlib contract AND by the JSON Schema."""
        if needle is None:
            with self.assertRaises(ContractViolation):
                assert_contract(env)
        else:
            self.contract_fails(env, needle)
        self.schema_fails(env)


class Allowlists(Gates):
    def test_artifact_entity_and_create_action_are_legal(self):
        self.assertIn("artifact", ALLOWED_ENTITIES)
        self.assertIn("create", COMMAND_ACTIONS)

    def test_subject_resolves_by_type_only(self):
        # AD-3: _schema_path_for is unchanged and maps the type to the one file both kinds share.
        self.assertTrue(validate._schema_path_for(TYPE).is_file())
        self.assertEqual(validate._schema_path_for(TYPE).name, "artifact.create.json")


class PositiveFixtures(Gates):
    def test_command_fixtures_pass_both_gates(self):
        for name in ("command.inline", "command.ref", "command.share"):
            with self.subTest(name):
                env = load(name)
                self.assertEqual(env["kind"], "command")
                self.assertEqual(env["subject"], "bloodbank.cmd.project.artifact.create")
                self.assertEqual(env["delivery"], "single_consumer")
                self.ok(env)

    def test_inline_command_identity(self):
        env = inline_cmd()
        self.assertEqual(env["id"], env["command_id"])
        self.assertEqual(env["idempotency_key"], project_artifact_create_idempotency_key(env["data"]))
        art = env["data"]["artifact"]
        expected = uuid.uuid5(
            validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE,
            f"minio-projects|bloodbank|{art['url_date']}|{art['name']}|{art['manifest_sha256']}",
        )
        self.assertEqual(env["idempotency_key"], str(expected))
        self.assertEqual(env["ordering_key"], "project:bloodbank")
        self.assertNotIn("host", art)

    def test_ref_command_binds_ref_to_sha(self):
        env = ref_cmd()
        refs = [f for f in env["data"]["artifact"]["files"] if "ref" in f]
        self.assertTrue(refs)
        for f in refs:
            self.assertEqual(f["ref"], "sha256:" + f["sha256"])
            self.assertNotIn("inline", f)

    def test_share_command_key_includes_token_hash_and_has_no_url_date(self):
        env = share_cmd()
        art = env["data"]["artifact"]
        self.assertEqual(art["audience"], "external")
        self.assertNotIn("url_date", art)
        token_sha = hashlib.sha256(art["share_token"].encode()).hexdigest()
        expected = uuid.uuid5(
            validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE,
            f"minio-share|bloodbank||{art['name']}|{token_sha}|{art['manifest_sha256']}",
        )
        self.assertEqual(env["idempotency_key"], str(expected))

    def test_same_bytes_new_share_token_is_a_new_key(self):
        a = share_cmd()
        b = share_cmd()
        b["data"]["artifact"]["share_token"] = "f" * 32
        rebind(b)
        self.assertNotEqual(a["idempotency_key"], b["idempotency_key"])
        self.ok(b)

    def test_private_command_is_valid_and_derives_a_dateless_tokenless_key(self):
        env = private_cmd()
        art = env["data"]["artifact"]
        self.assertEqual(art["audience"], "private")
        self.assertNotIn("url_date", art)
        self.assertNotIn("share_token", art)
        self.assertEqual(project_artifact_create_host(art), "minio-private")
        self.assertEqual(
            project_artifact_location("minio-private", "bloodbank", None, art["name"]),
            f"minio-private|bloodbank||{art['name']}",
        )
        expected = uuid.uuid5(
            validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE,
            f"minio-private|bloodbank||{art['name']}|{art['manifest_sha256']}",
        )
        self.assertEqual(env["idempotency_key"], str(expected))
        self.ok(env)

    def test_private_page_file_and_folder_are_accepted(self):
        for kind in ("page", "file", "folder"):
            with self.subTest(kind=kind):
                env = private_cmd()
                env["data"]["artifact"]["kind"] = kind
                self.ok(rebind(env))

    def test_private_key_is_not_per_day_and_not_per_token(self):
        a = private_cmd()
        b = private_cmd()
        self.assertEqual(rebind(b)["idempotency_key"], a["idempotency_key"])
        b["data"]["artifact"]["name"] = "another-private-name"
        self.assertNotEqual(rebind(b)["idempotency_key"], a["idempotency_key"])

    def test_private_reply_valid_without_any_url_field(self):
        env = private_reply()
        art = env["data"]["artifact"]
        self.assertEqual(art["host"], "minio-private")
        for key in ("entry_url", "url_date", "share_token_sha256"):
            self.assertNotIn(key, art)
        self.assertNotIn("indexes", env["data"])
        self.assertEqual(env["data"]["idempotency_key"], private_cmd()["idempotency_key"])
        self.ok(env)

    def test_every_reply_state_passes_both_gates(self):
        for state in STATES:
            with self.subTest(state):
                env = reply(state)
                self.assertEqual(env["kind"], "reply")
                self.assertEqual(env["data"]["state"], state)
                self.assertEqual(env["subject"], "bloodbank.rpy.project.artifact.create")
                self.assertEqual(env["causationid"], env["data"]["command_id"])
                self.assertEqual(env["data"]["command_id"], inline_cmd()["command_id"])
                self.assertEqual(env["correlationid"], inline_cmd()["correlationid"])
                self.ok(env)

    def test_published_reply_key_matches_command_and_event_id(self):
        env = reply("published")
        self.assertEqual(env["data"]["idempotency_key"], inline_cmd()["idempotency_key"])
        self.assertEqual(env["data"]["event_ids"], [inline_cmd()["idempotency_key"]])
        fact = json.loads((FIXTURES / "project.artifact.published.service.json").read_text())
        self.assertEqual(fact["id"], env["data"]["event_ids"][0])
        self.assertEqual(fact["causationid"], env["data"]["command_id"])

    def test_share_reply_valid_without_url(self):
        env = share_reply()
        self.assertNotIn("entry_url", env["data"]["artifact"])
        self.ok(env)

    def test_rejected_reply_may_omit_artifact_failed_may_carry_it(self):
        self.assertNotIn("artifact", reply("rejected")["data"])
        self.assertIn("artifact", reply("failed")["data"])

    def test_options_optional(self):
        env = inline_cmd()
        del env["data"]["options"]
        self.ok(env)

    def test_inline_bytes_may_hold_paths_and_share_urls_as_content(self):
        # Inline data is the artifact's CONTENT, not envelope metadata: hygiene scans skip it.
        env = inline_cmd()
        text = "see /home/someone/notes and https://s3.delo.sh/share/abc/x/ for details\n"
        f = env["data"]["artifact"]["files"][0]
        f["inline"]["data"] = text
        f["sha256"] = hashlib.sha256(text.encode()).hexdigest()
        f["bytes"] = len(text.encode())
        self.ok(rebind(env))

    def test_utf8_and_base64_inline_encodings(self):
        env = inline_cmd()
        env["data"]["artifact"]["files"][1]["inline"] = {"encoding": "base64", "data": "Ym9keXttYXJnaW46MH0K"}
        self.ok(env)


class NegativeCommand(Gates):
    def mutate(self, fn, base=inline_cmd, rebound=True):
        env = base()
        fn(env)
        return rebind(env) if rebound else env

    def test_unsafe_paths_refused(self):
        bad_paths = (
            "/index.html", "/etc/passwd", "../x.html", "a/../b.html", "a/..", "..",
            "index.html\n", "a\nb.html", "a\rb.html", "a\x07b.html", "a\x00b.html", "a\x7fb.html",
            "a" * 513, "",
            "a//b.html", "./a.html", "a/./b.html", "dir/", ".", "a\\b.html",
        )
        for bad in bad_paths:
            with self.subTest(path=bad):
                env = self.mutate(lambda e, bad=bad: e["data"]["artifact"]["files"][0].update(path=bad))
                self.both_fail(env, "path")

    def test_path_at_the_limit_is_legal(self):
        env = self.mutate(lambda e: e["data"]["artifact"]["files"][1].update(path="a" * 512))
        self.ok(env)

    def test_entry_is_held_to_the_same_path_rules(self):
        for bad in ("/index.html", "../index.html", "a\nb.html", "x" * 513):
            with self.subTest(entry=bad):
                env = self.mutate(lambda e, bad=bad: e["data"]["artifact"].update(entry=bad))
                self.both_fail(env, "entry")

    def test_entry_must_name_a_file(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(entry="nope.html"))
        self.contract_fails(env, "must be one of data.artifact.files[].path")

    def test_dot_led_names_stay_legal(self):
        env = self.mutate(lambda e: e["data"]["artifact"]["files"][1].update(path=".well-known/a..b.css"))
        self.ok(env)

    def test_duplicate_paths(self):
        env = self.mutate(lambda e: e["data"]["artifact"]["files"][1].update(path="index.html"))
        self.contract_fails(env, "twice")

    def test_inline_and_ref_together_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"]["files"][0].update(ref="sha256:" + e["data"]["artifact"]["files"][0]["sha256"]))
        self.both_fail(env, "exactly one of inline or ref")

    def test_neither_inline_nor_ref_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"]["files"][0].pop("inline"))
        self.both_fail(env, "exactly one of inline or ref")

    def test_ref_must_equal_sha256(self):
        env = self.mutate(lambda e: e["data"]["artifact"]["files"][0].update(ref="sha256:" + SHA_B), ref_cmd)
        self.contract_fails(env, "ref must equal")
        env = self.mutate(lambda e: e["data"]["artifact"]["files"][0].update(ref=SHA_B), ref_cmd)
        self.both_fail(env)

    def test_oversize_command_refused(self):
        def big(e):
            data = "x" * (PROJECT_ARTIFACT_CREATE_MAX_BYTES + 1)
            f = e["data"]["artifact"]["files"][0]
            f["inline"]["data"] = data
            f["sha256"] = hashlib.sha256(data.encode()).hexdigest()
            f["bytes"] = len(data)

        env = self.mutate(big)
        self.contract_fails(env, "bytes serialized")

    def test_size_boundary(self):
        def sized(extra):
            def fn(e):
                f = e["data"]["artifact"]["files"][0]
                for _ in range(3):  # sha256/bytes digits are fixed-width here; converge on the exact size
                    length = len(json.dumps(e, separators=(",", ":"), ensure_ascii=False).encode())
                    n = len(f["inline"]["data"]) + PROJECT_ARTIFACT_CREATE_MAX_BYTES + extra - length
                    data = "y" * n
                    f["inline"]["data"] = data
                    f["sha256"] = hashlib.sha256(data.encode()).hexdigest()
                    f["bytes"] = len(data)
            return fn

        env = self.mutate(sized(0))
        self.assertEqual(len(json.dumps(env, separators=(",", ":"), ensure_ascii=False).encode()), PROJECT_ARTIFACT_CREATE_MAX_BYTES)
        self.ok(env)
        env = self.mutate(sized(1))
        self.contract_fails(env, "bytes serialized")

    def test_size_counts_utf8_bytes_not_characters(self):
        def wide(e):
            data = "é" * (PROJECT_ARTIFACT_CREATE_MAX_BYTES // 2)
            f = e["data"]["artifact"]["files"][0]
            f["inline"]["data"] = data
            f["sha256"] = hashlib.sha256(data.encode()).hexdigest()
            f["bytes"] = len(data.encode())

        self.contract_fails(self.mutate(wide), "bytes serialized")

    def test_host_is_never_sent(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(host="minio-projects"))
        self.both_fail(env, "host")

    def test_internal_with_share_token_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(share_token="0" * 32))
        self.both_fail(env, "share_token")

    def test_external_with_url_date_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(url_date="2026-12-04"), share_cmd)
        self.both_fail(env, "url_date")

    def test_internal_without_url_date_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].pop("url_date"))
        self.both_fail(env, "url_date")

    def test_external_without_share_token_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].pop("share_token"), share_cmd)
        self.both_fail(env, "share_token")

    def test_private_host_is_never_sent(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(host="minio-private"), private_cmd)
        self.both_fail(env, "host")

    def test_share_token_shape(self):
        for bad in ("abc", "g" * 32, "A" * 32, "a" * 65, "a" * 15):
            with self.subTest(token=bad):
                env = self.mutate(lambda e, bad=bad: e["data"]["artifact"].update(share_token=bad), share_cmd)
                self.both_fail(env, "share_token")

    def test_private_with_url_date_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(url_date="2026-12-04"), private_cmd)
        self.both_fail(env, "url_date")

    def test_private_with_share_token_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(share_token="0" * 32), private_cmd)
        self.both_fail(env, "share_token")

    def test_internal_turned_private_with_url_date_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(audience="private"))
        self.both_fail(env, "url_date")

    def test_private_video_and_gallery_refused(self):
        for kind in ("video", "gallery"):
            with self.subTest(kind=kind):
                env = self.mutate(lambda e, kind=kind: e["data"]["artifact"].update(kind=kind), base=private_cmd)
                self.contract_fails(env, "private video")
                self.schema_fails(env)
        for base in (video_cmd, gallery_cmd):
            with self.subTest(base=base.__name__):
                env = self.mutate(lambda e: e["data"]["artifact"].update(audience="private"), base=base)
                self.contract_fails(env, "private video")
                self.schema_fails(env)

    def test_external_video_and_gallery_refused(self):
        """AD-4 (story 2.3): external is page/file/folder, so the refusal is explicit, by kind."""
        for kind in ("video", "gallery"):
            with self.subTest(kind=kind):
                env = self.mutate(lambda e, kind=kind: e["data"]["artifact"].update(kind=kind), base=share_cmd)
                self.contract_fails(env, "external video")
                self.schema_fails(env)

    def test_external_page_file_folder_still_accepted(self):
        for kind in ("page", "file", "folder"):
            with self.subTest(kind=kind):
                assert_contract(self.mutate(lambda e, kind=kind: e["data"]["artifact"].update(kind=kind),
                                            base=share_cmd))

    def test_video_and_items_fields_refused_on_page_file_folder(self):
        video = {"title": "t", "token": "a" * 16, "token_source": "minted"}
        item = {"path": "index.html", "label": "x"}
        for kind in ("page", "file", "folder"):
            for key, value in (("video", video), ("items", [item, item])):
                with self.subTest(kind=kind, key=key):
                    env = self.mutate(
                        lambda e, kind=kind, key=key, value=value: e["data"]["artifact"].update({"kind": kind, key: value})
                    )
                    self.both_fail(env, key)

    def test_a_video_kind_on_a_page_shaped_command_is_refused(self):
        """kind video/gallery turns the page rules off: no video object, the bytes are inline."""
        for kind in ("video", "gallery"):
            with self.subTest(kind=kind):
                env = self.mutate(lambda e, kind=kind: e["data"]["artifact"].update(kind=kind))
                self.both_fail(env)

    def test_unknown_kind_refused(self):
        self.both_fail(self.mutate(lambda e: e["data"]["artifact"].update(kind="deck")), "kind")

    def test_idempotency_key_must_be_the_ad5_formula(self):
        env = self.mutate(lambda e: e.update(idempotency_key=str(uuid.uuid4())), rebound=False)
        self.contract_fails(env, "idempotency_key")

    def test_key_covers_every_input(self):
        base = inline_cmd()["idempotency_key"]
        for label, fn in (
            ("slug", lambda e: (e["data"]["project"].update(slug="other"), e.update(ordering_key="project:other"))),
            ("name", lambda e: e["data"]["artifact"].update(name="other-name")),
            ("url_date", lambda e: e["data"]["artifact"].update(url_date="2026-12-05")),
            ("bytes", lambda e: e["data"]["artifact"]["files"][0]["inline"].update(data="changed\n")),
        ):
            with self.subTest(label):
                env = inline_cmd()
                fn(env)
                if label == "bytes":
                    f = env["data"]["artifact"]["files"][0]
                    f["sha256"] = hashlib.sha256(b"changed\n").hexdigest()
                    f["bytes"] = 8
                rebind(env)
                self.assertNotEqual(env["idempotency_key"], base)
                self.ok(env)

    def test_envelope_id_must_equal_command_id(self):
        env = self.mutate(lambda e: e.update(id=str(uuid.uuid4())), rebound=False)
        self.contract_fails(env, "envelope.id must equal command_id")
        env = self.mutate(lambda e: e.update(command_id=str(uuid.uuid4())), rebound=False)
        self.contract_fails(env, "envelope.id must equal command_id")

    def test_manifest_must_recompute(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(manifest_sha256=SHA_B), rebound=False)
        self.contract_fails(env, "manifest_sha256")
        env = self.mutate(lambda e: e["data"]["artifact"]["files"][0].update(sha256=SHA_B), rebound=False)
        self.contract_fails(env, "manifest_sha256")

    def test_ordering_key_bound_to_slug(self):
        env = self.mutate(lambda e: e.update(ordering_key="project:other"), rebound=False)
        self.contract_fails(env, "ordering_key")

    def test_schema_version_must_be_integer_one(self):
        for bad in (2, True, "1"):
            with self.subTest(bad=bad):
                self.both_fail(self.mutate(lambda e, bad=bad: e["data"].update(schema_version=bad)), "schema_version")

    def test_delivery_must_be_single_consumer(self):
        env = self.mutate(lambda e: e.update(delivery="fanout"), rebound=False)
        self.both_fail(env, "delivery")

    def test_absolute_path_in_metadata_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(title="built in /home/delorenj/code/x"))
        self.both_fail(env, "absolute filesystem path")
        env = self.mutate(lambda e: e["data"]["origin"]["agent"].update(session_id="/tmp/x/session"))
        self.contract_fails(env, "absolute filesystem path")

    def test_share_url_in_metadata_refused(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(title="see https://s3.delo.sh/share/abc/x/"))
        self.contract_fails(env, "share-bucket URL")

    def test_subject_must_be_the_command_subject(self):
        env = self.mutate(lambda e: e.update(subject="bloodbank.rpy.project.artifact.create"), rebound=False)
        self.both_fail(env, "subject")

    def test_unknown_fields_refused_at_every_level(self):
        for path in (("data",), ("data", "project"), ("data", "artifact"), ("data", "artifact", "files", 0),
                     ("data", "artifact", "files", 0, "inline"), ("data", "options"), ("data", "origin"),
                     ("data", "origin", "agent")):
            with self.subTest(path=path):
                env = inline_cmd()
                node = env
                for key in path:
                    node = node[key]
                node["surprise"] = 1
                self.both_fail(env, "unknown keys")

    def test_missing_required_blocks(self):
        for path in (("data", "project"), ("data", "artifact"), ("data", "origin"), ("data", "schema_version"),
                     ("data", "artifact", "name"), ("data", "artifact", "kind"), ("data", "artifact", "audience"),
                     ("data", "artifact", "entry"), ("data", "artifact", "manifest_sha256"),
                     ("data", "artifact", "files"), ("data", "origin", "tool"), ("data", "origin", "machine"),
                     ("data", "origin", "requested_at"), ("data", "project", "slug"), ("data", "project", "name")):
            with self.subTest(path=path):
                env = inline_cmd()
                node = env
                for key in path[:-1]:
                    node = node[key]
                del node[path[-1]]
                self.both_fail(env)

    def test_envelope_level_requireds(self):
        for field in ("command_id", "idempotency_key", "delivery", "ordering_key", "causationid", "schemaref",
                      "dataschema", "datacontenttype", "subject"):
            with self.subTest(field):
                env = inline_cmd()
                del env[field]
                with self.assertRaises(ContractViolation):
                    assert_contract(env)
                self.schema_fails(env)


class StdlibGateMirrorsSchemaCommand(Gates):
    """assert_contract alone (a stdlib-only producer's gate) must refuse what the schema refuses."""

    def mut(self, fn, base=inline_cmd):
        env = base()
        fn(env)
        return rebind(env)

    def test_shapes(self):
        art = lambda e: e["data"]["artifact"]  # noqa: E731
        cases = {
            "name uppercase": lambda e: art(e).update(name="Demo"),
            "name leading dot": lambda e: art(e).update(name=".demo"),
            "name 201": lambda e: art(e).update(name="a" * 201),
            "name empty": lambda e: art(e).update(name=""),
            "name path": lambda e: art(e).update(name="a/b"),
            "title 301": lambda e: art(e).update(title="t" * 301),
            "title empty": lambda e: art(e).update(title=""),
            "title null": lambda e: art(e).update(title=None),
            "slug uppercase": lambda e: e["data"]["project"].update(slug="Foo"),
            "slug 65": lambda e: e["data"]["project"].update(slug="a" * 65),
            "project name empty": lambda e: e["data"]["project"].update(name=""),
            "project name 121": lambda e: e["data"]["project"].update(name="n" * 121),
            "url_date short": lambda e: art(e).update(url_date="2026-1-5"),
            "media_type upper": lambda e: art(e)["files"][0].update(media_type="Text/HTML"),
            "media_type params": lambda e: art(e)["files"][0].update(media_type="text/html; charset=utf-8"),
            "media_type null": lambda e: art(e)["files"][0].update(media_type=None),
            "bytes negative": lambda e: art(e)["files"][0].update(bytes=-1),
            "bytes bool": lambda e: art(e)["files"][0].update(bytes=True),
            "bytes float": lambda e: art(e)["files"][0].update(bytes=1.5),
            "bytes 2^53": lambda e: art(e)["files"][0].update(bytes=9007199254740992),
            "sha256 short": lambda e: art(e)["files"][0].update(sha256="abc"),
            "sha256 null": lambda e: art(e)["files"][0].update(sha256=None),
            "inline encoding": lambda e: art(e)["files"][0]["inline"].update(encoding="latin1"),
            "inline data null": lambda e: art(e)["files"][0]["inline"].update(data=None),
            "inline missing encoding": lambda e: art(e)["files"][0]["inline"].pop("encoding"),
            "files empty": lambda e: art(e).update(files=[]),
            "files not list": lambda e: art(e).update(files={}),
            "options.index string": lambda e: e["data"]["options"].update(index="yes"),
            "options.allow_link item empty": lambda e: e["data"]["options"].update(allow_link=[""]),
            "options.allow_link not list": lambda e: e["data"]["options"].update(allow_link="x"),
            "options.allow_link 101": lambda e: e["data"]["options"].update(allow_link=["https://a.example/x"] * 101),
            "machine 64": lambda e: e["data"]["origin"].update(machine="a" * 64),
            "machine bad": lambda e: e["data"]["origin"].update(machine="-x"),
            "tool unknown": lambda e: e["data"]["origin"].update(tool="curl"),
            "requested_at bad": lambda e: e["data"]["origin"].update(requested_at="yesterday"),
            "agent null": lambda e: e["data"]["origin"].update(agent=None),
            "agent field long": lambda e: e["data"]["origin"]["agent"].update(cli="c" * 41),
            "agent extra": lambda e: e["data"]["origin"]["agent"].update(x="1"),
            "ordering_key shape": lambda e: e.update(ordering_key="project:Foo"),
            "dataschema": lambda e: e.update(dataschema="apicurio://holyfields/x/versions/1"),
            "schemaref": lambda e: e.update(schemaref="bloodbank.project.artifact.create.v2"),
            "datacontenttype": lambda e: e.update(datacontenttype="text/plain"),
            "specversion": lambda e: e.update(specversion="2.0"),
            "command_id not uuid": lambda e: e.update(command_id="nope"),
            "correlationid not uuid": lambda e: e.update(correlationid="nope"),
            "causationid not uuid": lambda e: e.update(causationid="nope"),
            "time bad": lambda e: e.update(time="soon"),
        }
        for label, fn in cases.items():
            with self.subTest(label):
                env = self.mut(fn)
                with self.assertRaises(ContractViolation):
                    assert_contract(env)
                self.schema_fails(env)

    def test_impossible_calendar_date_is_refused_by_the_stdlib_gate(self):
        env = self.mut(lambda e: e["data"]["artifact"].update(url_date="2026-13-45"))
        with self.assertRaises(ContractViolation):
            assert_contract(env)

    def test_too_many_files(self):
        def many(e):
            e["data"]["artifact"]["files"] = [
                {"path": f"f{i}.bin", "sha256": SHA_A, "bytes": 1, "media_type": "application/octet-stream",
                 "ref": "sha256:" + SHA_A}
                for i in range(2001)
            ]

        env = self.mut(many)
        self.contract_fails(env, "1..2000")
        self.schema_fails(env)

    def test_two_thousand_files_is_legal(self):
        def many(e):
            e["data"]["artifact"]["files"] = [
                {"path": f"f{i}.bin", "sha256": SHA_A, "bytes": 1, "media_type": "application/octet-stream",
                 "ref": "sha256:" + SHA_A}
                for i in range(2000)
            ]
            e["data"]["artifact"]["entry"] = "f0.bin"

        self.ok(self.mut(many))

    def test_unhashable_values_are_contract_violations_not_crashes(self):
        for field, value in (("kind", []), ("audience", {}), ("name", [])):
            with self.subTest(field):
                env = self.mut(lambda e, field=field, value=value: e["data"]["artifact"].update({field: value}))
                with self.assertRaises(ContractViolation):
                    assert_contract(env)
        env = self.mut(lambda e: e["data"]["origin"].update(tool=[]))
        with self.assertRaises(ContractViolation):
            assert_contract(env)

    def test_envelope_without_data_object(self):
        env = inline_cmd()
        env["data"] = []
        with self.assertRaises(ContractViolation):
            assert_contract(env)


class NegativeReply(Gates):
    def mutate(self, fn, state="published", base=None):
        env = (base or reply)(state)
        fn(env)
        return env

    def test_reply_causation_must_be_the_command_id(self):
        env = self.mutate(lambda e: e.update(causationid=str(uuid.uuid4())))
        self.contract_fails(env, "causationid must equal data.command_id")
        env = self.mutate(lambda e: e.update(causationid=None))
        self.both_fail(env)

    def test_reply_producer_and_service_fixed(self):
        for field in ("producer", "service"):
            with self.subTest(field):
                self.both_fail(self.mutate(lambda e, field=field: e.update({field: "artifacts"})), field)

    def test_reply_share_host_with_entry_url_refused(self):
        env = share_reply()
        env["data"]["artifact"]["entry_url"] = "https://s3.delo.sh/projects/bloodbank/x/y/index.html"
        self.both_fail(env, "entry_url is forbidden")

    def test_reply_share_host_needs_token_hash(self):
        env = share_reply()
        del env["data"]["artifact"]["share_token_sha256"]
        self.both_fail(env, "share_token_sha256")

    def test_reply_private_host_refuses_every_url_field(self):
        for key, value in (
            ("entry_url", "https://s3.delo.sh/artifact-private/bloodbank/x/index.html"),
            ("url_date", "2026-12-04"),
            ("share_token_sha256", SHA_A),
        ):
            with self.subTest(key=key):
                env = private_reply()
                env["data"]["artifact"][key] = value
                self.both_fail(env, key)

    def test_reply_private_host_refuses_indexes(self):
        env = private_reply()
        env["data"]["indexes"] = {
            "date_index_url": "https://s3.delo.sh/projects/bloodbank/2026-12-04/index-0a1b2c3d4e5f6a7b.html",
            "project_index_url": "https://s3.delo.sh/projects/bloodbank/index-0a1b2c3d4e5f6a7b.html",
        }
        self.both_fail(env, "indexes")

    def test_reply_private_host_refuses_video_kinds(self):
        for kind in ("video", "gallery"):
            with self.subTest(kind=kind):
                env = private_reply()
                env["data"]["artifact"]["kind"] = kind
                self.both_fail(env)

    def test_reply_projects_host_rules(self):
        self.both_fail(self.mutate(lambda e: e["data"]["artifact"].pop("entry_url")), "entry_url is required")
        self.both_fail(self.mutate(lambda e: e["data"]["artifact"].pop("url_date")), "url_date is required")
        self.both_fail(self.mutate(lambda e: e["data"]["artifact"].update(share_token_sha256=SHA_A)), "only for host")

    def test_share_url_in_reply_refused(self):
        for url in (
            "https://s3.delo.sh/share/0123456789abcdef/x/index.html",
            "https://S3.DELO.SH/SHARE/0123456789abcdef/x/index.html",
            "https://minio.delo.sh/share/abc/x/",
            "https://s3.delo.sh/projects/x/y?X-Amz-Signature=abc",
        ):
            with self.subTest(url=url):
                env = self.mutate(
                    lambda e, url=url: e["data"].update(
                        state="failed", error={"code": "leak", "message": f"stored at {url}", "retryable": True}
                    ),
                    "failed",
                )
                self.contract_fails(env, "share-bucket URL")
                env = self.mutate(lambda e, url=url: e["data"]["artifact"].update(entry_url=url))
                self.contract_fails(env, "share-bucket URL")

    def test_share_token_key_in_reply_refused(self):
        for state, where in (("published", ("data", "artifact")), ("published", ("data",))):
            env = reply(state)
            node = env
            for key in where:
                node = node[key]
            node["share_token"] = "0123456789abcdef0123456789abcdef"
            self.both_fail(env)

    def test_share_token_key_in_reply_has_a_named_message(self):
        env = reply("published")
        env["data"]["artifact"]["share_token"] = "0" * 32
        self.contract_fails(env, "unknown keys")  # shape gate names it first; the scan backs it up
        from core.validate import _project_refuse_share_token_key

        with self.assertRaises(ContractViolation) as cm:
            _project_refuse_share_token_key(env["data"], "data")
        self.assertIn("share_token", str(cm.exception))

    def test_url_changed_only_with_an_r2_video_artifact(self):
        for state in ("published", "accepted"):
            with self.subTest(state=state):
                self.both_fail(self.mutate(lambda e: e["data"].update(url_changed=True), state), "url_changed")
        env = self.mutate(lambda e: e["data"].update(url_changed=True), "rejected")
        self.both_fail(env, "url_changed")  # no artifact at all
        env = share_reply()
        env["data"]["url_changed"] = True
        self.both_fail(env, "url_changed")

    def test_reply_video_host_and_kinds_must_agree(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(host="r2-video"))  # a page on r2-video
        self.both_fail(env, "r2-video")
        for kind in ("video", "gallery"):
            env = self.mutate(lambda e, kind=kind: e["data"]["artifact"].update(kind=kind))  # a video on minio
            self.both_fail(env, "r2-video")

    def test_state_rules(self):
        for state in ("accepted", "superseded", "published", "duplicate"):
            with self.subTest(state=state, rule="artifact required"):
                self.both_fail(self.mutate(lambda e: e["data"].pop("artifact"), state), "artifact")
        for state in ("published", "duplicate"):
            with self.subTest(state=state, rule="event_ids required"):
                self.both_fail(self.mutate(lambda e: e["data"].pop("event_ids"), state), "event_ids")
            with self.subTest(state=state, rule="event_ids not empty"):
                self.both_fail(self.mutate(lambda e: e["data"].update(event_ids=[]), state))
        for state in ("accepted", "superseded", "rejected", "failed"):
            with self.subTest(state=state, rule="event_ids forbidden"):
                self.both_fail(self.mutate(lambda e: e["data"].update(event_ids=[str(uuid.uuid4())]), state), "event_ids")
        for state in ("rejected", "failed"):
            with self.subTest(state=state, rule="error required"):
                self.both_fail(self.mutate(lambda e: e["data"].pop("error"), state), "error")
        for state in ("accepted", "published", "duplicate", "superseded"):
            with self.subTest(state=state, rule="error forbidden"):
                env = self.mutate(
                    lambda e: e["data"].update(error={"code": "x", "message": "m", "retryable": False}), state
                )
                self.both_fail(env, "error")

    def test_rejected_is_permanent(self):
        env = self.mutate(lambda e: e["data"]["error"].update(retryable=True), "rejected")
        self.both_fail(env, "permanent")
        self.ok(self.mutate(lambda e: e["data"]["error"].update(retryable=True), "failed"))

    def test_unknown_state(self):
        self.both_fail(self.mutate(lambda e: e["data"].update(state="done")), "state")
        self.both_fail(self.mutate(lambda e: e["data"].pop("state")), "state")

    def test_reply_artifact_id_and_key_must_recompute(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(artifact_id=str(uuid.uuid4())))
        self.contract_fails(env, "artifact_id")
        env = self.mutate(lambda e: e["data"].update(idempotency_key=str(uuid.uuid4())))
        self.contract_fails(env, "idempotency_key must recompute")

    def test_reply_key_includes_share_token_hash(self):
        env = share_reply()
        self.ok(env)
        env["data"]["artifact"]["share_token_sha256"] = SHA_A  # artifact_id/key no longer match
        self.contract_fails(env, "artifact_id")

    def test_share_reply_of_a_location_another_project_published_keeps_the_senders_key(self):
        """DW-21: a share URL is one location whichever project sends, so the reply names the location's
        artifact id (the first project's slug, in the ordering_key) and the SENDING command's own key."""
        env = load("reply.share.claimed")
        self.assertEqual(env["ordering_key"], "project:alpha")
        self.ok(env)
        # the id is still recomputed: it must be made of the slug the reply names
        env["ordering_key"] = "project:bloodbank"
        self.contract_fails(env, "artifact_id")
        # the key of a share reply is not recomputed (the sender's slug is not in the reply) ...
        env = load("reply.share.claimed")
        env["data"]["idempotency_key"] = str(uuid.uuid4())
        self.ok(env)
        # ... but every other host's key still is
        env = self.mutate(lambda e: e["data"].update(idempotency_key=str(uuid.uuid4())))
        self.contract_fails(env, "idempotency_key must recompute")

    def test_reply_without_artifact_does_not_recompute(self):
        self.ok(reply("rejected"))

    def test_indexes_only_for_projects_host(self):
        env = share_reply()
        env["data"]["indexes"] = reply("published")["data"]["indexes"]
        self.both_fail(env, "indexes")
        env = self.mutate(lambda e: e["data"]["indexes"].pop("date_index_url"))
        self.both_fail(env, "date_index_url")
        env = self.mutate(lambda e: e["data"]["indexes"].update(date_index_url="http://s3.delo.sh/x"))
        self.both_fail(env, "date_index_url")

    def test_error_shape(self):
        env = self.mutate(lambda e: e["data"]["error"].update(code="Bad-Code"), "failed")
        self.both_fail(env, "code")
        env = self.mutate(lambda e: e["data"]["error"].update(message=""), "failed")
        self.both_fail(env, "message")
        env = self.mutate(lambda e: e["data"]["error"].update(retryable="yes"), "failed")
        self.both_fail(env, "retryable")
        env = self.mutate(lambda e: e["data"]["error"].update(extra=1), "failed")
        self.both_fail(env, "unknown keys")

    def test_reply_ordering_key_is_the_only_slug_carrier(self):
        env = self.mutate(lambda e: e.update(ordering_key="project:other"))
        self.contract_fails(env, "artifact_id")  # recomputed under the bucket's slug
        env = self.mutate(lambda e: e.update(ordering_key="thread:abc"))
        self.both_fail(env, "ordering_key")
        env = self.mutate(lambda e: e["data"].update(project={"slug": "bloodbank", "name": "bloodbank"}))
        self.both_fail(env, "unknown keys")

    def test_reply_shapes(self):
        art = lambda e: e["data"]["artifact"]  # noqa: E731
        cases = {
            "schema_version": lambda e: e["data"].update(schema_version=2),
            "command_id": lambda e: e["data"].update(command_id="nope"),
            "idempotency_key": lambda e: e["data"].update(idempotency_key="nope"),
            "event_ids item": lambda e: e["data"].update(event_ids=["nope"]),
            "file_count 0": lambda e: art(e).update(file_count=0),
            "file_count 2001": lambda e: art(e).update(file_count=2001),
            "bytes_total negative": lambda e: art(e).update(bytes_total=-1),
            "manifest bad": lambda e: art(e).update(manifest_sha256="zz"),
            "artifact_id bad": lambda e: art(e).update(artifact_id="nope"),
            "name bad": lambda e: art(e).update(name="Bad Name"),
            "kind bad": lambda e: art(e).update(kind="deck"),
            "host bad": lambda e: art(e).update(host="elsewhere"),
            "entry_url http": lambda e: art(e).update(entry_url="http://s3.delo.sh/x"),
            "entry_url long": lambda e: art(e).update(entry_url="https://s3.delo.sh/" + "a" * 2048),
            "url_date bad": lambda e: art(e).update(url_date="2026-1-1"),
            "artifact extra": lambda e: art(e).update(extra=1),
            "data extra": lambda e: e["data"].update(extra=1),
        }
        for label, fn in cases.items():
            with self.subTest(label):
                env = self.mutate(fn)
                with self.assertRaises(ContractViolation):
                    assert_contract(env)
                self.schema_fails(env)

    def test_absolute_path_in_reply_refused(self):
        env = self.mutate(
            lambda e: e["data"].update(error={"code": "x", "message": "wrote /home/delorenj/x", "retryable": True}),
            "failed",
        )
        self.both_fail(env, "absolute filesystem path")


def video_reply_rebound(env: dict) -> dict:
    """A video reply's artifact_id (the location; the key needs the options, so it is left alone)."""
    art = env["data"]["artifact"]
    art["artifact_id"] = str(
        uuid.uuid5(
            validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE,
            project_artifact_location(art["host"], "bloodbank", None, art["name"]),
        )
    )
    return env


def with_files(env: dict, files: list) -> dict:
    env["data"]["artifact"]["files"] = files
    return env


def staged(path: str, tag: str, media_type: str = "video/mp4") -> dict:
    sha = hashlib.sha256(tag.encode()).hexdigest()
    return {"path": path, "sha256": sha, "bytes": 10, "media_type": media_type, "ref": "sha256:" + sha}


class VideoContract(Gates):
    """Story 3.1 (AD-4a, AD-5): kinds video and gallery on host r2-video."""

    def mut(self, fn, base=video_cmd):
        env = base()
        fn(env)
        return rebind(env)

    # ---- positive

    def test_video_and_gallery_fixtures_pass_both_gates(self):
        for name, kind in (("command.video", "video"), ("command.gallery", "gallery")):
            with self.subTest(name):
                env = load(name)
                self.assertEqual(env["data"]["artifact"]["kind"], kind)
                self.assertEqual(env["id"], env["command_id"])
                self.assertNotIn("url_date", env["data"]["artifact"])
                self.assertNotIn("share_token", env["data"]["artifact"])
                self.assertNotIn("title", env["data"]["artifact"])
                self.ok(env)
                for file in env["data"]["artifact"]["files"]:
                    self.assertIn("ref", file)
                    self.assertNotIn("inline", file)

    def test_host_is_derived_r2_video_for_internal_video_and_gallery(self):
        self.assertEqual(project_artifact_create_host(video_cmd()["data"]["artifact"]), "r2-video")
        self.assertEqual(project_artifact_create_host(gallery_cmd()["data"]["artifact"]), "r2-video")
        self.assertEqual(project_artifact_create_host(inline_cmd()["data"]["artifact"]), "minio-projects")
        self.assertEqual(project_artifact_create_host(share_cmd()["data"]["artifact"]), "minio-share")

    def test_key_formula_is_source_manifest_plus_options(self):
        for env in (video_cmd(), gallery_cmd()):
            art = env["data"]["artifact"]
            video = {k: v for k, v in art["video"].items() if k != "token_source"}
            options = {"video": video}
            if art["kind"] == "gallery":
                options["items"] = art["items"]
            blob = json.dumps(options, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            options_sha = hashlib.sha256(blob).hexdigest()
            self.assertEqual(project_artifact_video_options_sha256(art), options_sha)
            expected = uuid.uuid5(
                validate.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE,
                f"r2-video|bloodbank||{art['name']}|{art['manifest_sha256']}|{options_sha}",
            )
            self.assertEqual(env["idempotency_key"], str(expected))

    def test_key_covers_source_and_every_option(self):
        base = video_cmd()["idempotency_key"]

        def poster_at(e):
            e["data"]["artifact"]["video"]["poster"] = {"at_seconds": 12.5}
            e["data"]["artifact"]["files"].pop(1)

        def source_sha(e):
            e["data"]["artifact"]["files"][0].update(sha256="d" * 64, ref="sha256:" + "d" * 64)

        cases = {
            "source sha": source_sha,
            "title": lambda e: e["data"]["artifact"]["video"].update(title="Another title"),
            "description": lambda e: e["data"]["artifact"]["video"].update(description="more"),
            "poster": poster_at,
            "token": lambda e: e["data"]["artifact"]["video"].update(token="b" * 32),
            "indexable": lambda e: e["data"]["artifact"]["video"].update(indexable=True),
            "burn_title": lambda e: e["data"]["artifact"]["video"].update(burn_title=True),
            "encode": lambda e: e["data"]["artifact"]["video"].update(encode="never"),
            "name": lambda e: e["data"]["artifact"].update(name="other-name"),
        }
        for label, fn in cases.items():
            with self.subTest(label):
                env = self.mut(fn)
                self.assertNotEqual(env["idempotency_key"], base)
                self.ok(env)

    def test_gallery_key_covers_the_items(self):
        base = gallery_cmd()["idempotency_key"]
        for label, fn in (
            ("label", lambda e: e["data"]["artifact"]["items"][1].update(label="Take C")),
            ("notes", lambda e: e["data"]["artifact"]["items"][1].update(notes="new")),
            ("order", lambda e: e["data"]["artifact"].update(
                items=e["data"]["artifact"]["items"][::-1], entry="take-b.mp4")),
        ):
            with self.subTest(label):
                env = self.mut(fn, gallery_cmd)
                self.assertNotEqual(env["idempotency_key"], base)
                self.ok(env)

    def test_token_source_is_provenance_not_part_of_the_key(self):
        base = video_cmd()
        for source in ("existing", "minted", "explicit"):
            with self.subTest(source):
                env = self.mut(lambda e, source=source: e["data"]["artifact"]["video"].update(token_source=source))
                self.assertEqual(env["idempotency_key"], base["idempotency_key"])
                self.ok(env)

    def test_optional_video_fields_may_be_omitted(self):
        def lean(e):
            video = e["data"]["artifact"]["video"]
            for key in ("description", "poster", "captions", "indexable", "burn_title", "encode"):
                video.pop(key, None)
            e["data"]["artifact"]["files"] = e["data"]["artifact"]["files"][:1]

        self.ok(self.mut(lean))

    def test_caption_language_is_optional_bcp47_and_part_of_the_key(self):
        """DW-28: video.captions.lang. Absent keeps today's key (the page says en/English); a tag moves it."""
        base = video_cmd()
        self.assertNotIn("lang", base["data"]["artifact"]["video"]["captions"])
        fixture = load("command.video-lang")
        self.ok(fixture)
        self.assertEqual(fixture["data"]["artifact"]["video"]["captions"]["lang"], "pt-BR")
        self.assertNotEqual(fixture["idempotency_key"], base["idempotency_key"])
        for lang in ("en", "es", "fil", "pt-BR", "zh-Hant-TW", "sr-Latn-RS", "de-CH-1996", "en-x-private"):
            with self.subTest(lang):
                env = self.mut(lambda e, lang=lang: e["data"]["artifact"]["video"]["captions"].update(lang=lang))
                self.ok(env)
                self.assertNotEqual(env["idempotency_key"], base["idempotency_key"])

    def test_poster_by_frame_time(self):
        for at in (0, 12.5, 86400):
            with self.subTest(at=at):
                def fn(e, at=at):
                    e["data"]["artifact"]["video"]["poster"] = {"at_seconds": at}
                    e["data"]["artifact"]["files"].pop(1)

                self.ok(self.mut(fn))

    def test_fact_id_covers_outputs_not_the_key(self):
        """Two video commands with different keys and the same output manifest share one fact id."""
        a = video_cmd()
        b = self.mut(lambda e: e["data"]["artifact"]["video"].update(title="Retitled"))
        self.assertNotEqual(a["idempotency_key"], b["idempotency_key"])
        fact = video_fact()
        art = fact["data"]["artifact"]
        self.assertEqual(art["host"], "r2-video")
        self.assertEqual(project_artifact_published_ids(fact["data"]), (art["artifact_id"], fact["id"]))
        self.assertEqual(fact["causationid"], a["command_id"])
        # the id is a function of the OUTPUT manifest: it is neither command's key
        self.assertNotIn(fact["id"], (a["idempotency_key"], b["idempotency_key"]))
        self.assertNotEqual(art["manifest_sha256"], a["data"]["artifact"]["manifest_sha256"])
        self.ok(fact)
        self.assertEqual(
            project_artifact_manifest_sha256(art["files"]), art["manifest_sha256"]
        )
        # same outputs, different command: same fact id
        again = copy.deepcopy(fact)
        again["causationid"] = b["command_id"]
        self.assertEqual(project_artifact_published_ids(again["data"])[1], fact["id"])

    def test_video_reply_passes_both_gates_and_recomputes_artifact_id(self):
        env = video_reply()
        art = env["data"]["artifact"]
        self.assertTrue(env["data"]["url_changed"])
        self.assertEqual(art["host"], "r2-video")
        self.assertEqual(art["manifest_sha256"], video_cmd()["data"]["artifact"]["manifest_sha256"])
        self.assertEqual(env["data"]["idempotency_key"], video_cmd()["idempotency_key"])
        self.assertEqual(env["data"]["event_ids"], [video_fact()["id"]])
        self.assertEqual(art["artifact_id"], video_fact()["data"]["artifact"]["artifact_id"])
        self.ok(env)
        env["data"]["artifact"]["artifact_id"] = str(uuid.uuid4())
        self.contract_fails(env, "artifact_id")

    def test_video_reply_states_and_url_changed_false(self):
        for state in ("accepted", "published", "duplicate", "superseded"):
            with self.subTest(state):
                env = video_reply()
                env["data"]["state"] = state
                if state in ("accepted", "superseded"):
                    del env["data"]["event_ids"]
                self.ok(env)
        env = video_reply()
        env["data"]["url_changed"] = False
        self.ok(env)
        env = video_reply()
        del env["data"]["url_changed"]
        self.ok(env)

    def test_gallery_reply(self):
        env = video_reply()
        env["data"]["artifact"].update(kind="gallery", name="contract-probe-gallery",
                                       entry_url="https://v.delo.sh/" + "5d1e0b97c4a3f862" + "/contract-probe-gallery")
        self.ok(video_reply_rebound(env))

    # ---- negative: the command

    def test_inline_bytes_refused(self):
        for base in (video_cmd, gallery_cmd):
            with self.subTest(base.__name__):
                def fn(e):
                    f = e["data"]["artifact"]["files"][0]
                    f.pop("ref")
                    f["inline"] = {"encoding": "utf8", "data": "x"}

                self.both_fail(self.mut(fn, base), "ref")

    def test_external_video_and_gallery_refused(self):
        for base in (video_cmd, gallery_cmd):
            with self.subTest(base.__name__):
                def fn(e):
                    art = e["data"]["artifact"]
                    art.update(audience="external", share_token="0" * 32)

                env = self.mut(fn, base)
                self.both_fail(env, "external video")

    def test_missing_or_bad_token_and_token_source(self):
        video = lambda e: e["data"]["artifact"]["video"]  # noqa: E731
        cases = {
            "token missing": lambda e: video(e).pop("token"),
            "token_source missing": lambda e: video(e).pop("token_source"),
            "token_source random": lambda e: video(e).update(token_source="random"),
            "token_source null": lambda e: video(e).update(token_source=None),
            "token short": lambda e: video(e).update(token="a" * 15),
            "token long": lambda e: video(e).update(token="a" * 65),
            "token upper": lambda e: video(e).update(token="A" * 32),
            "token non-hex": lambda e: video(e).update(token="g" * 32),
            "token null": lambda e: video(e).update(token=None),
            "title missing": lambda e: video(e).pop("title"),
            "title empty": lambda e: video(e).update(title=""),
            "title 301": lambda e: video(e).update(title="t" * 301),
            "description 1001": lambda e: video(e).update(description="d" * 1001),
            "encode unknown": lambda e: video(e).update(encode="sometimes"),
            "indexable string": lambda e: video(e).update(indexable="yes"),
            "burn_title string": lambda e: video(e).update(burn_title=1),
            "video extra key": lambda e: video(e).update(surprise=1),
            "video missing": lambda e: e["data"]["artifact"].pop("video"),
            "video null": lambda e: e["data"]["artifact"].update(video=None),
            "poster neither": lambda e: video(e).update(poster={}),
            "poster both": lambda e: video(e).update(poster={"ref": video(e)["poster"]["ref"], "at_seconds": 1}),
            "poster extra": lambda e: video(e)["poster"].update(surprise=1),
            "poster at negative": lambda e: video(e).update(poster={"at_seconds": -1}),
            "poster at 86401": lambda e: video(e).update(poster={"at_seconds": 86401}),
            "poster at bool": lambda e: video(e).update(poster={"at_seconds": True}),
            "poster at string": lambda e: video(e).update(poster={"at_seconds": "5"}),
            "poster ref shape": lambda e: video(e).update(poster={"ref": "sha256:abc"}),
            "captions empty": lambda e: video(e).update(captions={}),
            "captions extra": lambda e: video(e)["captions"].update(surprise=1),
            "captions ref shape": lambda e: video(e).update(captions={"ref": "nope"}),
            "captions lang empty": lambda e: video(e)["captions"].update(lang=""),
            "captions lang one letter": lambda e: video(e)["captions"].update(lang="e"),
            "captions lang digits": lambda e: video(e)["captions"].update(lang="12"),
            "captions lang underscore": lambda e: video(e)["captions"].update(lang="pt_BR"),
            "captions lang space": lambda e: video(e)["captions"].update(lang="en US"),
            "captions lang trailing dash": lambda e: video(e)["captions"].update(lang="en-"),
            "captions lang quote": lambda e: video(e)["captions"].update(lang='en"><b'),
            "captions lang subtag 9": lambda e: video(e)["captions"].update(lang="en-abcdefghi"),
            "captions lang 36": lambda e: video(e)["captions"].update(lang="en-" + "-".join(["abcd"] * 7)[:33]),
            "captions lang null": lambda e: video(e)["captions"].update(lang=None),
            "captions lang number": lambda e: video(e)["captions"].update(lang=5),
        }
        for label, fn in cases.items():
            with self.subTest(label):
                self.both_fail(self.mut(fn))

    def test_title_url_date_and_share_token_refused_on_video_and_gallery(self):
        for base in (video_cmd, gallery_cmd):
            for key, value in (("title", "t"), ("url_date", "2026-12-04"), ("share_token", "0" * 32)):
                with self.subTest(base.__name__, key=key):
                    self.both_fail(self.mut(lambda e, key=key, value=value: e["data"]["artifact"].update({key: value}), base), key)

    def test_video_files_are_exactly_source_plus_referenced_poster_and_captions(self):
        # a poster/captions ref that names no files[] entry
        env = self.mut(lambda e: e["data"]["artifact"]["video"].update(poster={"ref": "sha256:" + SHA_B}))
        self.contract_fails(env, "poster.ref")
        env = self.mut(lambda e: e["data"]["artifact"]["video"].update(captions={"ref": "sha256:" + SHA_B}))
        self.contract_fails(env, "captions.ref")
        # a poster ref that names the entry itself
        env = self.mut(lambda e: e["data"]["artifact"]["video"].update(
            poster={"ref": e["data"]["artifact"]["files"][0]["ref"]}))
        self.contract_fails(env, "poster.ref")
        # one file cannot be both poster and captions
        env = self.mut(lambda e: e["data"]["artifact"]["video"].update(
            captions={"ref": e["data"]["artifact"]["video"]["poster"]["ref"]}))
        self.contract_fails(env, "two different files")
        # an unreferenced extra file
        env = self.mut(lambda e: e["data"]["artifact"]["files"].append(staged("extra.bin", "extra", "application/octet-stream")))
        self.contract_fails(env, "unreferenced")
        # poster by time but a poster image still shipped
        env = self.mut(lambda e: e["data"]["artifact"]["video"].update(poster={"at_seconds": 3}))
        self.contract_fails(env, "unreferenced")
        # a referenced file that was dropped
        env = self.mut(lambda e: e["data"]["artifact"]["files"].pop(2))
        self.contract_fails(env, "captions.ref")

    def test_video_refuses_items(self):
        env = self.mut(lambda e: e["data"]["artifact"].update(items=gallery_cmd()["data"]["artifact"]["items"]))
        self.both_fail(env, "items")

    def test_gallery_items_must_match_files_and_entry(self):
        art = lambda e: e["data"]["artifact"]  # noqa: E731

        def one_item(e):
            art(e)["items"] = art(e)["items"][:1]
            art(e)["files"] = art(e)["files"][:1]

        def twenty_seven(e):
            files = [staged(f"v{i}.mp4", f"v{i}") for i in range(27)]
            art(e).update(files=files, entry="v0.mp4",
                          items=[{"path": f["path"], "label": f"L{i}"} for i, f in enumerate(files)])

        def twenty_six(e):
            files = [staged(f"v{i}.mp4", f"v{i}") for i in range(26)]
            art(e).update(files=files, entry="v0.mp4",
                          items=[{"path": f["path"], "label": f"L{i}"} for i, f in enumerate(files)])

        self.ok(self.mut(twenty_six, gallery_cmd))
        self.both_fail(self.mut(one_item, gallery_cmd), "items")
        self.both_fail(self.mut(twenty_seven, gallery_cmd), "items")
        cases = {
            "entry is not items[0]": (lambda e: art(e).update(entry="take-b.mp4"), "items[0]"),
            "item path not in files": (lambda e: art(e)["items"][1].update(path="ghost.mp4"), "exactly the set"),
            "file without an item": (lambda e: art(e)["files"].append(staged("c.mp4", "c")), "exactly the set"),
            "duplicate item path": (lambda e: art(e)["items"][1].update(path="take-a.mp4"), "unique"),
            "item path escape": (lambda e: art(e)["items"][1].update(path="../x.mp4"), "path"),
        }
        for label, (fn, needle) in cases.items():
            with self.subTest(label):
                env = self.mut(fn, gallery_cmd)
                self.contract_fails(env, needle)
        self.schema_fails(self.mut(cases["item path escape"][0], gallery_cmd))

    def test_gallery_items_shape(self):
        item = lambda e: e["data"]["artifact"]["items"][1]  # noqa: E731
        cases = {
            "label missing": lambda e: item(e).pop("label"),
            "label empty": lambda e: item(e).update(label=""),
            "label 121": lambda e: item(e).update(label="l" * 121),
            "notes 1001": lambda e: item(e).update(notes="n" * 1001),
            "item extra": lambda e: item(e).update(surprise=1),
            "path missing": lambda e: item(e).pop("path"),
            "items not list": lambda e: e["data"]["artifact"].update(items={}),
            "items missing": lambda e: e["data"]["artifact"].pop("items"),
        }
        for label, fn in cases.items():
            with self.subTest(label):
                self.both_fail(self.mut(fn, gallery_cmd))
        env = self.mut(lambda e: item(e).update(label="l" * 120, notes="n" * 1000), gallery_cmd)
        self.ok(env)
        env = self.mut(lambda e: item(e).update(notes=""), gallery_cmd)
        self.ok(env)

    def test_gallery_video_carries_no_poster_captions_or_burn_title(self):
        for key, value in (("poster", {"at_seconds": 1}), ("captions", {"ref": "sha256:" + SHA_A}), ("burn_title", True)):
            with self.subTest(key):
                env = self.mut(lambda e, key=key, value=value: e["data"]["artifact"]["video"].update({key: value}), gallery_cmd)
                self.both_fail(env, key)

    def test_absolute_path_in_video_metadata_refused(self):
        for fn in (
            lambda e: e["data"]["artifact"]["video"].update(title="from /home/delorenj/talk"),
            lambda e: e["data"]["artifact"]["video"].update(description="at /tmp/x/y"),
        ):
            self.both_fail(self.mut(fn), "absolute filesystem path")
        env = self.mut(lambda e: e["data"]["artifact"]["items"][0].update(label="/home/x/y"), gallery_cmd)
        self.both_fail(env, "absolute filesystem path")

    def test_the_idempotency_key_must_be_the_video_formula(self):
        env = video_cmd()
        env["idempotency_key"] = project_artifact_idempotency_key(
            "r2-video", "bloodbank", None, env["data"]["artifact"]["name"], env["data"]["artifact"]["manifest_sha256"]
        )  # the page/file shortcut: no options
        self.contract_fails(env, "idempotency_key")
        env = video_cmd()
        env["idempotency_key"] = str(uuid.uuid4())
        self.contract_fails(env, "idempotency_key")

    def test_stdlib_gate_refuses_unhashable_video_values(self):
        for fn in (
            lambda e: e["data"]["artifact"]["video"].update(token_source=[]),
            lambda e: e["data"]["artifact"]["video"].update(encode={}),
            lambda e: e["data"]["artifact"]["video"].update(token=[]),
        ):
            with self.assertRaises(ContractViolation):
                assert_contract(self.mut(fn))

    # ---- negative: the reply

    def reply_mut(self, fn):
        env = video_reply()
        fn(env)
        return env

    def test_bad_video_replies(self):
        art = lambda e: e["data"]["artifact"]  # noqa: E731
        env = reply("published")  # url_changed on a minio-projects reply
        env["data"]["url_changed"] = True
        self.both_fail(env, "url_changed")
        self.both_fail(self.reply_mut(lambda e: art(e).pop("entry_url")), "entry_url is required")
        self.both_fail(self.reply_mut(lambda e: art(e).update(url_date="2026-12-04")), "url_date")
        self.both_fail(self.reply_mut(lambda e: art(e).update(share_token_sha256=SHA_A)), "share_token_sha256")
        self.both_fail(self.reply_mut(lambda e: e["data"].update(url_changed="yes")), "url_changed")
        env = self.reply_mut(lambda e: e["data"].update(indexes=reply("published")["data"]["indexes"]))
        self.both_fail(env, "indexes")

    def test_video_reply_entry_url_must_end_with_token_and_name(self):
        art = lambda e: e["data"]["artifact"]  # noqa: E731
        good = art(video_reply())["entry_url"]
        name = art(video_reply())["name"]
        for bad in (
            f"https://v.delo.sh/{name}",
            f"https://v.delo.sh/nothex0123456789ab/{name}",
            f"https://v.delo.sh/abc/{name}",
            f"https://v.delo.sh/{'a' * 65}/{name}",
            f"{good}?x=1",
            f"{good}#frag",
            f"{good}/index.html",
            "http://v.delo.sh/7e2c4f9a0b1d3856/" + name,
        ):
            with self.subTest(url=bad):
                self.both_fail(self.reply_mut(lambda e, bad=bad: art(e).update(entry_url=bad)))
        # the schema cannot see the artifact name; the stdlib gate binds it
        env = self.reply_mut(lambda e: art(e).update(entry_url="https://v.delo.sh/7e2c4f9a0b1d3856/other-name"))
        self.contract_fails(env, "entry_url")

    def test_video_reply_unknown_kind_and_host_forms(self):
        art = lambda e: e["data"]["artifact"]  # noqa: E731
        self.both_fail(self.reply_mut(lambda e: art(e).update(kind="page")), "r2-video")
        self.both_fail(self.reply_mut(lambda e: art(e).update(host="minio-share", kind="video")))
        self.both_fail(self.reply_mut(lambda e: art(e).update(extra=1)), "unknown keys")


class VideoFixturesAgree(Gates):
    def test_video_fact_fixture_matches_the_reply_and_command(self):
        fact, rep, cmd = video_fact(), video_reply(), video_cmd()
        self.assertEqual(fact["causationid"], cmd["command_id"])
        self.assertEqual(rep["causationid"], cmd["command_id"])
        self.assertEqual(fact["correlationid"], cmd["correlationid"])
        self.assertEqual(fact["data"]["artifact"]["entry_url"], rep["data"]["artifact"]["entry_url"])
        self.assertEqual(fact["data"]["origin"]["tool"], cmd["data"]["origin"]["tool"])


class Hygiene(Gates):
    def test_command_never_accepted_as_event_kind(self):
        env = inline_cmd()
        env["kind"] = "event"
        env["subject"] = "bloodbank.evt.project.artifact.create"
        with self.assertRaises(ContractViolation):
            assert_contract(env)

    def test_no_contract_version_token(self):
        self.assertEqual(TYPE.count("."), 3)
        self.assertNotRegex(TYPE, r"\.v\d")

    def test_message_has_no_credentials(self):
        # Only the command carries the token; nothing derived from it is a link.
        for name in ("create.reply.published", "create.reply.accepted", "create.reply.rejected", "published.service"):
            raw = (FIXTURES / f"project.artifact.{name}.json").read_text()
            self.assertNotIn("share_token", raw)
            self.assertNotIn("/share/", raw)


if __name__ == "__main__":
    unittest.main()
