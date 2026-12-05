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
    project_artifact_location,
    project_artifact_manifest_sha256,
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


def reply(state: str = "published") -> dict:
    return load(f"reply.{state}")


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

    def test_share_token_shape(self):
        for bad in ("abc", "g" * 32, "A" * 32, "a" * 65, "a" * 15):
            with self.subTest(token=bad):
                env = self.mutate(lambda e, bad=bad: e["data"]["artifact"].update(share_token=bad), share_cmd)
                self.both_fail(env, "share_token")

    def test_private_audience_refused_until_story_5_1(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(audience="private"))
        self.both_fail(env, "5.1")

    def test_video_and_gallery_refused_until_story_3_1(self):
        for kind in ("video", "gallery"):
            with self.subTest(kind=kind):
                env = self.mutate(lambda e, kind=kind: e["data"]["artifact"].update(kind=kind))
                self.both_fail(env, "3.1")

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

    def test_video_and_items_fields_refused_until_story_3_1(self):
        for key, value in (("video", {"title": "t"}), ("items", [])):
            with self.subTest(key=key):
                env = self.mutate(lambda e, key=key, value=value: e["data"]["artifact"].update({key: value}))
                self.both_fail(env, "3.1")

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

    def test_url_changed_refused_until_story_3_1(self):
        env = self.mutate(lambda e: e["data"].update(url_changed=True))
        self.both_fail(env, "3.1")

    def test_reply_video_host_and_kinds_refused_until_story_3_1(self):
        env = self.mutate(lambda e: e["data"]["artifact"].update(host="r2-video"))
        self.both_fail(env, "3.1")
        for kind in ("video", "gallery"):
            env = self.mutate(lambda e, kind=kind: e["data"]["artifact"].update(kind=kind))
            self.both_fail(env, "3.1")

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
