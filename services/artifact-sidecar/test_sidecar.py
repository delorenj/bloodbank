#!/usr/bin/env python3
"""Project artifact sidecar + vault projector adversarial test suite.

Stdlib unittest (repo constraint: no pytest in this environment). Organized
by the defect classes the parent review demanded regression cover for:

  SchemaTests          canonical schema + invariants, negative probes
  DiscoveryTests       producer shapes; narrow qualification; no binary
                       fabrication; denylist; thread-scoped mermaid identity;
                       delivered-marker only with explicit producer intent
  PathSafetyTests      traversal, symlink escapes (checked on ORIGINAL
                       components), denied fragments, allowlist
  StoreTests           strict sha refs (traversal/uppercase refused), safe
                       fd walks, bounded reads, corrupt preexisting blob
                       refused, no-clobber writes, private perms, dir fsync
  PipelineTests        publish (enqueued vs published semantics), duplicate
                       replay, stale-replay cannot revert revision, revision
                       chain, hold flow with hold_id, worktree attribution,
                       outbox retry/bound/backoff/exhaustion/retry-CLI,
                       crash-restart atomicity, idle-timer semantics
  ProjectorTests       full-schema pre-validation, deadletter on malformed,
                       durable unmapped holds (not RAM), date folders from
                       source-event time in the configured tz, deterministic
                       collision suffixes with ACTUAL path recorded, no
                       overwrite at any race, crash-after-file-before-DB
                       replay, render digest/length validation + extension
                       by media type, symlink defense in every component,
                       status nonzero on unresolved holds
  RegistryTests        deepest repo wins, planned+ok indexed, broken index
                       excluded, payload validation, slug/name consistency
  WorktreeTests        git common-dir attribution: worktree of enrolled repo
                       attributes to that repo, never the umbrella; foreign
                       nested repo is held

FakeTransportTests (same file) drive main.Runtime against an in-memory fake
JetStream, proving the ack/nak/drain/idle-retry contract end to end.

Run: python3 services/artifact-sidecar/test_sidecar.py
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import sqlite3
import stat as stat_module
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]  # worktree root (services/<svc>/)
_HOOKS = HERE.parents[1] / "agent-hooks"
for _p in (str(HERE), str(_HOOKS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
os.environ.setdefault("BLOODBANK_SCHEMAS_DIR", str(REPO / "schemas"))

import artifact_lib
import discovery
from artifact_lib import (
    PathViolation,
    ProjectRegistry,
    RegistryError,
    StoreError,
    artifact_id_for,
    assert_readable_capture_path,
    denied_path,
    get_blob,
    put_blob,
    safe_resolve_under_root,
    sha256_bytes,
)
from sidecar import Disposition, Sidecar, SidecarState

sys.path.insert(0, str(REPO / "services" / "artifact-vault-projector"))
import main as projector_main  # noqa: E402

from core.validate import ContractViolation, validate_envelope  # noqa: E402


def registry_payload(tmp: Path, *, index_ok: bool = True) -> dict:
    return {
        "schema_version": 1,
        "projects": {
            "bb": {
                "name": "Bloodbank",
                "slug": "bb",
                "project_id": "bb",
                "repo_path": str(tmp / "repos" / "bb"),
            },
            "other": {
                "name": "Other Project",
                "slug": "other",
                "project_id": "other",
                "repo_path": str(tmp / "repos" / "other"),
            },
            "broken": {
                "name": "Broken Index",
                "slug": "broken",
                "project_id": "broken",
                "repo_path": str(tmp / "repos" / "broken"),
            },
        },
        "__registry_status": {
            "bb": {"status": "ok"},
            "other": {"status": "ok"},
            "broken": {"status": "error", "error": "manifest unreadable"},
        } if index_ok else {},
    }


def tool_completed_envelope(
    *,
    event_id: str | None = None,
    path: str | None = None,
    content: str | None = None,
    tool: str = "Write",
    outcome: str = "success",
    working_directory: str | None = None,
    time: str = "2026-10-16T20:11:00Z",
    delivered: bool = True,
    extra_data: dict | None = None,
) -> dict:
    arguments: dict = {}
    if path is not None:
        arguments["file_path"] = path
    if content is not None:
        arguments["content"] = content
    data: dict = {
        "invocation_id": "abc",
        "tool_call_id": "t1",
        "tool_name": tool,
        "outcome": outcome,
        "arguments": arguments,
        "working_directory": working_directory,
    }
    if delivered:
        # Default: the producer marked the write user-facing. Tests that
        # exercise THE GATE pass delivered=False and assert refusal.
        data["delivered"] = True
    if extra_data:
        data.update(extra_data)
    return {
        "specversion": "1.0",
        "id": event_id or str(uuid.uuid4()),
        "source": "urn:33god:agent:claude-code",
        "type": "bloodbank.agent.tool.completed",
        "subject": "bloodbank.evt.agent.tool.completed",
        "time": time,
        "correlationid": str(uuid.uuid4()),
        "causationid": None,
        "producer": "claude-code",
        "service": "claude-code",
        "domain": "agent",
        "kind": "event",
        "schemaref": "bloodbank.agent.tool.completed.v1",
        "actor": {
            "type": "agent_cli",
            "agent_id": "bloodbank.agent.claude",
            "cli": "claude",
            "provider": "anthropic",
            "model": None,
        },
        "ordering_key": "invocation:abc",
        "data": data,
    }


def turn_completed_envelope(
    *,
    event_id: str | None = None,
    reply_text: str | None = None,
    working_directory: str | None = None,
    time: str = "2026-10-16T21:00:00Z",
    thread_id: str = "thr-1",
    turn_id: str = "turn-9",
    extra_data: dict | None = None,
) -> dict:
    data: dict = {
        "thread_id": thread_id,
        "turn_id": turn_id,
        "outcome": "completed",
        "working_directory": working_directory,
    }
    if reply_text is not None:
        data["reply_text"] = reply_text
        data["reply_length"] = len(reply_text.encode())
    if extra_data:
        data.update(extra_data)
    return {
        "specversion": "1.0",
        "id": event_id or str(uuid.uuid4()),
        "source": "urn:33god:agent:hermes",
        "type": "bloodbank.conversation.turn.completed",
        "subject": "bloodbank.evt.conversation.turn.completed",
        "time": time,
        "correlationid": str(uuid.uuid4()),
        "causationid": None,
        "producer": "hermes-agent:test",
        "service": "hermes-hooks",
        "domain": "conversation",
        "kind": "event",
        "schemaref": "bloodbank.conversation.turn.completed.v1",
        "actor": {"type": "agent_cli", "agent_id": "bloodbank.agent.hermes", "cli": "hermes", "provider": None, "model": None},
        "ordering_key": f"thread:{thread_id}",
        "data": data,
    }


class Harness:
    """One temp world: registry, repos, sidecar state + store. Closes DBs."""

    def __init__(self, **sidecar_kwargs):
        # /tmp, not $TMPDIR: attribution resolves repo roots via git, and a
        # TMPDIR inside some other checkout (e.g. ~/.claude/tmp) would hijack it.
        self.tmp = Path(tempfile.mkdtemp(prefix="artifact-sidecar-test-", dir="/tmp"))
        (self.tmp / "repos" / "bb" / "docs").mkdir(parents=True)
        (self.tmp / "repos" / "other").mkdir(parents=True)
        (self.tmp / "repos" / "broken").mkdir(parents=True)
        self.registry_path = self.tmp / "registry.json"
        self.registry_path.write_text(json.dumps(registry_payload(self.tmp)))
        self.registry = ProjectRegistry.from_payload(json.loads(self.registry_path.read_text()))
        self.store = artifact_lib.ensure_store_root(self.tmp / "store")
        self.state = SidecarState(self.tmp / "state.sqlite3")
        self.sidecar = Sidecar(
            state=self.state, store_root=self.store, registry=self.registry, **sidecar_kwargs
        )
        # Every command the fake transport accepted, with its headers.
        self.sent: list[dict] = []
        self.sent_headers: list[dict] = []

    def drain(self) -> list[dict]:
        """Run the outbox drain against a fake transport; return the commands
        it accepted this call (a PubAck is not a terminal state)."""
        before = len(self.sent)

        async def send(envelope: dict, headers: dict) -> None:
            self.sent.append(envelope)
            self.sent_headers.append(dict(headers))

        asyncio.run(self.sidecar.drain_outbox_async(send))
        return self.sent[before:]

    def make_due(self) -> None:
        """Let every awaiting row's backoff / dedupe window elapse."""
        self.state._db.execute("UPDATE outbox SET next_attempt_at = 0")
        self.state._db.commit()

    def row(self, command_id: str) -> dict:
        r = self.state._db.execute(
            "SELECT * FROM outbox WHERE command_id = ?", (command_id,)
        ).fetchone()
        return dict(r)

    def reply(self, command: dict, state: str = "published", **extra) -> bool:
        """Deliver the service's reply for `command` to the sidecar."""
        return self.sidecar.handle_reply(reply_for(command, state, **extra))

    def close(self):
        self.state.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


def entry_file(command: dict) -> dict:
    """The primary (entry) file of an artifact.create command."""
    artifact = command["data"]["artifact"]
    return next(f for f in artifact["files"] if f["path"] == artifact["entry"])


def entry_bytes(command: dict) -> bytes:
    inline = entry_file(command)["inline"]
    if inline["encoding"] == "base64":
        return base64.b64decode(inline["data"])
    return inline["data"].encode("utf-8")


def reply_for(command: dict, state: str = "published", *, fact_id=None, code=None, **overrides) -> dict:
    """The artifact-service's reply envelope for a command (shape only: the
    sidecar reads kind, type, causationid, state, event_ids and error.code)."""
    data: dict = {
        "schema_version": 1,
        "command_id": command["command_id"],
        "idempotency_key": command["idempotency_key"],
        "state": state,
    }
    if state in ("published", "duplicate"):
        data["event_ids"] = [fact_id or str(uuid.uuid4())]
    if state in ("rejected", "failed"):
        data["error"] = {"code": code or "boom", "message": "x", "retryable": state == "failed"}
    envelope = {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        "type": "bloodbank.project.artifact.create",
        "subject": "bloodbank.rpy.project.artifact.create",
        "kind": "reply",
        "causationid": command["command_id"],
        "producer": "artifact-service",
        "service": "artifact-service",
        "ordering_key": command["ordering_key"],
        "data": data,
    }
    envelope.update(overrides)
    return envelope


def legacy_created_event(
    sidecar: Sidecar, source: dict, candidate, project: dict, artifact_id: str,
    revision: int, sha: str, ref: str,
) -> dict:
    """TEST-ONLY frozen copy of the retired sidecar `created` envelope.

    The vault projector keeps its `created` input until the Candystore readers
    stop querying it, so its tests still need one. Production code never
    builds this any more (story 5.2)."""
    from core.envelope import build_envelope

    capture = candidate.capture
    source_data = source.get("data") or {}
    actor = source.get("actor") or {}
    artifact_block: dict = {
        "artifact_id": artifact_id,
        "revision": revision,
        "title": capture.title,
        "media_type": capture.media_type,
        "sha256": sha,
        "bytes": len(capture.data),
        "content": {"storage": "content-addressed", "ref": ref},
    }
    twin = capture.render
    if twin is not None and twin.data != capture.data:
        twin_sha = artifact_lib.sha256_bytes(twin.data)
        put_blob(sidecar.store_root, twin.data)
        artifact_block["render"] = {
            "media_type": twin.media_type,
            "sha256": twin_sha,
            "bytes": len(twin.data),
            "content": {"storage": "content-addressed", "ref": f"sha256:{twin_sha}"},
        }
    return build_envelope(
        ce_type="bloodbank.project.artifact.created",
        kind="event",
        source="urn:33god:service:artifact-sidecar",
        producer="artifact-sidecar",
        service="artifact-sidecar",
        actor={
            "type": "service",
            "agent_id": "bloodbank.service.artifact-sidecar",
            "cli": None, "provider": None, "model": None,
        },
        correlation_id=str(source.get("correlationid") or uuid.uuid4()),
        causation_id=str(source.get("id")),
        data={
            "schema_version": 1,
            "project": project,
            "artifact": artifact_block,
            "origin": {
                "detected_by": "artifact-sidecar",
                "basis": candidate.basis,
                "qualification_reason": candidate.qualification_reason,
                "source_event": {
                    "type": str(source.get("type")),
                    "id": str(source.get("id")),
                    "time": str(source.get("time")),
                },
                "session": {
                    "producer": str(source.get("producer") or "unknown"),
                    "cli": actor.get("cli") if isinstance(actor.get("cli"), str) else None,
                    "thread_id": source_data.get("thread_id") if isinstance(source_data.get("thread_id"), str) else None,
                    "invocation_id": source_data.get("invocation_id") if isinstance(source_data.get("invocation_id"), str) else None,
                },
                "created_at": str(source.get("time")),
            },
        },
        ordering_key=f"project:{project['slug']}",
        validate=False,
    )


def legacy_created_from(sidecar: Sidecar, source: dict, index: int = 0) -> dict:
    """Process `source` through the sidecar (bytes stored, command enqueued)
    and return the retired-shape `created` envelope for its `index`-th
    candidate, for the projector's surviving created input."""
    sidecar.process(source)
    ce_type = source["type"]
    if ce_type == "bloodbank.agent.tool.completed":
        candidates = [discovery.from_tool_completed(source)]
    elif ce_type == "bloodbank.conversation.turn.completed":
        candidates = discovery.from_turn_completed(source)
    else:
        candidates = discovery.from_activity_recorded(source)
    candidate = candidates[index]
    attribution = sidecar.attribute(candidate)
    assert attribution.project is not None, attribution
    artifact_id = artifact_id_for(attribution.project["slug"], attribution.logical_path)
    head = sidecar.state.artifact_head(artifact_id)
    sha, _ = put_blob(sidecar.store_root, candidate.capture.data)
    return legacy_created_event(
        sidecar, source, candidate, attribution.project, artifact_id,
        head["revision"] if head else 1, sha, f"sha256:{sha}",
    )


class SchemaTests(unittest.TestCase):
    """Schema-first: the artifact.create command validates against the real tree."""

    def _harness(self, **kw):
        h = Harness(**kw)
        self.addCleanup(h.close)
        return h

    def _command(self, h, *, content="hello", name="x.md"):
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / name),
            content=content,
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "enqueued", d.detail)
        [command] = h.drain()
        return env, command

    def test_valid_command_passes_full_schema_validation(self):
        h = self._harness()
        env, command = self._command(
            h, content="# Plan\n\n```mermaid\ngraph TD\nA-->B\n```\n", name="diagram.md"
        )
        validate_envelope(command)  # must not raise
        self.assertEqual(command["type"], "bloodbank.project.artifact.create")
        self.assertEqual(command["subject"], "bloodbank.cmd.project.artifact.create")
        self.assertEqual(command["kind"], "command")
        self.assertEqual(command["delivery"], "single_consumer")
        self.assertEqual(command["ordering_key"], "project:bb")
        self.assertEqual(command["causationid"], env["id"])
        self.assertEqual(command["correlationid"], env["correlationid"])
        # one uuid4 minted once: envelope id == command_id == Nats-Msg-Id
        self.assertEqual(command["id"], command["command_id"])
        self.assertEqual(h.sent_headers[0]["Nats-Msg-Id"], command["command_id"])
        self.assertEqual(
            command["actor"],
            {"type": "service", "agent_id": "bloodbank.service.artifact-sidecar",
             "cli": None, "provider": None, "model": None},
        )
        from core.validate import project_artifact_create_idempotency_key
        self.assertEqual(
            command["idempotency_key"], project_artifact_create_idempotency_key(command["data"])
        )

    def test_command_data_has_the_private_shape(self):
        h = self._harness(machine="Some Host.local")
        env, command = self._command(h, name="shape.md")
        data = command["data"]
        self.assertEqual(set(data), {"schema_version", "project", "artifact", "options", "origin"})
        self.assertEqual(data["project"], {"slug": "bb", "name": "Bloodbank"})
        artifact = data["artifact"]
        self.assertEqual(artifact["audience"], "private")
        self.assertEqual(artifact["kind"], "file")
        self.assertEqual(artifact["entry"], "shape.md")
        self.assertEqual(artifact["title"], "shape.md")
        self.assertNotIn("url_date", artifact)
        self.assertNotIn("share_token", artifact)
        self.assertNotIn("host", artifact)
        self.assertEqual(data["options"], {"index": False, "allow_link": []})
        origin = data["origin"]
        self.assertEqual(origin["tool"], "artifact-sidecar")
        self.assertEqual(origin["machine"], "Some-Host")  # sanitised short hostname
        self.assertEqual(origin["agent"], {"cli": "claude"})
        self.assertRegex(origin["requested_at"], r"^\d{4}-\d\d-\d\dT")
        self.assertEqual(entry_bytes(command), b"hello")
        self.assertEqual(entry_file(command)["inline"]["encoding"], "utf8")
        # no absolute path anywhere in the data
        self.assertNotIn(str(h.tmp), json.dumps(data))

    def test_name_is_stable_per_logical_path_and_matches_the_pattern(self):
        import re as _re

        h = self._harness()
        _env, c1 = self._command(h, content="one", name="Plan Doc.md")
        name = c1["data"]["artifact"]["name"]
        self.assertRegex(name, r"^[a-z0-9][a-z0-9._-]*$")
        self.assertLessEqual(len(name), 200)
        artifact_id = artifact_id_for("bb", "docs/Plan Doc.md")
        self.assertTrue(name.endswith("-" + artifact_id[:8]), name)
        self.assertTrue(name.startswith("docs-plan-doc.md"), name)
        # revision 2 of the same file keeps the same name (the service supersedes it)
        _env, c2 = self._command(h, content="two", name="Plan Doc.md")
        self.assertEqual(c2["data"]["artifact"]["name"], name)
        self.assertNotEqual(c1["id"], c2["id"])
        self.assertNotEqual(c1["idempotency_key"], c2["idempotency_key"])

    def test_name_rule_keeps_the_tail_of_a_long_path_and_a_leading_alnum(self):
        from sidecar import _command_name

        aid = "0123456789abcdef0123456789abcdef"
        self.assertEqual(
            _command_name("_bmad-output/planning-artifacts/prd.md", aid),
            "bmad-output-planning-artifacts-prd.md-01234567",
        )
        long_path = "d" * 300 + "/tail-end.md"
        name = _command_name(long_path, aid)
        self.assertEqual(len(name), 200)
        self.assertTrue(name.endswith("tail-end.md-01234567"))
        self.assertRegex(name, r"^[a-z0-9][a-z0-9._-]*$")
        self.assertEqual(_command_name("///", aid), "capture-01234567")

    def test_binary_capture_goes_inline_base64(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "x.md"),
            content="hello",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        # a capture whose bytes are not UTF-8 (delivered image)
        cand = discovery.Candidate(
            basis="conversation_reply_delivered",
            qualification_reason="test",
            capture=discovery.Capture(
                title="pic.png", logical_path="delivered/pic.png",
                media_type="image/png", data=b"\x89PNG\r\n\x1a\n\xff\xfe" * 3,
            ),
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        d = h.sidecar._enqueue_attributed(
            env, cand, {"slug": "bb", "name": "Bloodbank"}, "delivered/pic.png",
            artifact_lib.sha256_bytes(cand.capture.data), "sha256:x",
        )
        self.assertEqual(d.kind, "enqueued", d.detail)
        [command] = h.drain()
        validate_envelope(command)
        self.assertEqual(entry_file(command)["inline"]["encoding"], "base64")
        self.assertEqual(entry_bytes(command), cand.capture.data)
        self.assertEqual(command["data"]["artifact"]["kind"], "file")

    def test_render_twin_becomes_a_second_file_and_a_folder(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "x.md"),
            content="hello",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        cand = discovery.Candidate(
            basis="project_activity_report",
            qualification_reason="test",
            capture=discovery.Capture(
                title="activity-x.md", logical_path="inline/activity/x/1",
                media_type="text/markdown", data=b"# report",
                render=discovery.Capture(
                    title="activity-x.render.html", logical_path="inline/activity/x/1",
                    media_type="text/html", data=b"<h1>report</h1>",
                ),
            ),
            working_directory=None,
        )
        d = h.sidecar._enqueue_attributed(
            env, cand, {"slug": "bb", "name": "Bloodbank"}, "inline/activity/x/1",
            artifact_lib.sha256_bytes(b"# report"), "sha256:x",
        )
        self.assertEqual(d.kind, "enqueued", d.detail)
        [command] = h.drain()
        validate_envelope(command)
        artifact = command["data"]["artifact"]
        self.assertEqual(artifact["kind"], "folder")
        self.assertEqual([f["path"] for f in artifact["files"]], ["activity-x.md", "activity-x.html"])
        self.assertEqual(artifact["entry"], "activity-x.md")

    def test_single_html_capture_is_a_page(self):
        h = self._harness()
        _env, command = self._command(h, content="<h1>x</h1>", name="x.html")
        self.assertEqual(command["data"]["artifact"]["kind"], "page")

    def test_correlation_and_causation_fall_back_when_the_source_ids_are_not_uuids(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "x.md"),
            content="hello",
            working_directory=str(h.tmp / "repos" / "bb"),
            event_id="not-a-uuid",
        )
        env["correlationid"] = "also-not-a-uuid"
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "enqueued", d.detail)
        [command] = h.drain()
        validate_envelope(command)
        self.assertIsNone(command["causationid"])
        self.assertEqual(command["correlationid"], command["command_id"])

    def test_agent_is_omitted_when_the_source_has_no_cli(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "x.md"),
            content="hello",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        env["actor"]["cli"] = ""
        h.sidecar.process(env)
        [command] = h.drain()
        validate_envelope(command)
        self.assertNotIn("agent", command["data"]["origin"])

    def test_manifest_must_match_files(self):
        h = self._harness()
        _env, command = self._command(h)
        command["data"]["artifact"]["manifest_sha256"] = "0" * 64
        with self.assertRaises(ContractViolation):
            validate_envelope(command)

    def test_causation_must_be_a_uuid(self):
        h = self._harness()
        _env, command = self._command(h)
        command["causationid"] = "nope"
        with self.assertRaises(ContractViolation):
            validate_envelope(command)

    def test_absolute_path_in_payload_refused(self):
        h = self._harness()
        _env, command = self._command(h)
        command["data"]["artifact"]["title"] = f"seen at {h.tmp}/repos/bb/x.md"
        with self.assertRaises(ContractViolation):
            validate_envelope(command)

    def test_a_title_that_is_a_workstation_path_falls_back_to_the_file_name(self):
        from sidecar import _command_title

        self.assertEqual(_command_title("/home/me/x.md", "x.md"), "x.md")
        self.assertEqual(_command_title("  fine  ", "x.md"), "fine")
        self.assertEqual(_command_title("", "x.md"), "x.md")

    def test_entity_registered_in_allowlist(self):
        from core.validate import assert_type_shape

        domain, entity, action = assert_type_shape("bloodbank.project.artifact.create")
        self.assertEqual((domain, entity, action), ("project", "artifact", "create"))

    def test_no_created_event_is_ever_emitted(self):
        h = self._harness()
        self._command(h)
        h.make_due()
        h.drain()
        for sent in h.sent:
            self.assertNotEqual(sent["type"], "bloodbank.project.artifact.created")
            self.assertNotIn(".evt.", sent["subject"])
        # the sidecar's code no longer even names the created type constant
        src = (HERE / "sidecar.py").read_text() + (HERE / "main.py").read_text()
        self.assertNotIn("ARTIFACT_TYPE", src)
        self.assertNotIn("ARTIFACT_SUBJECT", src)
        self.assertNotIn("build_envelope(", src)


class DiscoveryTests(unittest.TestCase):
    def test_claude_write_qualifies(self):
        env = tool_completed_envelope(path="/x/docs/a.md", content="body")
        result = discovery.from_tool_completed(env)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.basis, "agent_tool_write")
        self.assertEqual(result.capture.title, "a.md")
        self.assertEqual(result.capture.media_type, "text/markdown")

    def test_hermes_write_file_underscore_tool_recognized(self):
        # Hermes names its writer `write_file`; underscore normalization is
        # what makes the real Hermes producer visible to the adapter.
        env = tool_completed_envelope(tool="write_file", path="/x/docs/a.md", content="body")
        result = discovery.from_tool_completed(env)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.basis, "agent_tool_write")

    def test_generic_readme_write_without_signal_refused(self):
        # THE GATE: path + inline content + markdown is NOT enough. An
        # ordinary README/docs write with no delivery marker and no
        # configured output tree is process, not a deliverable.
        env = tool_completed_envelope(path="/repo/README.md", content="# readme", delivered=False)
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_config_docs_write_without_signal_refused(self):
        env = tool_completed_envelope(
            path="/repo/docs/architecture.md", content="# arch", delivered=False
        )
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_markerless_bmad_evidence_write_refused(self):
        # Even inside the configured output tree, evidence/ is excluded
        # (process exhaust, not a deliverable).
        env = tool_completed_envelope(
            path="/repo/_bmad_output/evidence/closeout/summary.md",
            content="# evidence",
            working_directory="/repo",
            delivered=False,
        )
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_unsupported_extension_refused(self):
        env = tool_completed_envelope(path="/x/src/main.py", content="print(1)")
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_binary_extension_from_inline_string_refused(self):
        # A string is not a PNG. The adapter must NOT fabricate binary bytes
        # just because the filename says .png.
        env = tool_completed_envelope(path="/x/img/diagram.png", content="\x89PNG not really")
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_pdf_from_inline_string_refused(self):
        env = tool_completed_envelope(path="/x/report.pdf", content="%PDF-fake")
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_config_json_not_a_deliverable_location(self):
        env = tool_completed_envelope(path="/x/config/app.json", content="{}")
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_dotenv_not_a_deliverable_location(self):
        env = tool_completed_envelope(path="/x/.env", content="SECRET=1")
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_secrets_dir_not_a_deliverable_location(self):
        env = tool_completed_envelope(path="/x/secrets/creds.md", content="# nope")
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_scratch_not_a_deliverable_location(self):
        env = tool_completed_envelope(path="/x/scratch/notes.md", content="tmp")
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_repo_relative_denied_fragment_matches_absolute_too(self):
        # wd under the repo, file under repo config/ -> denied by rel path
        env = tool_completed_envelope(
            path="/repo/config/app.json", content="{}", working_directory="/repo"
        )
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_bmad_output_write_qualifies_via_explicit_shape(self):
        # `_bmad_output/` (the spelling THIS repo uses) qualifies through the
        # configured producer output tree even without a delivery marker:
        # planning docs are deliverables by project convention. Note
        # evidence/ is excluded (see test_markerless_bmad_evidence_write_refused).
        env = tool_completed_envelope(
            path="/repo/_bmad_output/planning/roadmap.md",
            content="# roadmap",
            working_directory="/repo",
            delivered=False,
        )
        result = discovery.from_tool_completed(env)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.basis, "agent_tool_write")
        self.assertIn("producer output tree", result.qualification_reason)

    def test_bmad_hyphen_spelling_also_qualifies(self):
        env = tool_completed_envelope(
            path="/repo/_bmad-output/planning/notes.md",
            content="# notes",
            working_directory="/repo",
            delivered=False,
        )
        result = discovery.from_tool_completed(env)
        self.assertIsNotNone(result)

    def test_output_tree_qualifies_from_project_subdirectory_cwd(self):
        # Real traffic: Claude cwd = <repo>/native, writes <repo>/_bmad-output/x.md.
        env = tool_completed_envelope(
            path="/repo/_bmad-output/implementation-artifacts/spec-1.md",
            content="# spec",
            working_directory="/repo/native/godot",
            delivered=False,
        )
        result = discovery.from_tool_completed(env)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertIn("producer output tree", result.qualification_reason)

    def test_output_tree_subdir_cwd_still_excludes_exhaust_and_sibling_paths(self):
        for path in (
            "/repo/_bmad-output/evidence/x.md",  # excluded component
            "/repo/notes/x.md",  # not an output tree
        ):
            env = tool_completed_envelope(
                path=path, content="# x", working_directory="/repo/native", delivered=False
            )
            self.assertIsNone(discovery.from_tool_completed(env), path)

    def test_bmad_output_requires_working_directory_anchor(self):
        # No working_directory -> no project-relative comparison -> the
        # output-tree signal cannot fire (fail-closed, never ambient).
        env = tool_completed_envelope(
            path="/_bmad_output/planning/roadmap.md",
            content="# roadmap",
            working_directory=None,
            delivered=False,
        )
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_delivery_marker_beats_missing_output_tree(self):
        # Explicit producer marker qualifies a write outside any configured
        # output tree: the agent said THIS one is user-facing.
        env = tool_completed_envelope(
            path="/repo/notes/decision.md",
            content="# decision",
            working_directory="/repo",
        )  # delivered=True default
        result = discovery.from_tool_completed(env)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertIn("producer delivery marker", result.qualification_reason)

    def test_edit_without_full_content_does_not_qualify(self):
        env = tool_completed_envelope(tool="edit", path="/x/a.md")
        env["data"]["arguments"] = {"path": "/x/a.md", "newString": "a", "oldString": "b"}
        self.assertIsNone(discovery.from_tool_completed(env))
        self.assertTrue(discovery.write_like_but_unsupported(env) is False)

    def test_opencode_write_without_content_flagged_unsupported(self):
        env = tool_completed_envelope(tool="write", path="/x/a.md", content=None)
        env["data"]["arguments"] = {"path": "/x/a.md"}
        self.assertIsNone(discovery.from_tool_completed(env))
        self.assertTrue(discovery.write_like_but_unsupported(env))

    def test_error_outcome_never_qualifies(self):
        env = tool_completed_envelope(path="/x/a.md", content="x", outcome="error")
        self.assertIsNone(discovery.from_tool_completed(env))

    def test_mermaid_block_identity_is_thread_and_content_scoped(self):
        reply = "Intro.\n```mermaid\ngraph TD\nA-->B\n```\n"
        env = turn_completed_envelope(reply_text=reply)
        [cand] = discovery.from_turn_completed(env)
        self.assertEqual(cand.basis, "conversation_reply_mermaid")
        # logical path is thread-scoped and digest-named, NOT project-wide
        self.assertIn("thr-1", cand.capture.logical_path)
        self.assertTrue(cand.capture.logical_path.startswith("inline/mermaid/thr-1/"))

    def test_same_diagram_same_thread_one_identity(self):
        reply = "```mermaid\ngraph TD\nA-->B\n```\n"
        e1 = turn_completed_envelope(reply_text=reply, thread_id="t1", turn_id="turn-1")
        e2 = turn_completed_envelope(reply_text=reply, thread_id="t1", turn_id="turn-2")
        [c1] = discovery.from_turn_completed(e1)
        [c2] = discovery.from_turn_completed(e2)
        self.assertEqual(c1.capture.logical_path, c2.capture.logical_path)

    def test_same_diagram_different_thread_different_identity(self):
        reply = "```mermaid\ngraph TD\nA-->B\n```\n"
        e1 = turn_completed_envelope(reply_text=reply, thread_id="t1", turn_id="turn-1")
        e2 = turn_completed_envelope(reply_text=reply, thread_id="t2", turn_id="turn-1")
        [c1] = discovery.from_turn_completed(e1)
        [c2] = discovery.from_turn_completed(e2)
        self.assertNotEqual(c1.capture.logical_path, c2.capture.logical_path)

    def test_two_diagrams_one_thread_different_identities(self):
        reply = (
            "```mermaid\ngraph TD\nA-->B\n```\nprose\n"
            "```mermaid\nsequenceDiagram\nA->>B: hi\n```\n"
        )
        env = turn_completed_envelope(reply_text=reply)
        cands = discovery.from_turn_completed(env)
        self.assertEqual(len(cands), 2)
        self.assertNotEqual(cands[0].capture.logical_path, cands[1].capture.logical_path)

    def test_plain_reply_produces_nothing(self):
        env = turn_completed_envelope(reply_text="Just a normal summary, no diagram.")
        self.assertEqual(discovery.from_turn_completed(env), [])

    def test_empty_reply_produces_nothing(self):
        env = turn_completed_envelope(reply_text="")
        self.assertEqual(discovery.from_turn_completed(env), [])

    def test_substantive_reply_without_marker_produces_nothing(self):
        env = turn_completed_envelope(
            reply_text="A" * 500
        )  # long, but no explicit user-facing marker
        self.assertEqual(discovery.from_turn_completed(env), [])

    def test_delivered_marker_captures_substantive_reply(self):
        env = turn_completed_envelope(
            reply_text="# Design decision\nWe chose the durable outbox because… " + "x" * 200,
            extra_data={"delivered": True},
        )
        [cand] = discovery.from_turn_completed(env)
        self.assertEqual(cand.basis, "conversation_reply_delivered")
        self.assertIn(cand.capture.data, env["data"]["reply_text"].encode())

    def test_user_facing_marker_captures_substantive_reply(self):
        env = turn_completed_envelope(
            reply_text="Design rationale " + "y" * 200,
            extra_data={"user_facing": True},
        )
        [cand] = discovery.from_turn_completed(env)
        self.assertEqual(cand.basis, "conversation_reply_delivered")

    def test_deliverables_list_does_not_capture_reply_text(self):
        # Policy 2026-12-04: deliverables name FILES; the conversation around
        # an attachment is not itself an artifact.
        env = turn_completed_envelope(
            reply_text="Deliverable text " + "z" * 200,
            extra_data={"deliverables": [{"title": "d"}]},
        )
        self.assertEqual(discovery.from_turn_completed(env), [])

    def test_marker_on_trivial_reply_captures_nothing(self):
        env = turn_completed_envelope(reply_text="ok", extra_data={"delivered": True})
        self.assertEqual(discovery.from_turn_completed(env), [])

    def test_media_token_in_reply_without_marker_ignored(self):
        # A MEDIA: reference in ordinary reply prose is NOT a delivery: no
        # producer marker, no file read. The gate must be explicit.
        env = turn_completed_envelope(
            reply_text="I saved a chart at MEDIA:/tmp/secret.png earlier."
        )
        self.assertEqual(discovery.from_turn_completed(env), [])


def _safe_tmp_base() -> Path:
    """Temp base whose path is not denylist-refused for local file reads.

    The runtime TMPDIR may itself sit under ~/.hermes (the agent cache) —
    exactly what the capture denylist exists to refuse. Delivered-file tests
    need a base whose absolute path passes denied_path(); fall back through
    the candidates until one does.
    """
    candidates = [Path(tempfile.gettempdir()), Path("/tmp"), Path.home()]
    for base in candidates:
        try:
            probe = Path(tempfile.mkdtemp(prefix="artifact-safe-tmp-", dir=str(base)))
        except OSError:
            continue
        if denied_path(str(probe)) is None:
            return probe
        shutil.rmtree(probe, ignore_errors=True)
    raise RuntimeError("no non-denied temp base available for delivered-file tests")


class DeliveredFileTests(unittest.TestCase):
    """Explicitly delivered LOCAL file capture (MEDIA:/deliverables paths).

    The only path to genuine binary artifacts: real bytes read from disk
    under operator-allowlisted roots — never an inline string, never an
    ambient read, never the .hermes cache.
    """

    def setUp(self):
        self.tmp = _safe_tmp_base()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.deliver_root = self.tmp / "deliver"
        (self.deliver_root / "charts").mkdir(parents=True)
        self.png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 64  # genuine-ish binary
        self.png_path = self.deliver_root / "charts" / "architecture.png"
        self.png_path.write_bytes(self.png_bytes)
        self.svg_path = self.deliver_root / "charts" / "flow.svg"
        self.svg_path.write_text("<svg>ok</svg>")
        # Operator opt-in: only this root is readable for delivered files.
        self._env_patch = unittest.mock.patch.dict(
            os.environ, {"ARTIFACT_SIDECAR_CAPTURE_ROOTS": str(self.deliver_root)}
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def _turn(self, reply: str, **extra):
        data_extra = {"delivered": True}
        data_extra.update(extra)
        return turn_completed_envelope(
            reply_text=reply,
            working_directory=str(self.tmp / "repo"),
            extra_data=data_extra,
        )

    def test_delivered_png_media_token_captured_with_real_bytes(self):
        env = self._turn(
            f"Here is the diagram.\n\nMEDIA:{self.png_path}\n\nDone."
        )
        candidates = [
            c for c in discovery.from_turn_completed(env)
            if c.capture.media_type == "image/png"
        ]
        self.assertEqual(len(candidates), 1)
        cand = candidates[0]
        self.assertEqual(cand.basis, "conversation_reply_delivered")
        # GENUINE bytes from disk — not an inline string pretending:
        self.assertEqual(cand.capture.data, self.png_bytes)
        self.assertTrue(cand.capture.logical_path.startswith("delivered/"))

    def test_delivered_svg_path_from_deliverables_list(self):
        env = self._turn(
            "Diagram attached.",
            deliverables=[{"title": "flow", "path": str(self.svg_path)}],
        )
        candidates = [
            c for c in discovery.from_turn_completed(env)
            if c.capture.media_type == "image/svg+xml"
        ]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].capture.data, b"<svg>ok</svg>")

    def test_delivered_file_outside_roots_refused(self):
        outside = self.tmp / "elsewhere" / "doc.md"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("# outside")
        env = self._turn(f"Take MEDIA:{outside}")
        candidates = [
            c for c in discovery.from_turn_completed(env)
            if c.capture.title == "doc.md"
        ]
        self.assertEqual(candidates, [])  # refused: not under any root

    def test_delivered_symlink_refused(self):
        link = self.deliver_root / "charts" / "link.png"
        link.symlink_to(self.png_path)
        env = self._turn(f"Take MEDIA:{link}")
        candidates = [
            c for c in discovery.from_turn_completed(env)
            if c.capture.title == "link.png"
        ]
        self.assertEqual(candidates, [])

    def test_relative_media_path_dropped(self):
        env = self._turn("See MEDIA:charts/architecture.png")
        self.assertEqual(
            [c for c in discovery.from_turn_completed(env) if c.capture.title.endswith(".png")],
            [],
        )

    def test_oversize_delivered_file_refused(self):
        big = self.deliver_root / "big.png"
        big.write_bytes(b"x" * 300)
        env = self._turn(f"Take MEDIA:{big}")
        real_read = discovery.read_file_bounded
        with unittest.mock.patch.object(
            discovery,
            "read_file_bounded",
            lambda path, roots: real_read(path, roots, max_bytes=64),
        ):
            candidates = discovery.from_turn_completed(env)
        self.assertEqual(
            [c for c in candidates if c.capture.title == "big.png"], []
        )

    def test_hermes_cache_denied_even_if_rooted(self):
        # .hermes is on the denylist: even an operator who roots capture
        # there cannot read delivered files out of the agent cache.
        fake_hermes = self.tmp / "agent-home" / ".hermes" / "cache"
        fake_hermes.mkdir(parents=True)
        secret = fake_hermes / "screen.png"
        secret.write_bytes(b"not for capture")
        with unittest.mock.patch.dict(
            os.environ,
            {"ARTIFACT_SIDECAR_CAPTURE_ROOTS": str(self.tmp / "agent-home")},
        ):
            env = self._turn(f"Take MEDIA:{secret}")
        self.assertEqual(
            [c for c in discovery.from_turn_completed(env) if c.capture.title == "screen.png"],
            [],
        )


class EndToEndHermesTests(unittest.TestCase):
    """Full chain: REAL Hermes adapter -> native payload -> bloodbank event
    -> sidecar -> artifact.created -> projector. No invented shapes: the
    source payload is the exact stdin wire the Hermes shell_hooks bridge
    sends (agent/shell_hooks.py _payload_fields), and the canonical
    publisher pipeline (core.publisher.run) is what builds the envelope.
    """

    def _harness(self):
        h = Harness()
        self.addCleanup(h.close)
        return h

    def _adapter(self):
        hooks_dir = REPO / "services" / "agent-hooks"
        if str(hooks_dir) not in sys.path:
            sys.path.insert(0, str(hooks_dir))
        from clients.hermes import HermesAdapter
        return HermesAdapter()

    def _publish_native(
        self,
        h,
        adapter,
        hook_name: str,
        payload: dict,
    ) -> dict:
        """Run the canonical publisher over a native Hermes hook payload.

        Captures the envelope at the NATS boundary via a patched
        core.nats_publish.publish, so the bloodbank event is exactly what
        the hook process would put on the wire. The adapter's stdin read is
        replaced with the in-memory native payload (the real wire is stdin
        JSON from the Hermes shell_hooks bridge), and hook-hub forwarding is
        disabled so the canonical path runs directly.
        """
        import core.nats_publish
        import core.publisher

        envelopes: list[dict] = []

        def fake_publish(subject, body, **kwargs):
            envelopes.append(json.loads(body.decode("utf-8")))
            return {"stream": "BLOODBANK_EVENTS", "seq": 1}

        def fake_read_payload(_argv):
            return payload

        # core.publisher did `from core.nats_publish import publish as
        # nats_publish` — patch BOTH the module attribute and publisher's
        # own binding so the envelope is captured at the real NATS call site.
        with unittest.mock.patch.dict(os.environ, {"BB_HOOK_HUB": "off"}):
            with unittest.mock.patch.object(
                core.nats_publish, "publish", fake_publish
            ), unittest.mock.patch.object(
                core.publisher, "publish_stored", fake_publish
            ), unittest.mock.patch.object(
                adapter, "read_payload", fake_read_payload
            ):
                core.publisher.run(adapter, ["publish.py", hook_name], report={})
        self.assertTrue(envelopes, "publisher produced no envelope")
        return envelopes[-1]

    def test_hermes_post_tool_call_write_end_to_end(self):
        h = self._harness()
        adapter = self._adapter()
        repo = h.tmp / "repos" / "bb"
        native_payload = {
            "hook_event_name": "post_tool_call",
            "tool_name": "write_file",
            "tool_input": {
                "path": str(repo / "_bmad_output" / "planning" / "roadmap.md"),
                "content": "# Real roadmap\n\nProduced by Hermes.",
            },
            "session_id": "hermes-sess-e2e",
            "cwd": str(repo),
            "profile": "rererere",
            "extra": {
                "result": "wrote 41 bytes",
                "status": "ok",
                "duration_ms": 12,
                "tool_call_id": "call-e2e-1",
                "turn_id": "turn-e2e-1",
            },
        }
        envelope = self._publish_native(h, adapter, "post_tool_call", native_payload)
        # The canonical Hermes adapter promoted the native fields, and the
        # produced agent event passes the FULL canonical validation itself:
        validate_envelope(envelope)
        data = envelope["data"]
        self.assertEqual(envelope["type"], "bloodbank.agent.tool.completed")
        self.assertEqual(data["tool_name"], "write_file")
        self.assertEqual(data["arguments"]["content"], "# Real roadmap\n\nProduced by Hermes.")
        self.assertEqual(data["working_directory"], str(repo))
        self.assertEqual(data["result"], "wrote 41 bytes")

        # Sidecar qualifies it (underscore tool + output tree signal):
        [d] = h.sidecar.process(envelope)
        self.assertEqual(d.kind, "enqueued", d.detail)
        [command] = h.drain()
        validate_envelope(command)  # full canonical schema
        self.assertEqual(command["data"]["origin"]["tool"], "artifact-sidecar")
        self.assertEqual(command["data"]["artifact"]["audience"], "private")
        self.assertEqual(
            entry_file(command)["sha256"],
            sha256_bytes("# Real roadmap\n\nProduced by Hermes.".encode()),
        )
        self.assertEqual(command["data"]["origin"]["agent"], {"cli": "hermes"})
        self.assertEqual(command["causationid"], envelope["id"])
        # Reply closes the row (the service stored it):
        self.assertTrue(h.reply(command))
        self.assertEqual(h.row(command["command_id"])["reply_state"], "published")

        # Projector lands it in the vault:
        (h.tmp / "vault" / "Projects" / "Bloodbank").mkdir(parents=True)
        writer = projector_main.VaultWriter(h.tmp / "vault", {"bb": "Projects/Bloodbank"})
        with projector_main.ProjectorState(h.tmp / "proj-e2e.sqlite3") as pstate:
            proj = projector_main.Projector(
                state=pstate, writer=writer, store_root=h.store, tz="America/New_York"
            )
            result = proj.handle(legacy_created_from(h.sidecar, envelope))
        self.assertEqual(result["kind"], "projected", result)

    def test_hermes_session_end_media_delivery_end_to_end(self):
        h = self._harness()
        adapter = self._adapter()
        repo = h.tmp / "repos" / "bb"
        # Delivered-file reads must NOT live under the (denylist-refused)
        # scratch TMPDIR: use a base whose absolute path passes denied_path.
        deliver_base = _safe_tmp_base()
        self.addCleanup(shutil.rmtree, deliver_base, True)
        deliver_root = deliver_base / "deliver"
        deliver_root.mkdir()
        png_path = deliver_root / "render.png"
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"e2e" * 20
        png_path.write_bytes(png_bytes)
        native_payload = {
            "hook_event_name": "on_session_end",
            "session_id": "hermes-sess-media",
            "cwd": str(repo),
            "profile": "rererere",
            "extra": {
                "turn_id": "turn-media-1",
                "completed": True,
                "failed": False,
                "interrupted": False,
                "last_assistant_message": (
                    "The rendered diagram is at MEDIA:%s\n" % png_path
                ),
                "delivered": True,
            },
        }
        with unittest.mock.patch.dict(
            os.environ, {"ARTIFACT_SIDECAR_CAPTURE_ROOTS": str(deliver_root)}
        ):
            envelope = self._publish_native(h, adapter, "on_session_end", native_payload)
            validate_envelope(envelope)  # the source agent event, full schema
            data = envelope["data"]
            self.assertEqual(envelope["type"], "bloodbank.conversation.turn.completed")
            self.assertEqual(data["reply_text"], native_payload["extra"]["last_assistant_message"])
            self.assertIs(data["delivered"], True)
            candidates = discovery.from_turn_completed(envelope)
            pngs = [c for c in candidates if c.capture.media_type == "image/png"]
            self.assertEqual(len(pngs), 1)
            self.assertEqual(pngs[0].capture.data, png_bytes)
            [d_png, d_reply] = h.sidecar.process(envelope)
            self.assertEqual(d_png.kind, "enqueued", d_png.detail)
            self.assertEqual(d_reply.kind, "enqueued", d_reply.detail)
            events = h.drain()
        [command] = [e for e in events if entry_file(e)["media_type"] == "image/png"]
        validate_envelope(command)
        self.assertEqual(command["data"]["artifact"]["audience"], "private")
        self.assertEqual(command["data"]["artifact"]["kind"], "file")
        self.assertEqual(entry_file(command)["bytes"], len(png_bytes))
        # The digest is of the REAL bytes, and a binary capture travels base64:
        self.assertEqual(entry_file(command)["sha256"], sha256_bytes(png_bytes))
        self.assertEqual(entry_file(command)["inline"]["encoding"], "base64")
        self.assertEqual(entry_bytes(command), png_bytes)


class RendererTests(unittest.TestCase):
    """ops/systemd/render-install.py: render + verify + dry-run contract."""

    def setUp(self):
        self.renderer = REPO / "ops" / "systemd" / "render-install.py"
        self.assertTrue(self.renderer.is_file())

    def _run(self, *args):
        proc = subprocess.run(
            [sys.executable, str(self.renderer), *args],
            capture_output=True, text=True, timeout=120,
        )
        return proc

    def test_dry_run_renders_configurable_paths(self):
        # The renderer resolves the interpreter symlink (python3 ->
        # python3.14); compare against the resolved form.
        python_resolved = str(Path(sys.executable).resolve())
        proc = self._run("--dry-run", "--repo", str(REPO), "--python", sys.executable)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"WorkingDirectory={REPO}/services/artifact-sidecar", proc.stdout)
        self.assertIn(f"ExecStart={python_resolved} ", proc.stdout)
        self.assertIn(f"Documentation=file://{REPO}/docs/project-artifact-sidecar.md", proc.stdout)
        self.assertNotIn("/usr/bin/python3", proc.stdout)
        self.assertNotIn("%h/code/33GOD/bloodbank", proc.stdout)

    def test_wrapped_exec_start_keeps_the_op_run_wrapper(self):
        # Story 5.1: the projector unit is `op run --env-file=... -- python main.py`.
        python_resolved = str(Path(sys.executable).resolve())
        proc = self._run("--dry-run", "--repo", str(REPO), "--python", sys.executable)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [l for l in proc.stdout.splitlines() if l.startswith("ExecStart=") and " -- " in l]
        self.assertEqual(len(lines), 1, lines)
        head, _, tail = lines[0].partition(" -- ")
        self.assertIn("/.local/bin/op run --no-masking", head)
        self.assertIn(f"--env-file={REPO}/ops/systemd/artifact-vault-projector/artifact-vault-projector.env.op", head)
        self.assertEqual(tail, f"{python_resolved} {REPO}/services/artifact-vault-projector/main.py")

    def test_dry_run_writes_nothing(self):
        before = sorted(p.name for p in (REPO / "ops" / "systemd").rglob("*.service"))
        proc = self._run("--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        after = sorted(p.name for p in (REPO / "ops" / "systemd").rglob("*.service"))
        self.assertEqual(before, after)

    def test_interpreter_without_nats_fails_loudly(self):
        # An isolated stdlib venv is independent of host/user site packages.
        with tempfile.TemporaryDirectory(prefix="bb39-python-") as directory:
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", directory], check=True)
            isolated = str(Path(directory) / "bin" / "python")
            probe = subprocess.run([isolated, "-c", "import nats"], capture_output=True)
            self.assertNotEqual(probe.returncode, 0)
            proc = self._run("--dry-run", "--python", isolated)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("cannot import", proc.stderr)

    def test_relative_repo_refused(self):
        proc = self._run("--dry-run", "--repo", "some/relative/path")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("absolute", proc.stderr)

    def test_install_refuses_overwrite_without_force(self):
        dest = Path(tempfile.mkdtemp(prefix="unit-dest-"))
        self.addCleanup(shutil.rmtree, dest, True)
        (dest / "bloodbank-artifact-sidecar.service").write_text("existing")
        proc = self._run(
            "--install", "--user-dir", str(dest),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("refusing to overwrite", proc.stderr)
        self.assertEqual(
            (dest / "bloodbank-artifact-sidecar.service").read_text(), "existing"
        )


class PathSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="artifact-path-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "allowed"
        (self.root / "sub").mkdir(parents=True)

    def test_containment_ok(self):
        resolved = safe_resolve_under_root(self.root / "sub" / ".." / "x.md", self.root, label="t")
        self.assertEqual(resolved, (self.root / "x.md").resolve())

    def test_prefix_trap_refused(self):
        evil = self.tmp / "allowed-evil"
        evil.mkdir()
        with self.assertRaises(PathViolation):
            safe_resolve_under_root(evil / "x", self.root, label="t")

    def test_symlink_escape_refused(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        link = self.root / "sub" / "link"
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(PathViolation):
            safe_resolve_under_root(link / "x.md", self.root, label="t")

    def test_within_root_symlink_refused_checked_before_resolution(self):
        # The adversarial case from review: a symlink fully INSIDE the root.
        # The old code resolved first and could not see it; the check must
        # run on the ORIGINAL components.
        real_dir = self.root / "real"
        real_dir.mkdir()
        (real_dir / "secret.md").write_text("x")
        link = self.root / "innocent"
        link.symlink_to(real_dir, target_is_directory=True)
        with self.assertRaises(PathViolation):
            safe_resolve_under_root(link / "secret.md", self.root, label="t")

    def test_denied_fragments_refused_before_allowlist(self):
        secret = self.root / ".ssh"
        secret.mkdir()
        with self.assertRaises(PathViolation):
            assert_readable_capture_path(secret / "id_rsa", (self.tmp,))

    def test_read_policy_requires_allowlisted_root(self):
        with self.assertRaises(PathViolation):
            assert_readable_capture_path(self.tmp / "elsewhere" / "f.md", (self.root,))

    def test_denied_path_helper_matches_relative_forms(self):
        self.assertIsNotNone(denied_path("config/app.json"))
        self.assertIsNotNone(denied_path(".env"))
        self.assertIsNotNone(denied_path("scratch/n.md"))
        self.assertIsNone(denied_path("docs/design.md"))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="artifact-store-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = artifact_lib.ensure_store_root(self.tmp / "store")

    def test_ref_must_be_strict_lowercase_hex(self):
        put_blob(self.root, b"data")
        sha = sha256_bytes(b"data")
        ok = get_blob(self.root, f"sha256:{sha}")
        self.assertEqual(ok, b"data")
        for bad in (
            f"sha256:{sha.upper()}",
            "sha256:" + sha[:63] + "g",
            f"sha256:../../etc/passwd{sha[62:]}",
            f"sha256:{sha[:-2]}..",
            "sha256:" + sha[:32],
            sha,
            f"sha256:{sha[:-1]}/",
        ):
            with self.assertRaises(StoreError, msg=bad):
                get_blob(self.root, bad)

    def test_traversal_ref_rejected_without_filesystem_touch(self):
        # Even if a file named like the traversal exists, the ref is refused
        # before any open.
        sha = sha256_bytes(b"x")
        with self.assertRaises(StoreError):
            get_blob(self.root, f"sha256:{'..' * 64}")

    def test_blob_read_is_symlink_refused(self):
        sha = sha256_bytes(b"payload")
        fan = self.root / sha[:2]
        fan.mkdir(parents=True, exist_ok=True)
        outside = self.tmp / "outside.bin"
        outside.write_bytes(b"not the payload")
        (fan / sha).symlink_to(outside)
        with self.assertRaises(StoreError):
            get_blob(self.root, f"sha256:{sha}")

    def test_corrupt_preexisting_blob_refused_on_put(self):
        sha = sha256_bytes(b"good")
        fan = self.root / sha[:2]
        fan.mkdir(parents=True, exist_ok=True)
        (fan / sha).write_bytes(b"corrupt bytes")  # digest mismatch
        with self.assertRaises(StoreError):
            put_blob(self.root, b"good")

    def test_preexisting_matching_blob_idempotent(self):
        sha1, _ = put_blob(self.root, b"same")
        sha2, _ = put_blob(self.root, b"same")
        self.assertEqual(sha1, sha2)

    def test_blob_files_private_perms(self):
        sha, path = put_blob(self.root, b"secret-ish")
        self.assertEqual(stat_module.S_IMODE(path.stat().st_mode), 0o600)
        fan = self.root / sha[:2]
        self.assertEqual(stat_module.S_IMODE(fan.stat().st_mode), 0o700)

    def test_store_root_symlink_refused(self):
        real = self.tmp / "real-store"
        real.mkdir()
        link = self.tmp / "link-store"
        link.symlink_to(real, target_is_directory=True)
        with self.assertRaises(StoreError):
            artifact_lib.ensure_store_root(link)

    def test_symlinked_fanout_refused(self):
        sha = sha256_bytes(b"data")
        evil = self.tmp / "evil"
        evil.mkdir()
        (self.root / sha[:2]).symlink_to(evil, target_is_directory=True)
        with self.assertRaises(StoreError):
            put_blob(self.root, b"data")

    def test_oversize_blob_refused(self):
        with self.assertRaises(StoreError):
            put_blob(self.root, b"x" * (artifact_lib.MAX_CAPTURE_BYTES + 1))


class PipelineTests(unittest.TestCase):
    def _harness(self):
        h = Harness()
        self.addCleanup(h.close)
        return h

    def test_publish_duplicate_revision(self):
        h = self._harness()
        path = str(h.tmp / "repos" / "bb" / "docs" / "a.md")
        env = tool_completed_envelope(path=path, content="v1", working_directory=str(h.tmp / "repos" / "bb"))
        [d1] = h.sidecar.process(env)
        self.assertEqual(d1.kind, "enqueued")  # NOT published: only enqueued
        self.assertEqual(d1.revision, 1)
        [event1] = h.drain()
        self.assertEqual(entry_bytes(event1), b"v1")

        # Exact replay of the source event: duplicate, nothing new published.
        [d2] = h.sidecar.process(env)
        self.assertEqual(d2.kind, "duplicate")
        self.assertEqual(h.drain(), [])

        # Same logical path, new bytes: revision 2.
        env2 = tool_completed_envelope(path=path, content="v2 body", working_directory=str(h.tmp / "repos" / "bb"))
        [d3] = h.sidecar.process(env2)
        self.assertEqual(d3.kind, "enqueued")
        self.assertEqual(d3.revision, 2)
        [event2] = h.drain()
        self.assertEqual(entry_bytes(event2), b"v2 body")
        self.assertNotEqual(entry_file(event1)["sha256"], entry_file(event2)["sha256"])
        # Same name: the service supersedes the same location; new command id.
        self.assertEqual(event1["data"]["artifact"]["name"], event2["data"]["artifact"]["name"])
        self.assertNotEqual(event1["command_id"], event2["command_id"])

    def test_stale_source_replay_cannot_revert_revision(self):
        # The adversarial replay: v1 event replayed AFTER v2 was captured.
        h = self._harness()
        path = str(h.tmp / "repos" / "bb" / "docs" / "a.md")
        env1 = tool_completed_envelope(path=path, content="v1", working_directory=str(h.tmp / "repos" / "bb"))
        h.sidecar.process(env1)
        h.drain()
        env2 = tool_completed_envelope(path=path, content="v2", working_directory=str(h.tmp / "repos" / "bb"))
        h.sidecar.process(env2)
        h.drain()
        # Stale replay of env1: must NOT mint revision 3 with v1 bytes.
        [d] = h.sidecar.process(env1)
        self.assertEqual(d.kind, "duplicate")
        head = h.state.artifact_head(artifact_id_for("bb", "docs/a.md"))
        self.assertEqual(head["revision"], 2)
        self.assertEqual(head["sha256"], sha256_bytes(b"v2"))
        self.assertEqual(h.drain(), [])

    def test_artifact_and_outbox_are_atomic(self):
        # Crash between the old two-step commit could strand an artifact row
        # whose event was never enqueued. Now one transaction: probe by
        # counting rows after an injected failure is impossible, so assert
        # the invariant directly — every artifact row has an outbox row (or
        # a published marker), and vice versa.
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "a.md"),
            content="atomic",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        h.sidecar.process(env)
        h.drain()
        db = sqlite3.connect(h.tmp / "state.sqlite3")
        artifacts = db.execute("SELECT artifact_id, revision FROM artifacts").fetchall()
        outbox = db.execute("SELECT artifact_id, revision FROM outbox").fetchall()
        db.close()
        self.assertTrue(artifacts)
        self.assertEqual(set(artifacts), set(outbox))

    def test_restart_replays_outbox_only(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "a.md"),
            content="durable",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        h.sidecar.process(env)
        # No drain: simulates crash before send. Close and reopen state.
        h.state.close()
        with SidecarState(h.tmp / "state.sqlite3") as state2:
            sidecar2 = Sidecar(state=state2, store_root=h.store, registry=h.registry)
            sent: list[dict] = []

            async def send(envelope, headers):
                sent.append(envelope)

            results = asyncio.run(sidecar2.drain_outbox_async(send))
            self.assertEqual([r.kind for r in results], ["sent"])
            self.assertEqual(len(sent), 1)
            # Replaying the same source event after restart is a duplicate.
            [d] = sidecar2.process(env)
            self.assertEqual(d.kind, "duplicate")

    def test_a_send_is_not_a_terminal_state_the_row_awaits_its_reply(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "a.md"),
            content="await me",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        h.sidecar.process(env)
        [command] = h.drain()
        row = h.row(command["command_id"])
        self.assertIsNone(row["reply_state"])  # awaiting a terminal reply
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(len(h.state.pending()), 1)
        self.assertEqual(len(h.state.awaiting_commands()), 1)
        # PubAck -> next resend only after the reply wait (default 150 s):
        self.assertGreater(row["next_attempt_at"], time.time() + 120)
        self.assertEqual(h.drain(), [])  # not due yet: no resend
        self.assertNotIn("Bb-Resend", h.sent_headers[0])
        # the artifact head is NOT stamped published until the fact id arrives
        head = h.state.artifact_head(artifact_id_for("bb", "docs/a.md"))
        self.assertIsNone(head["published_event_id"])

    def test_resend_carries_the_same_command_and_the_resend_header(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "a.md"),
            content="resend me",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        h.sidecar.process(env)
        [first] = h.drain()
        h.make_due()
        [second] = h.drain()
        h.make_due()
        [third] = h.drain()
        self.assertEqual(first, second)  # byte-identical: the SAME command
        self.assertEqual(first, third)
        self.assertEqual([hd["Nats-Msg-Id"] for hd in h.sent_headers], [first["command_id"]] * 3)
        self.assertNotIn("Bb-Resend", h.sent_headers[0])
        self.assertEqual(h.sent_headers[1]["Bb-Resend"], "1")
        self.assertEqual(h.sent_headers[2]["Bb-Resend"], "2")
        self.assertEqual(h.row(first["command_id"])["attempts"], 3)

    def test_outbox_publish_failure_keeps_the_row_awaiting_and_backs_off(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "a.md"),
            content="retry me",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        h.sidecar.process(env)

        async def boom(_envelope, _headers):
            raise RuntimeError("transport down")

        results = asyncio.run(h.sidecar.drain_outbox_async(boom))
        self.assertEqual([r.kind for r in results], ["error"])
        pending = h.state.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["attempts"], 1)
        self.assertIn("transport down", pending[0]["last_error"])
        # After a transport error the existing 2 s backoff applies, NOT the reply wait:
        self.assertLess(pending[0]["next_attempt_at"], time.time() + 10)
        # Not marked sent anywhere:
        db = sqlite3.connect(h.tmp / "state.sqlite3")
        pub = db.execute("SELECT published_at FROM outbox").fetchone()[0]
        art = db.execute("SELECT published_event_id FROM artifacts").fetchone()[0]
        db.close()
        self.assertIsNone(pub)
        self.assertIsNone(art)

    def test_hold_on_missing_reply_exhausts_goes_nonzero_and_rearms(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "a.md"),
            content="bounded",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        h.sidecar.process(env)
        import sidecar as sidecar_mod

        # Sent OK every time, but no terminal reply ever arrives.
        for _ in range(sidecar_mod.OUTBOX_MAX_ATTEMPTS):
            h.make_due()
            self.assertEqual(len(h.drain()), 1)
        [row] = h.state.exhausted()  # the visible hold on a missing reply
        self.assertEqual(row["attempts"], sidecar_mod.OUTBOX_MAX_ATTEMPTS)
        # Further drains skip it:
        h.make_due()
        self.assertEqual(h.drain(), [])
        self.assertEqual(len(h.state.exhausted()), 1)
        # Operator re-arm CLI:
        self.assertEqual(h.state.retry_exhausted(), 1)
        self.assertEqual(h.state.exhausted(), [])
        [again] = h.drain()
        self.assertEqual(again["command_id"], row["command_id"])
        # attempts were reset, but this is still a resend of an accepted command:
        self.assertEqual(h.sent_headers[-1]["Bb-Resend"], "1")
        # A late terminal reply still closes it:
        self.assertTrue(h.reply(again))
        self.assertEqual(h.state.exhausted(), [])
        self.assertEqual(h.state.pending(), [])

    def test_outbox_backoff_delays_retry(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "a.md"),
            content="backoff",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        h.sidecar.process(env)
        calls = []

        async def flaky(_e, _h):
            calls.append(1)
            raise RuntimeError("flaky")

        asyncio.run(h.sidecar.drain_outbox_async(flaky))  # attempt 1, next in the future
        asyncio.run(h.sidecar.drain_outbox_async(flaky))  # not due yet -> no call
        self.assertEqual(len(calls), 1)

    # -- terminal replies ----------------------------------------------------

    def _awaiting(self, h, name="a.md", content="reply me"):
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / name),
            content=content,
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        h.sidecar.process(env)
        [command] = h.drain()
        return command

    def test_published_duplicate_and_superseded_replies_are_terminal(self):
        for state in ("published", "duplicate", "superseded"):
            with self.subTest(state=state):
                h = self._harness()
                command = self._awaiting(h)
                fact_id = str(uuid.uuid4())
                self.assertTrue(h.reply(command, state, fact_id=fact_id))
                row = h.row(command["command_id"])
                self.assertEqual(row["reply_state"], state)
                self.assertIsNotNone(row["replied_at"])
                self.assertIsNone(row["next_attempt_at"])
                self.assertEqual(h.state.pending(), [])
                self.assertEqual(h.state.exhausted(), [])
                h.make_due()
                self.assertEqual(h.drain(), [])  # closed: never resent
                head = h.state.artifact_head(artifact_id_for("bb", "docs/a.md"))
                if state == "superseded":
                    # a superseded reply carries no event_ids: no fact to stamp
                    self.assertIsNone(row["fact_id"])
                else:
                    self.assertEqual(row["fact_id"], fact_id)  # event_ids[0]
                    self.assertEqual(head["published_event_id"], fact_id)

    def test_rejected_reply_is_terminal_visible_and_never_resent(self):
        h = self._harness()
        command = self._awaiting(h)
        self.assertTrue(h.reply(command, "rejected", code="name_conflict"))
        row = h.row(command["command_id"])
        self.assertEqual(row["reply_state"], "rejected")
        self.assertEqual(row["last_error"], "name_conflict")
        self.assertEqual([r["command_id"] for r in h.state.rejected()], [command["command_id"]])
        self.assertEqual(h.state.pending(), [])
        h.make_due()
        self.assertEqual(h.drain(), [])

    def test_failed_reply_keeps_the_row_awaiting_and_resends_on_the_backoff(self):
        h = self._harness()
        command = self._awaiting(h)
        self.assertTrue(h.reply(command, "failed", code="store_down"))
        row = h.row(command["command_id"])
        self.assertIsNone(row["reply_state"])
        self.assertEqual(row["last_error"], "store_down")
        self.assertLess(row["next_attempt_at"], time.time() + 10)  # the backoff, not the reply wait
        h.make_due()
        [resent] = h.drain()
        self.assertEqual(resent["command_id"], command["command_id"])
        self.assertEqual(h.sent_headers[-1]["Bb-Resend"], "1")
        self.assertTrue(h.reply(resent, "published"))
        self.assertEqual(h.row(command["command_id"])["reply_state"], "published")

    def test_accepted_reply_is_ignored(self):
        h = self._harness()
        command = self._awaiting(h)
        self.assertFalse(h.reply(command, "accepted"))
        self.assertIsNone(h.row(command["command_id"])["reply_state"])

    def test_foreign_unknown_and_mismatched_replies_are_ignored(self):
        h = self._harness()
        command = self._awaiting(h)
        cid = command["command_id"]
        before = h.row(cid)
        # another client's command_id:
        other = dict(command, command_id=str(uuid.uuid4()))
        self.assertFalse(h.sidecar.handle_reply(reply_for(other)))
        # wrong kind:
        self.assertFalse(h.sidecar.handle_reply(reply_for(command, kind="event")))
        # causationid != data.command_id:
        self.assertFalse(h.sidecar.handle_reply(reply_for(command, causationid=str(uuid.uuid4()))))
        # wrong type:
        self.assertFalse(h.sidecar.handle_reply(reply_for(command, type="bloodbank.project.artifact.published")))
        # garbage:
        for junk in (None, [], "x", {}, {"kind": "reply", "data": "x"}):
            self.assertFalse(h.sidecar.handle_reply(junk))
        self.assertEqual(h.row(cid), before)
        # a reply for an already-closed row is ignored too (no double apply)
        self.assertTrue(h.reply(command, "published"))
        self.assertFalse(h.reply(command, "rejected", code="late"))
        self.assertEqual(h.row(cid)["reply_state"], "published")

    # -- publish.py dedupe ---------------------------------------------------

    def _capture(self, h, content="dedupe me", name="d.md"):
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / name),
            content=content,
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "enqueued", d.detail)
        return env

    @staticmethod
    def _publish_py_command(content: bytes, tool="publish.py"):
        sha = sha256_bytes(content)
        return {
            "type": "bloodbank.project.artifact.create", "kind": "command",
            "data": {"origin": {"tool": tool}, "artifact": {"files": [{"path": "a", "sha256": sha}]}},
        }

    @staticmethod
    def _publish_py_fact(content: bytes, tool="publish.py"):
        return {
            "type": "bloodbank.project.artifact.published",
            "data": {"origin": {"tool": tool}, "artifact": {"files": [
                {"path": "a", "sha256": sha256_bytes(content)}, {"path": "b", "sha256": None}]}},
        }

    def test_the_first_send_waits_the_dedupe_window(self):
        h = Harness(publish_dedupe_s=300)
        self.addCleanup(h.close)
        self._capture(h)
        self.assertEqual(h.drain(), [])  # inside the window: nothing sent
        self.assertEqual(len(h.state.pending()), 1)
        row = h.state.pending()[0]
        self.assertGreater(row["next_attempt_at"], time.time() + 250)
        h.make_due()  # the window elapses, no publish.py seen
        [command] = h.drain()
        self.assertEqual(entry_bytes(command), b"dedupe me")

    def test_command_feed_dedupes_a_capture_publish_py_already_sent(self):
        h = Harness(publish_dedupe_s=300)
        self.addCleanup(h.close)
        self._capture(h, content="dedupe me")
        # publish.py's own command arrives (core feed a) inside the window:
        self.assertEqual(h.sidecar.record_published_command(self._publish_py_command(b"dedupe me")), 1)
        self.assertEqual(h.drain(), [])  # still inside the window
        h.make_due()
        self.assertEqual(h.drain(), [])  # window over: deduped, NOT sent
        [row] = h.state.deduped()
        self.assertEqual(row["reply_state"], "deduped")
        self.assertEqual(h.state.pending(), [])
        self.assertEqual(h.sent, [])
        # the artifact row stays: same bytes again is a plain duplicate
        [d] = h.sidecar.process(tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "d.md"), content="dedupe me",
            working_directory=str(h.tmp / "repos" / "bb")))
        self.assertEqual(d.kind, "duplicate")

    def test_fact_feed_dedupes_too_and_survives_a_sidecar_restart(self):
        h = Harness(publish_dedupe_s=300)
        self.addCleanup(h.close)
        self._capture(h, content="from a fact")
        self.assertEqual(h.sidecar.record_published_fact(self._publish_py_fact(b"from a fact")), 1)
        # restart inside the window: the feed lives in sqlite, not RAM
        h.state.close()
        h.state = SidecarState(h.tmp / "state.sqlite3")
        h.sidecar = Sidecar(state=h.state, store_root=h.store, registry=h.registry, publish_dedupe_s=300)
        h.make_due()
        self.assertEqual(h.drain(), [])
        self.assertEqual(len(h.state.deduped()), 1)

    def test_sidecar_origin_entries_are_never_recorded(self):
        h = Harness(publish_dedupe_s=300)
        self.addCleanup(h.close)
        self._capture(h, content="mine")
        self.assertEqual(
            h.sidecar.record_published_command(self._publish_py_command(b"mine", tool="artifact-sidecar")), 0)
        self.assertEqual(
            h.sidecar.record_published_fact(self._publish_py_fact(b"mine", tool="artifact-sidecar")), 0)
        self.assertFalse(h.state.has_publish_sha(sha256_bytes(b"mine")))
        h.make_due()
        [command] = h.drain()  # the capture is sent
        self.assertEqual(entry_bytes(command), b"mine")
        # the sidecar's OWN command, echoed back by its core subscription, is ignored
        self.assertEqual(h.sidecar.record_published_command(command), 0)

    def test_malformed_feed_messages_are_ignored(self):
        h = self._harness()
        for junk in (None, [], "x", {}, {"type": "bloodbank.project.artifact.create", "kind": "command"},
                     {"type": "bloodbank.project.artifact.create", "kind": "command",
                      "data": {"origin": {"tool": "publish.py"}, "artifact": {"files": "no"}}},
                     {"type": "bloodbank.project.artifact.published", "data": {"origin": 1}},
                     {"type": "bloodbank.project.artifact.published",
                      "data": {"origin": {"tool": "publish.py"}, "artifact": {"files": [{"sha256": "short"}, 3]}}}):
            self.assertEqual(h.sidecar.record_published_command(junk), 0)
            self.assertEqual(h.sidecar.record_published_fact(junk), 0)

    def test_a_different_sha_is_not_deduped(self):
        h = self._harness()
        self._capture(h, content="unique bytes")
        h.sidecar.record_published_command(self._publish_py_command(b"other bytes"))
        [command] = h.drain()
        self.assertEqual(entry_bytes(command), b"unique bytes")

    def test_once_sent_a_late_publish_py_never_dedupes_the_resend(self):
        h = self._harness()
        self._capture(h, content="sent first")
        [command] = h.drain()
        h.sidecar.record_published_command(self._publish_py_command(b"sent first"))
        h.make_due()
        [resent] = h.drain()  # awaiting its reply: it resends, it is not deduped
        self.assertEqual(resent["command_id"], command["command_id"])
        self.assertEqual(h.state.deduped(), [])

    def test_a_tried_first_send_is_never_deduped_later(self):
        # The first send failed in transport (its PubAck may have been lost
        # after the broker stored it): a later publish.py sha must not dedupe it.
        h = self._harness()
        self._capture(h, content="tried once")

        async def boom(_envelope, _headers):
            raise RuntimeError("pub ack lost")

        asyncio.run(h.sidecar.drain_outbox_async(boom))
        h.sidecar.record_published_command(self._publish_py_command(b"tried once"))
        h.make_due()
        [command] = h.drain()
        self.assertEqual(entry_bytes(command), b"tried once")
        self.assertEqual(h.sent_headers[-1]["Bb-Resend"], "1")
        self.assertEqual(h.state.deduped(), [])

    def test_a_reply_that_lands_during_the_send_is_not_reopened(self):
        h = self._harness()
        self._capture(h, content="fast reply")

        async def send_and_reply(envelope, _headers):
            # the service answers before the drain records the PubAck
            self.assertTrue(h.reply(envelope, "published"))

        asyncio.run(h.sidecar.drain_outbox_async(send_and_reply))
        [row] = h.state._db.execute("SELECT * FROM outbox").fetchall()
        self.assertEqual(row["reply_state"], "published")
        self.assertIsNone(row["next_attempt_at"])
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(h.state.pending(), [])

    def test_a_dotfile_capture_entry_is_not_a_hidden_path(self):
        import sidecar as sidecar_mod

        self.assertEqual(sidecar_mod._safe_segment(".memlog.md"), "memlog.md")
        self.assertEqual(sidecar_mod._safe_segment("..."), "")
        h = self._harness()
        (h.tmp / "repos" / "bb" / "_bmad-output").mkdir()
        h.sidecar.process(tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "_bmad-output" / ".memlog.md"), content="log",
            working_directory=str(h.tmp / "repos" / "bb")))
        [command] = h.drain()
        self.assertEqual(command["data"]["artifact"]["entry"], "memlog.md")
        for item in command["data"]["artifact"]["files"]:
            self.assertFalse(item["path"].startswith("."), item["path"])

    # -- size, legacy rows ---------------------------------------------------

    def test_too_large_command_is_a_visible_hold_on_the_live_path(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "big.md"),
            content="x" * (600 * 1024),
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held")
        [hold] = h.state.holds()
        self.assertEqual(
            hold["reason"], "capture too large for an inline command (the sidecar does not stage)")
        self.assertEqual(h.state.pending(), [])  # no outbox row, no artifact row
        self.assertIsNone(h.state.artifact_head(artifact_id_for("bb", "docs/big.md")))
        self.assertEqual(h.drain(), [])
        # bytes are still durable in the store, for the operator
        self.assertEqual(get_blob(h.store, hold["ref"]), b"x" * (600 * 1024))
        # replay: the same hold again is idempotent
        h.sidecar.process(env)
        self.assertEqual(len(h.state.holds()), 1)

    def test_too_large_command_on_the_replay_path_is_an_error(self):
        h = self._harness()
        env = tool_completed_envelope(
            path="/nowhere/big.md", content="y" * (600 * 1024), working_directory=None)
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held")  # unattributed first
        hold_id = h.state.holds()[0]["hold_id"]
        h.state.resolve_hold(hold_id, "bb")
        d = h.sidecar.publish_resolution(hold_id)
        self.assertEqual(d.kind, "error")
        self.assertIn("does not stage", d.detail)
        self.assertEqual(h.state.pending(), [])

    def test_legacy_created_rows_are_migrated_and_never_sent(self):
        import sidecar as sidecar_mod

        tmp = Path(tempfile.mkdtemp(prefix="artifact-legacy-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "state.sqlite3"
        db = sqlite3.connect(path)
        # the PRE-5.2 outbox, exactly as it shipped
        db.executescript(
            "CREATE TABLE outbox (outbox_id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, "
            "artifact_id TEXT, revision INTEGER, envelope_json TEXT NOT NULL, created_at TEXT NOT NULL, "
            "attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL, last_error TEXT, published_at TEXT);"
        )
        old = '{"type": "bloodbank.project.artifact.created"}'
        db.execute("INSERT INTO outbox (event_id, artifact_id, revision, envelope_json, created_at, next_attempt_at, published_at)"
                   " VALUES ('e-published', 'a', 1, ?, '2026-12-01T00:00:00Z', NULL, '2026-12-01T00:00:01Z')", (old,))
        db.execute("INSERT INTO outbox (event_id, artifact_id, revision, envelope_json, created_at, next_attempt_at)"
                   " VALUES ('e-unsent', 'b', 1, ?, '2026-12-01T00:00:00Z', 0)", (old,))
        db.commit()
        db.close()
        with SidecarState(path) as state:
            states = {r["event_id"]: r["reply_state"] for r in state._db.execute("SELECT * FROM outbox")}
            self.assertEqual(states, {"e-published": "legacy", "e-unsent": "legacy"})
            self.assertEqual(state.due(), [])
            self.assertEqual(state.pending(), [])
            self.assertEqual(state.exhausted(), [])
            cols = {r["name"] for r in state._db.execute("PRAGMA table_info(outbox)")}
            self.assertTrue({"command_id", "reply_state", "replied_at", "fact_id"} <= cols)
            sidecar = Sidecar(state=state, store_root=artifact_lib.ensure_store_root(tmp / "s"), registry=ProjectRegistry.from_payload(registry_payload(tmp)))
            sent: list = []

            async def send(e, h):
                sent.append(e)

            asyncio.run(sidecar.drain_outbox_async(send))
            self.assertEqual(sent, [])  # a legacy row is never published
        # idempotent: a second open changes nothing
        with SidecarState(path) as state:
            self.assertEqual(len(state._db.execute("SELECT * FROM outbox WHERE reply_state='legacy'").fetchall()), 2)

    def test_status_counts_cover_every_terminal_state(self):
        h = self._harness()
        command = self._awaiting(h)
        counts = h.state.outbox_counts()
        self.assertEqual(counts, {"awaiting": 1})
        h.reply(command, "published")
        self.assertEqual(h.state.outbox_counts(), {"published": 1})

    def test_missing_attribution_held_not_published(self):
        h = self._harness()
        env = tool_completed_envelope(path="/nowhere/a.md", content="x", working_directory=None)
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held")
        self.assertEqual(h.drain(), [])
        holds = h.state.holds()
        self.assertEqual(len(holds), 1)
        self.assertEqual(holds[0]["sha256"], artifact_lib.sha256_bytes(b"x"))

    def test_hold_identity_keeps_provenance(self):
        # Same bytes, two different source events: two holds, not one merged.
        h = self._harness()
        h.sidecar.process(tool_completed_envelope(path="/nowhere/a.md", content="same", working_directory=None))
        h.sidecar.process(tool_completed_envelope(path="/nowhere/b.md", content="same", working_directory=None))
        holds = h.state.holds()
        self.assertEqual(len(holds), 2)
        self.assertNotEqual(holds[0]["hold_id"], holds[1]["hold_id"])
        self.assertNotEqual(holds[0]["source_event"]["id"], holds[1]["source_event"]["id"])

    def test_ambiguous_wd_outside_registry_held(self):
        h = self._harness()
        env = tool_completed_envelope(
            path="/srv/stray/a.md", content="x",
            working_directory=str(h.tmp / "not-a-repo"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held")

    def test_file_path_escape_from_repo_held(self):
        # A file outside EVERY registered repo, written from a registered
        # cwd: path-first finds no owner, the cwd fallback's containment
        # check holds it (it never rides the cwd's attribution out of the
        # repo).
        h = self._harness()
        env = tool_completed_envelope(
            path="/srv/elsewhere/evil.md",
            content="x",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held")
        self.assertIn("outside the resolved project repo root", h.state.holds()[0]["reason"])

    def test_hold_resolve_and_publish(self):
        h = self._harness()
        env = tool_completed_envelope(path="/nowhere/a.md", content="held body", working_directory=None)
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held")
        hold_id = h.state.holds()[0]["hold_id"]
        self.assertTrue(h.state.resolve_hold(hold_id, "bb"))
        d = h.sidecar.publish_resolution(hold_id)
        self.assertEqual(d.kind, "enqueued", d.detail)
        [event] = h.drain()  # resolution goes through the same command path
        self.assertEqual(event["type"], "bloodbank.project.artifact.create")
        self.assertEqual(event["data"]["origin"]["tool"], "artifact-sidecar")
        self.assertEqual(event["data"]["artifact"]["audience"], "private")
        self.assertEqual(event["causationid"], env["id"])  # the held source event
        self.assertEqual(event["data"]["project"]["slug"], "bb")
        validate_envelope(event)

    def test_status_free_project_with_ok_index_is_attributed(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "p.md"),
            content="planning doc",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "enqueued")

    def test_failing_index_status_excluded(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "broken" / "x.md"),
            content="x",
            working_directory=str(h.tmp / "repos" / "broken"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held")  # broken index -> no attribution

    def test_bytes_durable_before_event(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "b.md"),
            content="bytes first",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        h.sidecar.process(env)
        sha = h.state.artifact_head(artifact_id_for("bb", "docs/b.md"))["sha256"]
        blob = get_blob(h.store, f"sha256:{sha}")
        self.assertEqual(blob, b"bytes first")

    def test_oversize_capture_skipped(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "big.md"),
            content="x" * (artifact_lib.MAX_CAPTURE_BYTES + 1),
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "skipped")

    def test_unsupported_write_family_reported(self):
        h = self._harness()
        env = tool_completed_envelope(tool="write", path=None, content=None)
        env["data"]["arguments"] = {"path": "/x/a.md"}
        env["data"]["working_directory"] = str(h.tmp / "repos" / "bb")
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "unsupported")

    def test_inline_denied_location_not_persisted(self):
        # .env content arriving via an inline write is never persisted.
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / ".env"),
            content="SECRET=1",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "skipped")
        self.assertEqual(h.state.holds(), [])
        self.assertEqual(h.state.pending(), [])
        # And the bytes never entered the store:
        with self.assertRaises(StoreError):
            get_blob(h.store, "sha256:" + sha256_bytes(b"SECRET=1"))

    def test_inline_config_json_not_persisted(self):
        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "config" / "app.json"),
            content='{"a": 1}',
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "skipped")

    def test_candidate_exception_contained(self):
        # One candidate blowing up must not kill processing of siblings.
        h = self._harness()
        reply = "```mermaid\ngraph TD\nA-->B\n```"
        env = turn_completed_envelope(reply_text=reply, working_directory=str(h.tmp / "repos" / "bb"))
        original = discovery.from_turn_completed

        def poisoned(envelope, **kw):
            raise RuntimeError("adapter exploded")

        discovery.from_turn_completed = poisoned
        try:
            ds = h.sidecar.process(env)
        finally:
            discovery.from_turn_completed = original
        self.assertEqual(len(ds), 1)
        self.assertEqual(ds[0].kind, "error")
        self.assertIn("adapter exploded", ds[0].detail)

    def test_invalid_command_is_an_error_and_commits_nothing(self):
        # Matrix row "Live capture": an invalid command is an `error`
        # disposition and nothing (artifact row, outbox, ledger) is committed.
        import sidecar as sidecar_mod

        h = self._harness()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "invalid.md"),
            content="never committed",
            working_directory=str(h.tmp / "repos" / "bb"),
        )

        def reject(_envelope):
            raise ContractViolation("forced invalid command")

        with unittest.mock.patch.object(sidecar_mod, "validate_envelope", reject):
            [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "error")
        self.assertIn("envelope failed validation", d.detail)
        self.assertEqual(h.state.pending(), [])
        self.assertEqual(h.drain(), [])
        db = h.state._db
        self.assertEqual(db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)


class WorktreeTests(unittest.TestCase):
    """Git-identity attribution: worktrees and nested repos."""

    def _world(self):
        tmp = Path(tempfile.mkdtemp(prefix="artifact-wt-test-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        # umbrella repo (enrolled as 'umb') with a real git dir
        umb = tmp / "code" / "umb"
        (umb / "docs").mkdir(parents=True)
        subprocess.run(["git", "-C", str(umb), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(umb), "commit", "--allow-empty", "-m", "init", "-q"], check=True)
        # enrolled child repo bb, a linked WORKTREE of another repo 'bbmain'
        bbmain = tmp / "code" / "bbmain"
        bbmain.mkdir(parents=True)
        subprocess.run(["git", "-C", str(bbmain), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(bbmain), "commit", "--allow-empty", "-m", "init", "-q"], check=True)
        wt = tmp / "code" / "umb" / "bb-worktree"  # physically INSIDE umbrella
        subprocess.run(
            ["git", "-C", str(bbmain), "worktree", "add", "--detach", str(wt)], check=True
        )
        payload = {
            "schema_version": 1,
            "projects": {
                "umb": {"name": "Umbrella", "slug": "umb", "repo_path": str(umb)},
                "bb": {"name": "Bloodbank", "slug": "bb", "repo_path": str(bbmain)},
            },
            "__registry_status": {"umb": {"status": "ok"}, "bb": {"status": "ok"}},
        }
        registry = ProjectRegistry.from_payload(payload)
        store = artifact_lib.ensure_store_root(tmp / "store")
        return tmp, registry, store, umb, wt, bbmain

    def test_subdirectory_cwd_attributes_to_enclosing_repo(self):
        # Regression (found deploying live): a session rooted in <repo>/native
        # made git print a RELATIVE common dir ('../.git') that was resolved
        # against the toplevel, so the identity never matched and the
        # capture was held instead of attributed.
        tmp, registry, store, umb, wt, bbmain = self._world()
        sub = bbmain / "native" / "godot"
        sub.mkdir(parents=True)
        self.assertEqual(
            artifact_lib.git_repo_identity(str(sub)),
            artifact_lib.git_repo_identity(str(bbmain)),
        )
        with SidecarState(tmp / "state.sqlite3") as state:
            sidecar = Sidecar(state=state, store_root=store, registry=registry)
            env = tool_completed_envelope(
                path=str(bbmain / "_bmad-output" / "implementation-artifacts" / "s.md"),
                content="spec",
                working_directory=str(sub),
                delivered=False,
            )
            [d] = sidecar.process(env)
            self.assertEqual(d.kind, "enqueued", d.detail)
            self.assertIsNotNone(
                state.artifact_head(artifact_id_for("bb", "_bmad-output/implementation-artifacts/s.md"))
            )

    def test_worktree_attributes_to_owning_repo_not_umbrella(self):
        tmp, registry, store, umb, wt, bbmain = self._world()
        with SidecarState(tmp / "state.sqlite3") as state:
            sidecar = Sidecar(state=state, store_root=store, registry=registry)
            env = tool_completed_envelope(
                path=str(wt / "docs" / "d.md"),
                content="worktree doc",
                working_directory=str(wt),
            )
            [d] = sidecar.process(env)
            self.assertEqual(d.kind, "enqueued", d.detail)
            head = state.artifact_head(artifact_id_for("bb", "docs/d.md"))
            self.assertIsNotNone(head)  # attributed to bb, NOT umb

    def test_foreign_nested_repo_held_not_umbrella(self):
        tmp, registry, store, umb, wt, bbmain = self._world()
        # A repo inside the umbrella that belongs to NO enrolled project.
        stray = umb / "stray"
        stray.mkdir()
        subprocess.run(["git", "-C", str(stray), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(stray), "commit", "--allow-empty", "-m", "i", "-q"], check=True)
        with SidecarState(tmp / "state.sqlite3") as state:
            sidecar = Sidecar(state=state, store_root=store, registry=registry)
            env = tool_completed_envelope(
                path=str(stray / "notes.md"),
                content="stray content",
                working_directory=str(stray),
            )
            [d] = sidecar.process(env)
            self.assertEqual(d.kind, "held")  # never attributed to the umbrella

    def test_umbrella_docs_still_attributed_to_umbrella(self):
        tmp, registry, store, umb, wt, bbmain = self._world()
        with SidecarState(tmp / "state.sqlite3") as state:
            sidecar = Sidecar(state=state, store_root=store, registry=registry)
            env = tool_completed_envelope(
                path=str(umb / "docs" / "top.md"),
                content="umbrella doc",
                working_directory=str(umb),
            )
            [d] = sidecar.process(env)
            self.assertEqual(d.kind, "enqueued")
            head = state.artifact_head(artifact_id_for("umb", "docs/top.md"))
            self.assertIsNotNone(head)


class ProjectorTests(unittest.TestCase):
    def _world(self):
        tmp = Path(tempfile.mkdtemp(prefix="artifact-proj-test-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "repos" / "bb" / "docs").mkdir(parents=True)
        registry = ProjectRegistry.from_payload(registry_payload(tmp))
        store = artifact_lib.ensure_store_root(tmp / "store")
        state = SidecarState(tmp / "sidecar.sqlite3")
        self.addCleanup(state.close)
        sidecar = Sidecar(state=state, store_root=store, registry=registry)

        class H:
            tmp: Path
            registry: ProjectRegistry
            store: Path
            state: SidecarState
            sidecar: Sidecar

        h = H()
        h.tmp = tmp
        h.registry = registry
        h.store = store
        h.state = state
        h.sidecar = sidecar
        return h

    def _projector(self, harness, mapping: dict[str, str], vault: Path, *, create_targets: bool = True):
        if create_targets:
            # The projector never creates a project dir; a real vault has them.
            for target in mapping.values():
                (vault / target).mkdir(parents=True, exist_ok=True)
        writer = projector_main.VaultWriter(vault, mapping)
        state = projector_main.ProjectorState(harness.tmp / "proj.sqlite3")
        self.addCleanup(state.close)
        proj = projector_main.Projector(
            state=state, writer=writer, store_root=harness.store, tz="America/New_York"
        )
        return proj

    def _artifact_event(self, harness, *, content="the artifact", time="2026-10-17T02:30:00Z", path=None):
        env = tool_completed_envelope(
            path=path or str(harness.tmp / "repos" / "bb" / "docs" / "note.md"),
            content=content,
            working_directory=str(harness.tmp / "repos" / "bb"),
            time=time,
        )
        return legacy_created_from(harness.sidecar, env)

    def test_projection_writes_under_explicit_mapping_and_local_date(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h)  # 02:30Z -> 2026-10-16 in NY
        result = proj.handle(event)
        self.assertEqual(result["kind"], "projected", result)
        target = vault / "Projects" / "Bloodbank" / "2026-10-16" / "note.md"
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), b"the artifact")

    def test_late_night_event_rolls_to_next_day(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h, time="2026-10-17T04:30:00Z")  # 00:30 NY on the 17th
        result = proj.handle(event)
        self.assertEqual(result["kind"], "projected")
        self.assertTrue((vault / "Projects" / "Bloodbank" / "2026-10-17" / "note.md").exists())

    def test_unmapped_slug_is_durable_hold_not_lost(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"other": "Projects/Other"}, vault)
        event = self._artifact_event(h)  # bb event
        result = proj.handle(event)
        self.assertEqual(result["kind"], "held")
        date_dir = vault / "Projects" / "Bloodbank" / "2026-10-16"
        self.assertFalse(date_dir.exists())  # no projection anywhere
        # DURABLE (not a RAM set): visible in state, resolvable, replayable.
        holds = proj.state.holds()
        self.assertEqual(len(holds), 1)
        self.assertEqual(holds[0]["kind"], "unmapped")
        self.assertIn("no explicit vault mapping", holds[0]["reason"])
        # The envelope is preserved for later projection:
        env = proj.state.hold_envelope(holds[0]["hold_id"])
        self.assertEqual(env["id"], event["id"])
        # Replay after mapping is added projects it:
        proj.writer.mapping["bb"] = "Projects/Bloodbank"
        (vault / "Projects" / "Bloodbank").mkdir(parents=True)
        proj.state.resolve_hold(holds[0]["hold_id"], {"mapped_to": "Projects/Bloodbank"})
        result2 = proj.handle(env)
        self.assertEqual(result2["kind"], "projected", result2)
        self.assertTrue((vault / "Projects" / "Bloodbank" / "2026-10-16" / "note.md").exists())

    def test_hold_resolve_map_cli_projects_held_envelope(self):
        h = self._world()
        vault = h.tmp / "vault"
        mapping_file = h.tmp / "mapping.json"
        mapping_file.write_text(json.dumps({"other": "Projects/Other"}))
        state_db = h.tmp / "projector.sqlite3"
        proj = self._projector(h, {"other": "Projects/Other"}, vault)
        proj.state = projector_main.ProjectorState(state_db)
        self.assertEqual(proj.handle(self._artifact_event(h))["kind"], "held")
        proj.state.close()
        (vault / "Projects" / "Bloodbank").mkdir(parents=True)
        import argparse
        args = argparse.Namespace(
            status=False, plan=False, holds=False, all=False, once=False,
            hold_resolve_map=["bb", "Projects/Bloodbank"], hold_retry=False,
            mapping=str(mapping_file), vault_root=str(vault),
        )
        env = {"ARTIFACT_VAULT_STATE_DB": str(state_db), "ARTIFACT_VAULT_STORE": str(h.store)}
        with unittest.mock.patch.dict(os.environ, env):
            rc = asyncio.run(projector_main.amain(args))
        self.assertEqual(rc, 0)
        self.assertTrue((vault / "Projects" / "Bloodbank" / "2026-10-16" / "note.md").exists())
        with projector_main.ProjectorState(state_db) as st:
            self.assertEqual(st.holds(), [])

    def test_missing_project_dir_is_held_never_recreated(self):
        # 2026-11-14: the vault's Projects/ moved to Ideas/Projects/ and the
        # projector regrew a shadow Projects/ at the root. Never again.
        h = self._world()
        vault = h.tmp / "vault"
        vault.mkdir()
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault, create_targets=False)
        self.assertIn("bb", proj.writer.missing_targets())
        result = proj.handle(self._artifact_event(h))
        self.assertEqual(result["kind"], "held", result)
        self.assertFalse((vault / "Projects").exists())  # no shadow tree
        [hold] = proj.state.holds()
        self.assertEqual(hold["kind"], "missing-target")
        self.assertIn("does not exist", hold["reason"])

    def test_symlinked_project_dir_is_held(self):
        h = self._world()
        vault = h.tmp / "vault"
        (vault / "Elsewhere").mkdir(parents=True)
        (vault / "Projects").mkdir()
        (vault / "Projects" / "Bloodbank").symlink_to(vault / "Elsewhere")
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault, create_targets=False)
        result = proj.handle(self._artifact_event(h))
        self.assertEqual(result["kind"], "held", result)
        self.assertEqual(list((vault / "Elsewhere").iterdir()), [])

    def _decision(self, slug, action, target, hold_kind="unmapped"):
        import resolver
        return resolver.Decision(slug=slug, hold_kind=hold_kind, action=action, target=target,
                                 confidence=0.9, decider="jev", reason="test", candidates=[],
                                 fingerprint="fp")

    def test_resolution_maps_existing_folder_and_projects_held(self):
        h = self._world()
        vault = h.tmp / "vault"
        (vault / "Projects" / "Other").mkdir(parents=True)
        (vault / "Projects" / "BB-Home").mkdir(parents=True)
        mapping_file = h.tmp / "mapping.json"
        mapping_file.write_text(json.dumps({"$comment": "keep me", "other": "Projects/Other"}))
        proj = self._projector(h, {"other": "Projects/Other"}, vault)
        proj.mapping_path = mapping_file
        self.assertEqual(proj.handle(self._artifact_event(h))["kind"], "held")
        result = proj.finish_resolution(self._decision("bb", "map", "Projects/BB-Home"), apply=True)
        self.assertEqual(result["outcome"]["projected"], 1, result)
        self.assertTrue((vault / "Projects" / "BB-Home" / "2026-10-16" / "note.md").exists())
        written = json.loads(mapping_file.read_text())
        self.assertEqual(written["$comment"], "keep me")  # operator comments survive
        self.assertEqual(written["bb"], "Projects/BB-Home")
        self.assertEqual(proj.writer.mapping["bb"], "Projects/BB-Home")
        self.assertEqual(proj.state.holds(), [])
        [row] = proj.state.resolutions()
        self.assertEqual((row["slug"], row["action"], row["applied"]), ("bb", "map", 1))

    def test_resolution_create_makes_only_the_leaf(self):
        h = self._world()
        vault = h.tmp / "vault"
        (vault / "Projects").mkdir(parents=True)
        mapping_file = h.tmp / "mapping.json"
        mapping_file.write_text(json.dumps({"other": "Projects/Other"}))
        proj = self._projector(h, {"other": "Projects/Other"}, vault)
        proj.mapping_path = mapping_file
        proj.handle(self._artifact_event(h))
        out = proj.apply_decision(self._decision("bb", "create", "Projects/Bloodbank"))
        self.assertTrue(out["applied"], out)
        self.assertTrue((vault / "Projects" / "Bloodbank" / "2026-10-16" / "note.md").exists())
        # A create under a missing parent is refused, never mkdir -p:
        out2 = proj.apply_decision(self._decision("zz", "create", "Nowhere/Deep/ZZ"))
        self.assertFalse(out2["applied"])
        self.assertFalse((vault / "Nowhere").exists())

    def test_resolution_refuses_unsafe_target(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"other": "Projects/Other"}, vault)
        proj.mapping_path = h.tmp / "mapping.json"
        for bad in ("../escape", "/abs", "Projects/.hidden"):
            self.assertFalse(proj.apply_decision(self._decision("bb", "create", bad))["applied"], bad)

    def test_mapping_allows_shared_folder_but_not_two_spellings(self):
        f = Path(tempfile.mkdtemp()) / "m.json"
        self.addCleanup(shutil.rmtree, f.parent, True)
        f.write_text(json.dumps({"tolt": "Projects/TowerOfLostThings",
                                 "lost-things-forge": "Projects/TowerOfLostThings"}))
        self.assertEqual(len(projector_main.load_mapping(str(f))), 2)
        f.write_text(json.dumps({"a": "Projects/Tolt", "b": "Projects/tolt"}))
        with self.assertRaises(projector_main.MappingError):
            projector_main.load_mapping(str(f))

    def test_mapped_slug_leftover_holds_reproject_without_redeciding(self):
        h = self._world()
        vault = h.tmp / "vault"
        mapping_file = h.tmp / "mapping.json"
        mapping_file.write_text(json.dumps({"other": "Projects/Other"}))
        proj = self._projector(h, {"other": "Projects/Other"}, vault)
        proj.mapping_path = mapping_file
        self.assertEqual(proj.handle(self._artifact_event(h))["kind"], "held")
        # The mapping lands but the re-projection never ran (crash, hand edit):
        (vault / "Projects" / "Bloodbank").mkdir(parents=True)
        proj.write_mapping("bb", "Projects/Bloodbank")
        with unittest.mock.patch.object(proj, "decide", side_effect=AssertionError("must not re-decide")):
            out = proj.resolve("bb", registry={}, apply=True)
        self.assertEqual(out["action"], "reproject")
        self.assertEqual(out["outcome"]["projected"], 1)
        self.assertEqual(proj.state.holds(), [])
        self.assertEqual(json.loads(mapping_file.read_text())["bb"], "Projects/Bloodbank")

    def test_resolver_never_remaps_a_live_slug(self):
        h = self._world()
        vault = h.tmp / "vault"
        (vault / "Projects" / "Elsewhere").mkdir(parents=True)
        mapping_file = h.tmp / "mapping.json"
        mapping_file.write_text(json.dumps({"bb": "Projects/Bloodbank"}))
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        proj.mapping_path = mapping_file
        out = proj.prepare_decision(self._decision("bb", "map", "Projects/Elsewhere"))
        self.assertFalse(out["applied"])
        self.assertIn("not remapping", out["detail"])
        self.assertEqual(json.loads(mapping_file.read_text())["bb"], "Projects/Bloodbank")

    def test_failed_mapping_write_rolls_back_created_folder(self):
        h = self._world()
        vault = h.tmp / "vault"
        (vault / "Projects").mkdir(parents=True)
        proj = self._projector(h, {"other": "Projects/Other"}, vault)
        proj.mapping_path = None  # the write must fail
        out = proj.prepare_decision(self._decision("bb", "create", "Projects/Bloodbank"))
        self.assertFalse(out["applied"])
        self.assertFalse((vault / "Projects" / "Bloodbank").exists())

    def test_transient_hold_is_reasked_but_real_jev_hold_is_skipped(self):
        h = self._world()
        proj = self._projector(h, {"other": "Projects/Other"}, h.tmp / "vault")
        d = self._decision("bb", "hold", None)
        d.decider = "none"
        proj.state.record_resolution(d.to_json(), applied=False, outcome=None)
        self.assertIsNone(proj.known_hold_fingerprint("bb"))
        d.decider = "jev"
        proj.state.record_resolution(d.to_json(), applied=False, outcome=None)
        self.assertEqual(proj.known_hold_fingerprint("bb"), "fp")
        self.assertIsNone(proj.known_hold_fingerprint("bb", force=True))

    def test_runtime_resolves_held_slug_and_requeues_relatives(self):
        import resolver
        h = self._world()
        vault = h.tmp / "vault"
        (vault / "Projects").mkdir(parents=True)
        mapping_file = h.tmp / "mapping.json"
        mapping_file.write_text(json.dumps({"other": "Projects/Other"}))
        proj = self._projector(h, {"other": "Projects/Other"}, vault)
        proj.mapping_path = mapping_file
        self.assertEqual(proj.handle(self._artifact_event(h))["kind"], "held")
        registry = {"bb": {"repo_path": "/r/bb"}, "bb-child": {"repo_path": "/r/bb/child"}}
        # A related child slug is also held:
        child_env = json.loads(json.dumps(self._artifact_event(h, content="child", path=str(h.tmp / "repos" / "bb" / "docs" / "c.md"))))
        child_env["id"] = str(uuid.uuid4())
        child_env["data"]["project"]["slug"] = "bb-child"
        proj.state.add_hold(kind="unmapped", reason="t", event_id=child_env["id"], envelope=child_env)
        decided = []

        def fake_decide(slug, kind, **kw):
            decided.append(slug)
            if slug == "bb":
                return self._decision("bb", "create", "Projects/Bloodbank")
            held = self._decision(slug, "hold", None)
            held.jev = {"error": "Jev unreachable"}  # a transient hold: no default landing, the cooldown applies
            return held

        rt = projector_main.Runtime(proj, resolve_mode="auto")

        async def go():
            with unittest.mock.patch.object(resolver, "fetch_registry", return_value=registry), \
                    unittest.mock.patch.object(proj, "decide", side_effect=fake_decide):
                rt.schedule_resolution("bb")
                for _ in range(200):
                    await asyncio.sleep(0.01)
                    if not rt._tasks:
                        break

        asyncio.run(go())
        self.assertEqual(decided, ["bb", "bb-child"])  # child re-asked after parent mapped
        self.assertTrue((vault / "Projects" / "Bloodbank" / "2026-10-16" / "note.md").exists())
        self.assertIn("bb-child", rt._last_hold_at)  # held -> cooldown
        self.assertNotIn("bb", rt._last_hold_at)

    def test_runtime_failure_sets_cooldown(self):
        h = self._world()
        proj = self._projector(h, {"other": "Projects/Other"}, h.tmp / "vault")
        rt = projector_main.Runtime(proj, resolve_mode="auto")

        async def go():
            with unittest.mock.patch.object(proj, "decide", side_effect=RuntimeError("boom")):
                rt.schedule_resolution("bb")
                for _ in range(200):
                    await asyncio.sleep(0.01)
                    if not rt._tasks:
                        break
                rt.schedule_resolution("bb")  # inside the cooldown: not rescheduled
                self.assertEqual(rt._tasks, set())

        asyncio.run(go())
        self.assertIn("bb", rt._last_hold_at)

    def test_hold_retry_cli_projects_once_dir_restored(self):
        h = self._world()
        vault = h.tmp / "vault"
        vault.mkdir()
        mapping_file = h.tmp / "mapping.json"
        mapping_file.write_text(json.dumps({"bb": "Projects/Bloodbank"}))
        state_db = h.tmp / "projector.sqlite3"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault, create_targets=False)
        proj.state = projector_main.ProjectorState(state_db)
        self.assertEqual(proj.handle(self._artifact_event(h))["kind"], "held")
        proj.state.close()
        import argparse

        def run(**kw):
            base = dict(
                status=False, plan=False, holds=False, all=False, once=False,
                hold_resolve_map=None, hold_retry=False,
                mapping=str(mapping_file), vault_root=str(vault),
            )
            base.update(kw)
            env = {"ARTIFACT_VAULT_STATE_DB": str(state_db), "ARTIFACT_VAULT_STORE": str(h.store)}
            with unittest.mock.patch.dict(os.environ, env):
                return asyncio.run(projector_main.amain(argparse.Namespace(**base)))

        # Status is loud while the dir is missing:
        self.assertEqual(run(status=True), 1)
        # Retry while still missing: stays held, nothing created.
        self.assertEqual(run(hold_retry=True), 0)
        self.assertFalse((vault / "Projects").exists())
        # Operator restores the dir; retry projects and resolves the hold.
        (vault / "Projects" / "Bloodbank").mkdir(parents=True)
        self.assertEqual(run(hold_retry=True), 0)
        self.assertTrue((vault / "Projects" / "Bloodbank" / "2026-10-16" / "note.md").exists())
        with projector_main.ProjectorState(state_db) as st:
            self.assertEqual(st.holds(), [])
        self.assertEqual(run(status=True), 0)

    def test_malformed_envelope_deadlettered_before_writes(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h)
        # Corrupt the envelope in a way the schema catches (ref != sha):
        event["data"]["artifact"]["content"]["ref"] = "sha256:" + "0" * 64
        result = proj.handle(event)
        self.assertEqual(result["kind"], "deadletter")
        holds = proj.state.holds()
        self.assertEqual(holds[0]["kind"], "malformed")
        # Nothing was written to the vault (the pre-existing project dir only):
        self.assertEqual([p for p in vault.rglob("*") if not p.is_dir()], [])

    def test_missing_source_blob_is_retryable_error_not_projected(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h)
        # Make the blob vanish (store root swap):
        empty_store = artifact_lib.ensure_store_root(h.tmp / "empty-store")
        proj.store_root = empty_store
        result = proj.handle(event)
        self.assertEqual(result["kind"], "error")
        self.assertIn("retry", result["detail"])
        # NOT recorded as projected:
        self.assertEqual(proj.state.counts(), {})
        # Replay with the store back works:
        proj.store_root = h.store
        result2 = proj.handle(event)
        self.assertEqual(result2["kind"], "projected", result2)

    def test_no_overwrite_conflict_gets_deterministic_suffix(self):
        h = self._world()
        vault = h.tmp / "vault"
        date_dir = vault / "Projects" / "Bloodbank" / "2026-10-16"
        date_dir.mkdir(parents=True)
        (date_dir / "note.md").write_bytes(b"operator's own note")
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h)
        result = proj.handle(event)
        self.assertEqual(result["kind"], "projected")
        self.assertEqual((date_dir / "note.md").read_bytes(), b"operator's own note")
        sha = event["data"]["artifact"]["sha256"]
        suffixed = date_dir / f"note-{sha[:8]}.md"
        self.assertTrue(suffixed.exists())
        self.assertEqual(suffixed.read_bytes(), b"the artifact")
        # The ACTUAL path (suffixed) is recorded, not the original:
        row = proj.state._db.execute("SELECT vault_path FROM projections").fetchone()
        self.assertEqual(row["vault_path"], str(suffixed))

    def test_identical_bytes_idempotent(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h)
        self.assertEqual(proj.handle(event)["kind"], "projected")
        dup = proj.handle(dict(event))  # replay of the same bus message
        self.assertEqual(dup["kind"], "duplicate")
        files = list((vault / "Projects" / "Bloodbank" / "2026-10-16").iterdir())
        self.assertEqual(len(files), 1)

    def test_crash_after_file_before_db_replay_no_duplicate(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h)
        # Simulate crash: write happens, DB record does not.
        sha = event["data"]["artifact"]["sha256"]
        base = vault / "Projects" / "Bloodbank" / "2026-10-16" / "note.md"
        proj.writer.write(path=base, data=b"the artifact", sha=sha)
        # Now the projector processes the same event fresh (new state db
        # simulates the lost DB record):
        proj2 = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        result = proj2.handle(event)
        self.assertEqual(result["kind"], "projected")
        files = list((vault / "Projects" / "Bloodbank" / "2026-10-16").iterdir())
        self.assertEqual(len(files), 1)  # identical bytes found, no duplicate

    def test_render_pair_written_with_own_extension(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h)
        render_bytes = b"<svg>rendered</svg>"
        sha, _ = artifact_lib.put_blob(h.store, render_bytes)
        event["data"]["artifact"]["render"] = {
            "media_type": "image/svg+xml",
            "sha256": sha,
            "bytes": len(render_bytes),
            "content": {"storage": "content-addressed", "ref": f"sha256:{sha}"},
        }
        result = proj.handle(event)
        self.assertEqual(result["kind"], "projected", result)
        date_dir = vault / "Projects" / "Bloodbank" / "2026-10-16"
        self.assertTrue((date_dir / "note.md").exists())
        # Render extension from ITS OWN media type (svg), not source's (.md):
        self.assertTrue((date_dir / "note.render.svg").exists())
        self.assertEqual((date_dir / "note.render.svg").read_bytes(), render_bytes)

    def test_render_for_mermaid_source_gets_mmd_extension(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        reply = "```mermaid\ngraph TD\nA-->B\n```"
        env = turn_completed_envelope(
            reply_text=reply, working_directory=str(h.tmp / "repos" / "bb")
        )
        event = legacy_created_from(h.sidecar, env)
        render_bytes = b"<svg>mermaid render</svg>"
        sha, _ = artifact_lib.put_blob(h.store, render_bytes)
        event["data"]["artifact"]["render"] = {
            "media_type": "image/svg+xml",
            "sha256": sha,
            "bytes": len(render_bytes),
            "content": {"storage": "content-addressed", "ref": f"sha256:{sha}"},
        }
        result = proj.handle(event)
        self.assertEqual(result["kind"], "projected", result)
        files = sorted(p.name for p in (vault / "Projects" / "Bloodbank" / "2026-10-16").iterdir())
        # diagram title is digest-named with .mmd source ext; render twin gets
        # ITS OWN media type's extension (.svg):
        diagrams = [p for p in files if "diagram" in p]
        self.assertEqual(len(diagrams), 2)  # source .mmd + render .render.svg
        self.assertTrue(any(f.endswith(".mmd") for f in diagrams))
        self.assertTrue(any(f.endswith(".render.svg") for f in diagrams))

    def test_missing_render_blob_is_retryable_not_projected(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h)
        render_bytes = b"<svg>gone</svg>"
        sha, _ = artifact_lib.put_blob(h.store, render_bytes)
        event["data"]["artifact"]["render"] = {
            "media_type": "image/svg+xml",
            "sha256": sha,
            "bytes": len(render_bytes),
            "content": {"storage": "content-addressed", "ref": f"sha256:{sha}"},
        }
        # Remove the render blob (crash between sidecar and projector, or GC):
        (h.store / sha[:2] / sha).unlink()
        result = proj.handle(event)
        self.assertEqual(result["kind"], "error")
        self.assertIn("render", result["detail"])
        # Nothing half-written: no source file either (validated pre-write).
        self.assertFalse(list((vault / "Projects" / "Bloodbank").rglob("note.md")))

    def test_declared_bytes_mismatch_rejected(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h)
        event["data"]["artifact"]["bytes"] = 999999
        result = proj.handle(event)
        self.assertEqual(result["kind"], "error")
        self.assertIn("declared bytes", result["detail"])

    def test_symlinked_date_dir_refused(self):
        h = self._world()
        vault = h.tmp / "vault"
        target = h.tmp / "evil-target"
        target.mkdir()
        (target / "stolen.md").write_text("pwn")
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h)
        # Attacker pre-plants a symlinked DATE dir inside the project dir:
        proj_dir = vault / "Projects" / "Bloodbank"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "2026-10-16").symlink_to(target, target_is_directory=True)
        result = proj.handle(event)
        self.assertEqual(result["kind"], "error", result)
        self.assertFalse((target / "note.md").exists())

    def test_symlinked_final_file_not_overwritten_or_followed(self):
        h = self._world()
        vault = h.tmp / "vault"
        outside = h.tmp / "outside.bin"
        outside.write_bytes(b"precious")
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        event = self._artifact_event(h)
        date_dir = vault / "Projects" / "Bloodbank" / "2026-10-16"
        date_dir.mkdir(parents=True)
        (date_dir / "note.md").symlink_to(outside)
        result = proj.handle(event)
        # Symlink at destination is refused (never followed, never replaced):
        self.assertEqual(result["kind"], "error", result)
        self.assertEqual(outside.read_bytes(), b"precious")
        self.assertTrue((date_dir / "note.md").is_symlink())

    def test_projector_never_ingests_own_projection_events(self):
        h = self._world()
        vault = h.tmp / "vault"
        proj = self._projector(h, {"bb": "Projects/Bloodbank"}, vault)
        foreign = {"type": "bloodbank.agent.tool.completed", "id": str(uuid.uuid4()), "data": {}}
        result = proj.handle(foreign)
        self.assertEqual(result["kind"], "ignored")

    def test_sidecar_ignores_artifact_events(self):
        h = self._world()
        event = {"type": "bloodbank.project.artifact.created", "id": str(uuid.uuid4()), "data": {}}
        self.assertEqual(h.sidecar.process(event), [])

    def test_mapping_validation(self):
        tmp = Path(tempfile.mkdtemp(prefix="mapping-test-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        good = tmp / "m.json"
        good.write_text(json.dumps({"bb": "Projects/Bloodbank"}))
        self.assertEqual(projector_main.load_mapping(str(good)), {"bb": "Projects/Bloodbank"})
        bad = tmp / "bad.json"
        bad.write_text(json.dumps({"bb": "/etc/passwd"}))
        with self.assertRaises(projector_main.MappingError):
            projector_main.load_mapping(str(bad))
        trav = tmp / "t.json"
        trav.write_text(json.dumps({"bb": "../outside"}))
        with self.assertRaises(projector_main.MappingError):
            projector_main.load_mapping(str(trav))
        coll = tmp / "c.json"
        coll.write_text(json.dumps({"bb": "Projects/Bloodbank", "BB": "projects/bloodbank"}))
        with self.assertRaises(projector_main.MappingError):
            projector_main.load_mapping(str(coll))
        hidden = tmp / "h.json"
        hidden.write_text(json.dumps({"bb": ".hidden/dir"}))
        with self.assertRaises(projector_main.MappingError):
            projector_main.load_mapping(str(hidden))

    def test_state_db_is_private(self):
        h = self._world()
        state = projector_main.ProjectorState(h.tmp / "perms.sqlite3")
        self.addCleanup(state.close)
        self.assertEqual(
            stat_module.S_IMODE((h.tmp / "perms.sqlite3").stat().st_mode), 0o600
        )


class RegistryTests(unittest.TestCase):
    def test_deepest_repo_wins(self):
        payload = {
            "schema_version": 1,
            "projects": {
                "outer": {"name": "Outer", "slug": "outer", "repo_path": "/repos", "project_id": "outer"},
                "inner": {"name": "Inner", "slug": "inner", "repo_path": "/repos/inner", "project_id": "inner"},
            },
        }
        reg = ProjectRegistry.from_payload(payload)
        ref = reg.resolve_by_repo_path("/repos/inner/sub")
        self.assertIsNotNone(ref)
        self.assertEqual(ref.slug, "inner")

    def test_bad_schema_version_refused(self):
        with self.assertRaises(RegistryError):
            ProjectRegistry.from_payload({"schema_version": 2, "projects": {}})

    def test_empty_projects_refused(self):
        with self.assertRaises(RegistryError):
            ProjectRegistry.from_payload({"schema_version": 1, "projects": {}})

    def test_invalid_slug_refused(self):
        with self.assertRaises(RegistryError):
            ProjectRegistry.from_payload(
                {"schema_version": 1, "projects": {"x": {"slug": "Bad Slug!", "repo_path": "/x"}}}
            )

    def test_validate_event_project(self):
        payload = registry_payload(Path("/tmp/x"))
        reg = ProjectRegistry.from_payload(payload)
        reg.validate_event_project({"slug": "bb", "name": "Bloodbank"})
        with self.assertRaises(RegistryError):
            reg.validate_event_project({"slug": "bb", "name": "Not Bloodbank"})
        with self.assertRaises(RegistryError):
            reg.validate_event_project({"slug": "ghost", "name": "Ghost"})


class FakeMsg:
    """Minimal stand-in for a nats.aio.msg.Msg."""

    def __init__(self, subject: str, envelope: dict):
        self.subject = subject
        self.data = json.dumps(envelope).encode()
        self._acked = False
        self._naked = False
        self.nak_delay = None

    async def ack(self):
        self._acked = True

    async def nak(self, delay=0):
        self._naked = True
        self.nak_delay = delay


class FakeJS:
    """In-memory JetStream: records publishes, can fail N first attempts."""

    def __init__(self, fail_first=0):
        self.published: list[tuple[str, bytes, dict]] = []
        self.fail_first = fail_first

    async def publish(self, subject, payload, timeout=None, headers=None):
        if self.fail_first > 0:
            self.fail_first -= 1
            raise RuntimeError("fake transport outage")
        self.published.append((subject, payload, headers or {}))


class FakeTransportTests(unittest.TestCase):
    """Runtime ack/nak/drain contract against a fake transport."""

    def _world(self):
        import importlib.util

        h = Harness()
        self.addCleanup(h.close)
        # Load the SIDECAR main.py under its own module name (both services
        # have a main.py; a bare import_module("main") would pick whichever
        # dir landed on sys.path first).
        spec = importlib.util.spec_from_file_location(
            "artifact_sidecar_main", HERE / "main.py"
        )
        assert spec is not None and spec.loader is not None
        runtime_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runtime_mod)
        return h, runtime_mod

    def test_handle_acks_only_after_durable_terminal_dispositions(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        fake_js = FakeJS()
        runtime._js = fake_js
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "rt.md"),
            content="runtime",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        msg = FakeMsg("bloodbank.evt.agent.tool.completed", env)
        asyncio.run(runtime._handle(msg))
        self.assertTrue(msg._acked)
        # Sent through the REAL awaited transport path with Nats-Msg-Id:
        self.assertEqual(len(fake_js.published), 1)
        subject, payload, headers = fake_js.published[0]
        self.assertEqual(subject, "bloodbank.cmd.project.artifact.create")
        command = json.loads(payload)
        validate_envelope(command)
        # Nats-Msg-Id is the STABLE command id (dedupes resends):
        self.assertEqual(headers.get("Nats-Msg-Id"), command["command_id"])
        self.assertEqual(command["id"], command["command_id"])
        self.assertEqual(command["causationid"], env["id"])
        self.assertEqual(command["data"]["origin"]["tool"], "artifact-sidecar")
        # ... and the row now AWAITS the reply on the core subscription:
        self.assertEqual(len(h.state.awaiting_commands()), 1)
        # A reply delivered through the runtime's core callback closes it:
        reply = FakeMsg("bloodbank.rpy.project.artifact.create", reply_for(command, "published"))
        asyncio.run(runtime._on_reply(reply))
        self.assertEqual(h.row(command["command_id"])["reply_state"], "published")
        self.assertEqual(h.state.awaiting_commands(), [])

    def test_core_feed_callbacks_record_publish_py_digests_and_ignore_the_sidecar(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        theirs = PipelineTests._publish_py_command(b"agent published")
        asyncio.run(runtime._on_command(FakeMsg("bloodbank.cmd.project.artifact.create", theirs)))
        self.assertTrue(h.state.has_publish_sha(sha256_bytes(b"agent published")))
        mine = PipelineTests._publish_py_command(b"sidecar sent", tool="artifact-sidecar")
        asyncio.run(runtime._on_command(FakeMsg("bloodbank.cmd.project.artifact.create", mine)))
        self.assertFalse(h.state.has_publish_sha(sha256_bytes(b"sidecar sent")))
        junk = FakeMsg("bloodbank.cmd.project.artifact.create", {})
        junk.data = b"not json{"
        asyncio.run(runtime._on_command(junk))  # swallowed
        asyncio.run(runtime._on_reply(junk))

    def test_published_fact_durable_handler_records_and_acks_everything(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        fact = FakeMsg("bloodbank.evt.project.artifact.published", PipelineTests._publish_py_fact(b"fact bytes"))
        asyncio.run(runtime._handle_fact(fact))
        self.assertTrue(fact._acked)
        self.assertTrue(h.state.has_publish_sha(sha256_bytes(b"fact bytes")))
        sidecar_fact = FakeMsg(
            "bloodbank.evt.project.artifact.published",
            PipelineTests._publish_py_fact(b"own bytes", tool="artifact-sidecar"))
        asyncio.run(runtime._handle_fact(sidecar_fact))
        self.assertTrue(sidecar_fact._acked)
        self.assertFalse(h.state.has_publish_sha(sha256_bytes(b"own bytes")))
        bad = FakeMsg("bloodbank.evt.project.artifact.published", {})
        bad.data = b"\xff not json"
        asyncio.run(runtime._handle_fact(bad))
        self.assertTrue(bad._acked)  # malformed: acked, ignored

    def test_real_consume_routes_published_facts_to_the_fact_handler(self):
        # The REAL _consume loop (not a stub): a message fetched from the
        # published durable must reach _handle_fact, never the capture handler.
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        fact = FakeMsg("bloodbank.evt.project.artifact.published",
                       PipelineTests._publish_py_fact(b"routed fact bytes"))
        captured: list[object] = []

        async def capture_handler(msg):
            captured.append(msg)

        runtime._handle = capture_handler

        class OneShotSub:
            def __init__(self):
                self.calls = 0

            async def fetch(self, batch=8, timeout=2):
                self.calls += 1
                if self.calls == 1:
                    return [fact]
                runtime._stop.set()
                raise TimeoutError

        asyncio.run(runtime._consume(OneShotSub(), runtime._handle_fact))
        self.assertTrue(fact._acked)
        self.assertTrue(h.state.has_publish_sha(sha256_bytes(b"routed fact bytes")))
        self.assertEqual(captured, [])

    def test_published_durable_is_created_with_deliver_new_on_its_own_filter(self):
        from nats.js.api import DeliverPolicy

        h, mod = self._world()
        config = mod.build_consumer_config("d-published", subjects=mod.PUBLISHED_SUBJECTS)
        self.assertEqual(config.deliver_policy, DeliverPolicy.NEW)
        self.assertEqual(config.filter_subject, "bloodbank.evt.project.artifact.published")
        self.assertIn("published-fact", config.description)

    def test_main_never_declares_a_durable_on_the_commands_stream(self):
        # the service refuses filter overlap and workqueue retention deletes on
        # ack: replies and commands are read with CORE subscriptions only
        src = (HERE / "main.py").read_text()
        import re as _re

        for stream in _re.findall(r"stream=(\w+)", src):
            self.assertEqual(stream, "EVENTS_STREAM")
        self.assertNotIn("consumer_info(COMMANDS", src)
        self.assertIn("self._nc.subscribe(REPLY_SUBJECT", src)
        self.assertIn("self._nc.subscribe(COMMAND_SUBJECT", src)

    def test_event_with_no_candidate_is_acked_not_naked(self):
        # Regression (found deploying live): ~93% of tool traffic yields NO
        # disposition. It must ack, or the consumer redelivers it until
        # max_deliver and stalls at max_ack_pending.
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        runtime._js = FakeJS()
        env = tool_completed_envelope(
            path="/x", content="y", working_directory=str(h.tmp / "repos" / "bb")
        )
        env["data"]["tool_name"] = "Bash"
        msg = FakeMsg("bloodbank.evt.agent.tool.completed", env)
        asyncio.run(runtime._handle(msg))
        self.assertTrue(msg._acked)
        self.assertFalse(msg._naked)

    def test_transport_outage_naks_and_outbox_retries_then_publishes(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        fake_js = FakeJS(fail_first=1)
        runtime._js = fake_js
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "rt2.md"),
            content="retry story",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        msg = FakeMsg("bloodbank.evt.agent.tool.completed", env)
        asyncio.run(runtime._handle(msg))
        # Capture was durably enqueued and the message was acked; the outbox
        # row recorded the failure and is still pending:
        self.assertTrue(msg._acked)
        pending = h.state.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["attempts"], 1)
        # Idle timer path: drain retries (after backoff elapses) and sends:
        db = h.state._db
        db.execute("UPDATE outbox SET next_attempt_at = 0")
        db.commit()
        sent = asyncio.run(runtime._drain_outbox())
        self.assertEqual(sent, 1)
        self.assertEqual(len(fake_js.published), 1)
        # a PubAck still leaves the row awaiting its reply:
        self.assertEqual(len(h.state.awaiting_commands()), 1)

    def test_resend_through_the_runtime_carries_the_resend_header(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        fake_js = FakeJS()
        runtime._js = fake_js
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "rs.md"),
            content="resend through the runtime",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        asyncio.run(runtime._handle(FakeMsg("bloodbank.evt.agent.tool.completed", env)))
        h.make_due()
        asyncio.run(runtime._drain_outbox())
        self.assertEqual(len(fake_js.published), 2)
        self.assertEqual(fake_js.published[0][2], {"Nats-Msg-Id": json.loads(fake_js.published[0][1])["command_id"]})
        self.assertEqual(fake_js.published[1][2]["Bb-Resend"], "1")
        self.assertEqual(fake_js.published[0][1], fake_js.published[1][1])  # the same bytes

    def test_subject_type_mismatch_acked(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        runtime._js = FakeJS()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "x.md"),
            content="x",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        env["type"] = "bloodbank.conversation.turn.completed"  # mismatched
        msg = FakeMsg("bloodbank.evt.agent.tool.completed", env)
        asyncio.run(runtime._handle(msg))
        self.assertTrue(msg._acked)
        self.assertEqual(len(runtime._js.published), 0)

    def test_malformed_json_acked(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        runtime._js = FakeJS()
        msg = FakeMsg("bloodbank.evt.agent.tool.completed", {})
        msg.data = b"not json{"
        asyncio.run(runtime._handle(msg))
        self.assertTrue(msg._acked)

    def test_processing_crash_naks(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        runtime._js = FakeJS()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "y.md"),
            content="y",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        original = h.sidecar.process

        def crash(_e):
            raise RuntimeError("processing exploded")

        h.sidecar.process = crash
        try:
            msg = FakeMsg("bloodbank.evt.agent.tool.completed", env)
            asyncio.run(runtime._handle(msg))
        finally:
            h.sidecar.process = original
        self.assertTrue(msg._naked)

    def test_status_health_signal(self):
        # --status semantics live in amain; test the state contract here.
        h, _ = self._world()
        self.assertEqual(h.state.exhausted(), [])
        self.assertEqual(h.state.holds(), [])

    # -- production wiring (build_sidecar, amain --status, connect/run) -------

    def _env(self, h, **extra):
        import contextlib

        env = {
            "ARTIFACT_SIDECAR_STATE_DIR": str(h.tmp),
            "ARTIFACT_SIDECAR_STORE": str(h.store),
            "ARTIFACT_SIDECAR_REGISTRY_FILE": str(h.registry_path),
        }
        env.update(extra)

        @contextlib.contextmanager
        def patched():
            with unittest.mock.patch.dict(os.environ, env):
                for key in ("ARTIFACT_SIDECAR_PUBLISH_DEDUPE_S", "ARTIFACT_SIDECAR_REPLY_WAIT_S",
                            "ARTIFACT_SIDECAR_MACHINE"):
                    if key not in env:
                        os.environ.pop(key, None)
                yield

        return patched()

    def test_build_sidecar_defaults_to_the_dedupe_window_and_reply_wait(self):
        h, mod = self._world()
        with self._env(h):
            sidecar, state, _ = mod.build_sidecar()
            self.addCleanup(state.close)
            self.assertEqual(sidecar.publish_dedupe_s, 300.0)
            self.assertEqual(sidecar.reply_wait_s, 150.0)
        with self._env(h, ARTIFACT_SIDECAR_PUBLISH_DEDUPE_S="7",
                       ARTIFACT_SIDECAR_REPLY_WAIT_S="9", ARTIFACT_SIDECAR_MACHINE="box.lan"):
            sidecar, state, _ = mod.build_sidecar()
            self.addCleanup(state.close)
            self.assertEqual(sidecar.publish_dedupe_s, 7.0)
            self.assertEqual(sidecar.reply_wait_s, 9.0)
            self.assertEqual(sidecar.machine, "box")

    def _status(self, h, mod):
        import argparse
        import contextlib
        import io

        args = argparse.Namespace(
            status=True, hold_show=False, all=False, hold_resolve=None, hold_publish=None,
            hold_dismiss_replies=False, hold_dismiss_workdir=None, hold_reevaluate=False, dry_run=False, apply=False,
            limit=None, basis=None, retry_outbox=False,
        )
        out = io.StringIO()
        with self._env(h), contextlib.redirect_stdout(out):
            code = asyncio.run(mod.amain(args))
        return code, json.loads(out.getvalue())

    def _sent_command(self, h, name):
        h.sidecar.process(tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / name), content=f"status {name}",
            working_directory=str(h.tmp / "repos" / "bb")))
        [command] = h.drain()
        return command

    def test_status_exits_nonzero_on_a_rejected_or_exhausted_command(self):
        import sidecar as sidecar_mod

        h, mod = self._world()
        code, report = self._status(h, mod)
        self.assertEqual((code, report["rejected"], report["exhausted"]), (0, 0, 0))
        rejected = self._sent_command(h, "rej.md")
        self.assertTrue(h.reply(rejected, "rejected", code="name_conflict"))
        code, report = self._status(h, mod)
        self.assertEqual(code, 1)
        self.assertEqual(report["rejected"], 1)
        self.assertEqual(report["rejected_detail"][0]["last_error"], "name_conflict")
        # the rejection alone drives the exit: clear it, then exhaust another row
        h.state._db.execute("DELETE FROM outbox WHERE command_id = ?", (rejected["command_id"],))
        h.state._db.commit()
        self.assertEqual(self._status(h, mod)[0], 0)
        exhausted = self._sent_command(h, "exh.md")
        h.state._db.execute("UPDATE outbox SET attempts = ? WHERE command_id = ?",
                            (sidecar_mod.OUTBOX_MAX_ATTEMPTS, exhausted["command_id"]))
        h.state._db.commit()
        code, report = self._status(h, mod)
        self.assertEqual((code, report["exhausted"]), (1, 1))

    def test_connect_and_run_wire_the_reply_command_and_fact_feeds(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        core: list[tuple[str, object]] = []
        bound: dict[str, str] = {}

        class FakeNC:
            async def subscribe(self, subject, cb=None):
                core.append((subject, cb))
                return object()

            def jetstream(self):
                return fake_js

        class FakeBindJS:
            async def consumer_info(self, stream, durable):
                raise KeyError(durable)

            async def pull_subscribe(self, subject, durable=None, stream=None, config=None):
                bound[durable] = subject
                return f"sub:{durable}"

        fake_js = FakeBindJS()

        async def fake_connect(*_a, **_k):
            return FakeNC()

        with unittest.mock.patch.object(mod.nats, "connect", fake_connect):
            asyncio.run(runtime.connect(
                "nats://fake", "sidecar", published_durable="sidecar-published"))
        self.assertEqual(core, [
            ("bloodbank.rpy.project.artifact.create", runtime._on_reply),
            ("bloodbank.cmd.project.artifact.create", runtime._on_command),
        ])
        self.assertEqual(bound["sidecar-published"], "bloodbank.evt.project.artifact.published")
        consumed: list[tuple[object, object]] = []

        async def fake_consume(sub, handler=None):
            consumed.append((sub, handler))

        runtime._consume = fake_consume
        asyncio.run(runtime.run())
        self.assertIn(("sub:sidecar-published", runtime._handle_fact), consumed)
        self.assertIn(("sub:sidecar", runtime._handle), consumed)

    def test_send_serializes_compact_utf8_like_the_size_check(self):
        import sidecar as sidecar_mod

        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        runtime._js = FakeJS()
        h.sidecar.process(tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "u.md"), content="naïve ✓ " * 50,
            working_directory=str(h.tmp / "repos" / "bb")))
        asyncio.run(runtime._drain_outbox())
        [(_subject, body, _headers)] = runtime._js.published
        command = json.loads(body)
        self.assertEqual(len(body), sidecar_mod._command_size(command))
        self.assertNotIn(b"\\u", body)


class BackfillSinceTests(unittest.TestCase):
    """ARTIFACT_SIDECAR_BACKFILL_SINCE: bounded first-start backfill."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "sidecar_main_backfill", HERE / "main.py"
        )
        assert spec and spec.loader
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_parse_accepts_z_and_offset(self):
        z = self.mod.parse_backfill_since("2026-10-16T18:17:21Z")
        off = self.mod.parse_backfill_since("2026-10-16T14:17:21-04:00")
        self.assertEqual(z, off)
        self.assertEqual(z.utcoffset().total_seconds(), 0)

    def test_parse_empty_is_none(self):
        self.assertIsNone(self.mod.parse_backfill_since(""))
        self.assertIsNone(self.mod.parse_backfill_since("   "))

    def test_parse_rejects_naive_and_garbage(self):
        with self.assertRaises(ValueError):
            self.mod.parse_backfill_since("2026-10-16T18:17:21")
        with self.assertRaises(ValueError):
            self.mod.parse_backfill_since("yesterday")

    def test_config_precedence_since_over_all_over_new(self):
        from nats.js.api import DeliverPolicy
        since = self.mod.parse_backfill_since("2026-10-16T18:17:21Z")
        c = self.mod.build_consumer_config("d", backfill=True, backfill_since=since)
        self.assertEqual(c.deliver_policy, DeliverPolicy.BY_START_TIME)
        self.assertEqual(c.opt_start_time, "2026-10-16T18:17:21.000000Z")
        self.assertEqual(
            self.mod.build_consumer_config("d", backfill=True).deliver_policy,
            DeliverPolicy.ALL,
        )
        c = self.mod.build_consumer_config("d")
        self.assertEqual(c.deliver_policy, DeliverPolicy.NEW)
        self.assertIsNone(c.opt_start_time)
        self.assertEqual(c.ack_policy.value, "explicit")


TESTDATA = HERE / "testdata"


def real_hermes_write_no_arguments() -> dict:
    """The REAL Hermes write_file event shape from Candystore (id 9c23e566,
    2026-10-16): NO data.arguments, inputs at data.payload.tool_input, cwd
    ~/.hermes. Wrapped into a bus envelope; `data` is verbatim."""
    row = json.loads((TESTDATA / "hermes_write_file_no_arguments.real.json").read_text())
    return {
        "specversion": "1.0",
        "subject": "bloodbank.evt.agent.tool.completed",
        "datacontenttype": "application/json",
        **row,
    }


def real_activity_recorded() -> dict:
    """The REAL james-brennan external activity report (id d36da557,
    2026-10-17) from Candystore, `data` verbatim, wrapped into its envelope."""
    row = json.loads((TESTDATA / "activity_recorded_external.real.json").read_text())
    return {
        "specversion": "1.0",
        "subject": "bloodbank.evt.project.activity.recorded",
        "datacontenttype": "application/json",
        "ordering_key": f"project:{row['data']['project']['slug']}",
        "causationid": None,
        **row,
    }


class HermesWriteShapeFallbackTests(unittest.TestCase):
    """GAP 1: real Hermes write_file events carry the inputs at
    data.payload.tool_input and NO data.arguments."""

    def test_real_event_has_the_documented_shape(self):
        env = real_hermes_write_no_arguments()
        self.assertNotIn("arguments", env["data"])
        self.assertIn("path", env["data"]["payload"]["tool_input"])
        self.assertIn("content", env["data"]["payload"]["tool_input"])

    def test_tool_arguments_prefers_arguments_then_native_tool_input(self):
        native = {"payload": {"tool_input": {"path": "/a.md", "content": "x"}}}
        self.assertEqual(discovery.tool_arguments(native), {"path": "/a.md", "content": "x"})
        both = {"arguments": {"file_path": "/b.md", "content": "y"}, **native}
        self.assertEqual(discovery.tool_arguments(both)["file_path"], "/b.md")
        empty_args = {"arguments": {}, **native}
        self.assertEqual(discovery.tool_arguments(empty_args)["path"], "/a.md")
        self.assertIsNone(discovery.tool_arguments({"payload": {"tool_input": "no"}}))
        self.assertIsNone(discovery.tool_arguments({}))

    def test_real_event_is_seen_as_a_write_but_refused_without_a_signal(self):
        # wd ~/.hermes, a .json under no producer output tree, no marker: the
        # fallback now READS the write (so it is counted as 'skipped', not
        # 'unsupported'), and the delivery gate still refuses it.
        env = real_hermes_write_no_arguments()
        self.assertIsNone(discovery.from_tool_completed(env))
        self.assertTrue(discovery.write_with_content_but_refused(env))
        self.assertFalse(discovery.write_like_but_unsupported(env))

    def test_fallback_qualifies_when_attributable_with_a_real_signal(self):
        h = Harness()
        self.addCleanup(h.close)
        repo = h.tmp / "repos" / "bb"
        env = real_hermes_write_no_arguments()
        path = repo / "_bmad_output" / "planning" / "mapping.md"
        env["data"]["payload"]["tool_input"]["path"] = str(path)
        env["data"]["working_directory"] = str(repo)
        env["data"]["payload"]["cwd"] = str(repo)
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "enqueued", d.detail)
        [event] = h.drain()
        validate_envelope(event)
        self.assertEqual(event["data"]["origin"]["tool"], "artifact-sidecar")
        self.assertEqual(event["data"]["origin"]["agent"], {"cli": "hermes"})
        self.assertEqual(event["data"]["project"]["slug"], "bb")

    def test_real_event_with_hermes_cwd_does_not_attribute(self):
        # The honest outcome for the unfixed cwd (GAP 2): held/skipped, never
        # guessed to a project.
        h = Harness()
        self.addCleanup(h.close)
        env = real_hermes_write_no_arguments()
        env["data"]["payload"]["tool_input"]["path"] = "/home/delorenj/.hermes/x/_bmad_output/a.md"
        env["data"]["working_directory"] = "/home/delorenj/.hermes"
        dispositions = h.sidecar.process(env)
        self.assertTrue(all(d.kind in ("skipped", "held") for d in dispositions), dispositions)
        self.assertEqual(h.drain(), [])

    def test_neither_shape_is_unsupported_write(self):
        env = real_hermes_write_no_arguments()
        env["data"]["payload"].pop("tool_input")
        self.assertIsNone(discovery.from_tool_completed(env))
        self.assertTrue(discovery.write_like_but_unsupported(env))


def _activity_world(test: unittest.TestCase, *, enroll_real_slug: bool = True) -> Harness:
    h = Harness()
    test.addCleanup(h.close)
    if enroll_real_slug:
        payload = registry_payload(h.tmp)
        payload["projects"]["james-brennan"] = {
            "name": "James Brennan",
            "slug": "james-brennan",
            "project_id": "james-brennan",
            "repo_path": str(h.tmp / "repos" / "james-brennan"),
        }
        payload["__registry_status"]["james-brennan"] = {"status": "ok"}
        (h.tmp / "repos" / "james-brennan").mkdir(parents=True)
        h.sidecar.registry = ProjectRegistry.from_payload(payload)
    return h


class ActivityReportCaptureTests(unittest.TestCase):
    """GAP 7: bloodbank.project.activity.recorded -> project artifact."""

    def test_real_report_becomes_markdown_artifact_with_html_twin(self):
        h = _activity_world(self)
        env = real_activity_recorded()
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "enqueued", d.detail)
        self.assertEqual(d.revision, 1)
        [event] = h.drain()
        validate_envelope(event)  # full schema + invariants
        data = event["data"]
        self.assertEqual(data["origin"]["tool"], "artifact-sidecar")
        self.assertEqual(event["causationid"], env["id"])
        self.assertEqual(data["project"], {"slug": "james-brennan", "name": "James Brennan"})
        self.assertEqual(event["ordering_key"], "project:james-brennan")
        art = data["artifact"]
        self.assertEqual(art["audience"], "private")
        # canonical markdown + html render twin = a two-file folder
        self.assertEqual(art["kind"], "folder")
        self.assertEqual(art["title"], "activity-external-20261017T0734Z.md")
        self.assertEqual(
            [f["path"] for f in art["files"]],
            ["activity-external-20261017T0734Z.md", "activity-external-20261017T0734Z.html"],
        )
        self.assertEqual(art["entry"], "activity-external-20261017T0734Z.md")
        self.assertEqual(art["files"][0]["media_type"], "text/markdown")
        self.assertEqual(art["files"][1]["media_type"], "text/html")
        self.assertNotEqual(art["files"][0]["sha256"], art["files"][1]["sha256"])
        # Bytes are the report's own, inline in the command:
        report = env["data"]["report"]
        self.assertEqual(entry_bytes(event), report["markdown"].encode())
        self.assertEqual(art["files"][1]["inline"]["data"], report["html"])
        self.assertEqual(art["files"][1]["bytes"], len(report["html"].encode()))

    def test_unenrolled_slug_is_skipped_not_held_or_persisted(self):
        h = _activity_world(self, enroll_real_slug=False)
        [d] = h.sidecar.process(real_activity_recorded())
        self.assertEqual(d.kind, "skipped")
        self.assertIn("not enrolled", d.detail)
        self.assertEqual(h.state.holds(), [])
        self.assertEqual(h.drain(), [])

    def test_replay_is_duplicate_and_rerender_chains_a_revision(self):
        h = _activity_world(self)
        env = real_activity_recorded()
        [d1] = h.sidecar.process(env)
        # Same event replayed: ledger hit.
        [again] = h.sidecar.process(env)
        self.assertEqual(again.kind, "duplicate")
        # Same window re-rendered (new event id, new markdown): revision 2,
        # SAME artifact id.
        rerender = json.loads(json.dumps(env))
        rerender["id"] = str(uuid.uuid4())
        rerender["time"] = "2026-10-17T08:10:00Z"
        rerender["data"]["report"]["markdown"] += "\n\nCorrection: nothing else changed.\n"
        [d2] = h.sidecar.process(rerender)
        self.assertEqual(d2.kind, "enqueued", d2.detail)
        self.assertEqual(d2.artifact_id, d1.artifact_id)
        self.assertEqual(d2.revision, 2)
        # Identical bytes under a new event id: no new revision.
        same = json.loads(json.dumps(rerender))
        same["id"] = str(uuid.uuid4())
        [d3] = h.sidecar.process(same)
        self.assertEqual(d3.kind, "duplicate")

    def test_identity_is_project_audience_window(self):
        h = _activity_world(self)
        env = real_activity_recorded()
        [base] = h.sidecar.process(env)
        other_window = json.loads(json.dumps(env))
        other_window["id"] = str(uuid.uuid4())
        other_window["data"]["window"]["start"] = "2026-10-17T07:34:04Z"
        other_window["data"]["window"]["end"] = "2026-10-18T07:34:04Z"
        [w] = h.sidecar.process(other_window)
        other_audience = json.loads(json.dumps(env))
        other_audience["id"] = str(uuid.uuid4())
        other_audience["data"]["audience"] = "internal"
        other_audience["data"]["sources"] = {}
        other_audience["data"]["tickets"] = []
        [a] = h.sidecar.process(other_audience)
        self.assertEqual(len({base.artifact_id, w.artifact_id, a.artifact_id}), 3)
        self.assertEqual((w.revision, a.revision), (1, 1))

    def test_html_and_raw_fallbacks_when_markdown_is_absent(self):
        env = real_activity_recorded()
        no_md = json.loads(json.dumps(env))
        no_md["data"]["report"]["markdown"] = ""
        [c] = discovery.from_activity_recorded(no_md)
        self.assertEqual(c.capture.media_type, "text/html")
        self.assertIsNone(c.capture.render)
        raw_only = json.loads(json.dumps(no_md))
        raw_only["data"]["report"]["html"] = ""
        [c] = discovery.from_activity_recorded(raw_only)
        self.assertEqual(c.capture.media_type, "text/plain")
        nothing = json.loads(json.dumps(raw_only))
        nothing["data"]["report"]["raw"] = ""
        self.assertEqual(discovery.from_activity_recorded(nothing), [])

    def test_malformed_report_events_yield_nothing(self):
        env = real_activity_recorded()
        for mutate in (
            lambda e: e["data"].pop("project"),
            lambda e: e["data"]["project"].update(slug="Bad Slug!"),
            lambda e: e["data"].update(audience="public"),
            lambda e: e["data"].pop("window"),
            lambda e: e["data"].pop("report"),
            lambda e: e.update(data="nope"),
        ):
            bad = json.loads(json.dumps(env))
            mutate(bad)
            self.assertEqual(discovery.from_activity_recorded(bad), [])

    def test_activity_event_never_reads_working_directory(self):
        # Attribution is by the event's own slug; a bogus cwd cannot move it.
        h = _activity_world(self)
        env = real_activity_recorded()
        env["data"]["working_directory"] = str(h.tmp / "repos" / "bb")
        [d] = h.sidecar.process(env)
        [event] = h.drain()
        self.assertEqual(event["data"]["project"]["slug"], "james-brennan")

    def test_command_for_a_report_validates_and_is_not_forgeable(self):
        h = _activity_world(self)
        h.sidecar.process(real_activity_recorded())
        [command] = h.drain()
        validate_envelope(command)
        for mutate in (
            lambda c: c["data"]["artifact"].update(audience="internal"),  # needs url_date
            lambda c: c["data"]["artifact"].update(url_date="2026-10-17"),  # not for private
            lambda c: c["data"]["origin"].update(tool="curl"),
            lambda c: c["data"]["artifact"].update(share_token="a" * 32),
            lambda c: c.update(idempotency_key=str(uuid.uuid4())),
            lambda c: c.update(id=str(uuid.uuid4())),  # must equal command_id
        ):
            bad = json.loads(json.dumps(command))
            mutate(bad)
            with self.assertRaises(ContractViolation):
                validate_envelope(bad)

    def test_fixture_validates(self):
        # The generated command for the real activity report fixture is a
        # contract-valid artifact.create (the schema + invariants), and the
        # frozen created fixture still validates as the legacy input.
        h = _activity_world(self)
        h.sidecar.process(real_activity_recorded())
        [command] = h.drain()
        validate_envelope(command)
        self.assertEqual(command["type"], "bloodbank.project.artifact.create")
        self.assertEqual(command["data"]["origin"]["tool"], "artifact-sidecar")
        fixtures = json.loads((REPO / "ops" / "fixtures" / "project-contracts.v1.json").read_text())
        payload = fixtures["bloodbank.project.artifact.created:project_activity_report"]
        self.assertEqual(payload["origin"]["basis"], "project_activity_report")

    def test_projector_writes_report_and_html_twin_to_mapped_vault(self):
        h = _activity_world(self)
        event = legacy_created_from(h.sidecar, real_activity_recorded())
        vault = h.tmp / "vault"
        (vault / "Projects" / "james-brennan").mkdir(parents=True)
        writer = projector_main.VaultWriter(vault, {"james-brennan": "Projects/james-brennan"})
        pstate = projector_main.ProjectorState(h.tmp / "proj.sqlite3")
        self.addCleanup(pstate.close)
        proj = projector_main.Projector(
            state=pstate, writer=writer, store_root=h.store, tz="America/New_York"
        )
        result = proj.handle(event)
        self.assertEqual(result["kind"], "projected", result)
        folder = vault / "Projects" / "james-brennan" / "2026-10-17"
        md = folder / "activity-external-20261017T0734Z.md"
        html = folder / "activity-external-20261017T0734Z.render.html"
        self.assertTrue(md.exists() and html.exists(), sorted(p.name for p in folder.iterdir()))
        report = real_activity_recorded()["data"]["report"]
        self.assertEqual(md.read_text(), report["markdown"])
        self.assertEqual(html.read_text(), report["html"])


class ActivityRuntimeTests(unittest.TestCase):
    """Runtime wiring for the second durable (activity.recorded)."""

    def _world(self):
        import importlib.util

        h = Harness()
        self.addCleanup(h.close)
        spec = importlib.util.spec_from_file_location(
            "artifact_sidecar_main_activity", HERE / "main.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return h, mod

    def test_activity_subject_is_accepted_sent_and_acked(self):
        h, mod = self._world()
        payload = registry_payload(h.tmp)
        payload["projects"]["james-brennan"] = {
            "name": "James Brennan", "slug": "james-brennan",
            "project_id": "james-brennan",
            "repo_path": str(h.tmp / "repos" / "james-brennan"),
        }
        payload["__registry_status"]["james-brennan"] = {"status": "ok"}
        (h.tmp / "repos" / "james-brennan").mkdir(parents=True)
        h.sidecar.registry = ProjectRegistry.from_payload(payload)
        runtime = mod.Runtime(h.sidecar)
        runtime._js = FakeJS()
        msg = FakeMsg("bloodbank.evt.project.activity.recorded", real_activity_recorded())
        asyncio.run(runtime._handle(msg))
        self.assertTrue(msg._acked)
        [(subject, body, headers)] = runtime._js.published
        self.assertEqual(subject, "bloodbank.cmd.project.artifact.create")
        command = json.loads(body)
        self.assertEqual(command["data"]["origin"]["tool"], "artifact-sidecar")
        self.assertEqual(command["data"]["project"]["slug"], "james-brennan")
        self.assertEqual(headers["Nats-Msg-Id"], command["command_id"])

    def test_activity_subject_with_foreign_type_is_acked_unprocessed(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        runtime._js = FakeJS()
        env = real_activity_recorded()
        env["type"] = "bloodbank.agent.tool.completed"
        msg = FakeMsg("bloodbank.evt.project.activity.recorded", env)
        asyncio.run(runtime._handle(msg))
        self.assertTrue(msg._acked)
        self.assertEqual(runtime._js.published, [])

    def test_unenrolled_activity_report_is_acked_not_naked(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        runtime._js = FakeJS()
        msg = FakeMsg("bloodbank.evt.project.activity.recorded", real_activity_recorded())
        asyncio.run(runtime._handle(msg))
        self.assertTrue(msg._acked and not msg._naked)

    def test_concurrent_drains_send_each_row_once(self):
        h, mod = self._world()
        runtime = mod.Runtime(h.sidecar)
        runtime._js = FakeJS()
        env = tool_completed_envelope(
            path=str(h.tmp / "repos" / "bb" / "docs" / "c.md"), content="c",
            working_directory=str(h.tmp / "repos" / "bb"),
        )
        h.sidecar.process(env)

        async def both():
            return await asyncio.gather(runtime._drain_outbox(), runtime._drain_outbox())

        results = asyncio.run(both())
        self.assertEqual(len(runtime._js.published), 1)
        self.assertEqual(sorted(results), [0, 1])

    def test_activity_consumer_config_is_its_own_durable_and_subject(self):
        _, mod = self._world()
        from nats.js.api import DeliverPolicy

        since = mod.parse_backfill_since("2026-10-16T18:17:21Z")
        cfg = mod.build_consumer_config(
            "d-activity", backfill_since=since, subjects=mod.ACTIVITY_SUBJECTS
        )
        self.assertEqual(cfg.filter_subject, "bloodbank.evt.project.activity.recorded")
        self.assertFalse(cfg.filter_subjects)
        self.assertEqual(cfg.deliver_policy, DeliverPolicy.BY_START_TIME)
        # The primary durable's config is untouched (two filter subjects):
        primary = mod.build_consumer_config("d")
        self.assertEqual(
            primary.filter_subjects,
            ["bloodbank.evt.agent.tool.completed", "bloodbank.evt.conversation.turn.completed"],
        )
        self.assertNotIn("bloodbank.evt.project.activity.recorded", primary.filter_subjects)



# ---------------------------------------------------------------------------
# Path-first attribution (Gap 3) and hold re-evaluation (Gap 5)
# ---------------------------------------------------------------------------


class PathFirstAttributionTests(unittest.TestCase):
    """An absolute file path decides the project, not the agent's cwd."""

    def _git_world(self):
        # /tmp, not $TMPDIR: see Harness (git identity must not be hijacked).
        tmp = Path(tempfile.mkdtemp(prefix="artifact-pf-test-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, tmp, True)
        umb = tmp / "code" / "umb"
        child = umb / "child"  # a nested, separately enrolled repo
        (umb / "_bmad-output" / "planning").mkdir(parents=True)
        child.mkdir(parents=True)
        for repo in (umb, child):
            subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-m", "i", "-q"], check=True)
        stray = umb / "stray"
        stray.mkdir()
        subprocess.run(["git", "-C", str(stray), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(stray), "commit", "--allow-empty", "-m", "i", "-q"], check=True)
        registry = ProjectRegistry.from_payload({
            "schema_version": 1,
            "projects": {
                "umb": {"name": "Umbrella", "slug": "umb", "repo_path": str(umb)},
                "child": {"name": "Child", "slug": "child", "repo_path": str(child)},
            },
            "__registry_status": {"umb": {"status": "ok"}, "child": {"status": "ok"}},
        })
        store = artifact_lib.ensure_store_root(tmp / "store")
        state = SidecarState(tmp / "state.sqlite3")
        self.addCleanup(state.close)
        return tmp, umb, child, stray, Sidecar(state=state, store_root=store, registry=registry), state

    def test_doc_for_umbrella_written_from_sibling_cwd_attributes_to_umbrella(self):
        tmp, umb, child, stray, sidecar, state = self._git_world()
        env = tool_completed_envelope(
            path=str(umb / "_bmad-output" / "planning" / "prd.md"),
            content="prd", working_directory=str(child), delivered=False,
        )
        [d] = sidecar.process(env)
        self.assertEqual(d.kind, "enqueued", d.detail)
        # Same artifact id a live write from the umbrella cwd would get.
        self.assertEqual(d.artifact_id, artifact_id_for("umb", "_bmad-output/planning/prd.md"))
        self.assertEqual(state.holds(), [])

    def test_file_in_enrolled_child_written_from_umbrella_cwd_attributes_to_child(self):
        tmp, umb, child, stray, sidecar, state = self._git_world()
        (child / "_bmad-output").mkdir()
        env = tool_completed_envelope(
            path=str(child / "_bmad-output" / "s.md"), content="s",
            working_directory=str(umb),
        )
        [d] = sidecar.process(env)
        self.assertEqual(d.kind, "enqueued", d.detail)
        self.assertEqual(d.artifact_id, artifact_id_for("child", "_bmad-output/s.md"))

    def test_file_in_foreign_nested_repo_is_held_even_from_umbrella_cwd(self):
        tmp, umb, child, stray, sidecar, state = self._git_world()
        env = tool_completed_envelope(
            path=str(stray / "notes.md"), content="n", working_directory=str(umb),
        )
        [d] = sidecar.process(env)
        self.assertEqual(d.kind, "held")  # identity check runs on the FILE's dir
        self.assertEqual(len(state.holds()), 1)

    def test_deleted_file_dir_is_identity_checked_through_nearest_ancestor(self):
        tmp, umb, child, stray, sidecar, state = self._git_world()
        env = tool_completed_envelope(
            path=str(umb / "gone-dir" / "x.md"), content="x",
            working_directory=str(child),
        )
        [d] = sidecar.process(env)
        self.assertEqual(d.kind, "enqueued", d.detail)
        self.assertEqual(d.artifact_id, artifact_id_for("umb", "gone-dir/x.md"))
        # ...and a missing dir inside a foreign nested repo is still held.
        env2 = tool_completed_envelope(
            path=str(stray / "gone" / "y.md"), content="y", working_directory=str(umb),
        )
        [d2] = sidecar.process(env2)
        self.assertEqual(d2.kind, "held")

    def test_hold_records_basis_producer_and_agent_name(self):
        tmp, umb, child, stray, sidecar, state = self._git_world()
        env = turn_completed_envelope(
            reply_text="x" * 200, working_directory="/nowhere",
            extra_data={"delivered": True},
        )
        env["producer"] = "hermes-agent:penny"
        sidecar.process(env)
        [hold] = state.holds()
        self.assertEqual(hold["basis"], "conversation_reply_delivered")
        self.assertEqual(hold["producer"], "hermes-agent:penny")
        self.assertEqual(hold["agent_name"], "penny")
        self.assertEqual(hold["correlation_id"], env["correlationid"])
        self.assertEqual(hold["thread_id"], "thr-1")


class HoldReevaluateTests(unittest.TestCase):
    def _world(self):
        h = Harness()
        self.addCleanup(h.close)
        return h

    def _old_file_hold(self, h, name="a.md", body="held body"):
        """A hold in the PRE-provenance shape (no basis/producer fields)."""
        env = tool_completed_envelope(
            path=str(h.tmp / "late" / "docs" / name), content=body,
            working_directory=str(h.tmp / "late"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held")
        hold = h.state.holds()[-1]
        for key in ("basis", "qualification_reason", "producer", "agent_name",
                    "correlation_id", "cli", "thread_id", "invocation_id"):
            hold.pop(key, None)
        hold.pop("resolution", None)
        h.state._db.execute(
            "UPDATE holds SET record_json = ? WHERE hold_id = ?",
            (json.dumps(hold), hold["hold_id"]),
        )
        h.state._db.commit()
        return hold, env

    def _enroll_late(self, h):
        (h.tmp / "late" / "docs").mkdir(parents=True, exist_ok=True)
        payload = json.loads(h.registry_path.read_text())
        payload["projects"]["late"] = {
            "name": "Late Repo", "slug": "late", "repo_path": str(h.tmp / "late"),
        }
        payload["__registry_status"]["late"] = {"status": "ok"}
        h.sidecar.registry = ProjectRegistry.from_payload(payload)

    def test_dry_run_reports_and_writes_nothing(self):
        h = self._world()
        hold, _env = self._old_file_hold(h)
        self._enroll_late(h)
        report = h.sidecar.reevaluate_holds(apply=False)
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual(report["outcomes"], {"attributed": 1})
        self.assertEqual(report["by_slug"], {"late": 1})
        self.assertEqual(report["by_basis"], {"agent_tool_write": {"attributed": 1}})
        self.assertEqual(report["items"][0]["logical_path"], "docs/a.md")
        self.assertEqual(h.drain(), [])
        self.assertEqual(len(h.state.holds()), 1)  # untouched
        self.assertEqual(h.state.pending(), [])

    def test_stale_hold_never_regresses_a_newer_live_revision(self):
        h = self._world()
        hold, _env = self._old_file_hold(h, body="OLD")
        self._enroll_late(h)
        live = tool_completed_envelope(
            path=str(h.tmp / "late" / "docs" / "a.md"), content="NEW",
            working_directory=str(h.tmp / "late"),
        )
        live["time"] = "2099-01-01T00:00:00Z"
        [d] = h.sidecar.process(live)
        self.assertEqual(d.kind, "enqueued", d.detail)
        dry = h.sidecar.reevaluate_holds(apply=False)
        self.assertEqual(dry["outcomes"], {"duplicate": 1})
        report = h.sidecar.reevaluate_holds(apply=True)
        self.assertEqual(report["outcomes"], {"duplicate": 1})
        events = h.drain()
        self.assertEqual(len(events), 1)  # only the live write's command
        self.assertEqual(h.state.artifact_head(
            artifact_id_for("late", "docs/a.md"))["revision"], 1)
        self.assertEqual(h.state.holds(), [])  # closed, no command minted

    def test_apply_publishes_resolves_and_is_idempotent(self):
        h = self._world()
        hold, env = self._old_file_hold(h)
        self._enroll_late(h)
        report = h.sidecar.reevaluate_holds(apply=True, bases={"agent_tool_write"})
        self.assertEqual(report["outcomes"], {"enqueued": 1})
        [event] = h.drain()
        validate_envelope(event)
        self.assertEqual(event["type"], "bloodbank.project.artifact.create")  # re-evaluation enqueues a COMMAND
        self.assertEqual(event["data"]["project"]["slug"], "late")
        self.assertEqual(event["data"]["origin"]["tool"], "artifact-sidecar")
        # Same location name a live write of the same file would have gotten.
        self.assertTrue(event["data"]["artifact"]["name"].endswith(
            "-" + artifact_id_for("late", "docs/a.md")[:8]))
        self.assertEqual(event["data"]["artifact"]["name"], "docs-a.md-" + artifact_id_for("late", "docs/a.md")[:8])
        self.assertNotIn("/home", json.dumps(event["data"]))
        # causation = the source event; correlation stands in (no correlation was recorded).
        self.assertEqual(event["causationid"], hold["source_event"]["id"])
        self.assertEqual(h.state.holds(), [])
        self.assertEqual(json.loads(h.state.hold(hold["hold_id"])["resolution"])["via"], "hold-reevaluate")
        # Re-run: nothing left; no second event.
        again = h.sidecar.reevaluate_holds(apply=True)
        self.assertEqual(again["examined"], 0)
        self.assertEqual(h.drain(), [])

    def test_apply_after_crash_between_enqueue_and_resolve_closes_without_second_event(self):
        h = self._world()
        hold, _env = self._old_file_hold(h)
        self._enroll_late(h)
        h.sidecar.reevaluate_holds(apply=True)
        h.drain()
        # Simulate the crash window: the hold row was never closed.
        h.state._db.execute("UPDATE holds SET resolution = NULL WHERE hold_id = ?", (hold["hold_id"],))
        h.state._db.commit()
        report = h.sidecar.reevaluate_holds(apply=True)
        self.assertEqual(report["outcomes"], {"duplicate": 1})
        self.assertEqual(h.state.holds(), [])
        self.assertEqual(h.drain(), [])

    def test_still_unattributable_stays_held(self):
        h = self._world()
        self._old_file_hold(h)  # 'late' never enrolled
        report = h.sidecar.reevaluate_holds(apply=True)
        self.assertEqual(report["outcomes"], {"still_held": 1})
        self.assertEqual(len(h.state.holds()), 1)
        self.assertEqual(h.drain(), [])

    def test_limit_and_basis_filter_oldest_first(self):
        h = self._world()
        for i in range(3):
            self._old_file_hold(h, name=f"d{i}.md", body=f"body {i}")
            # distinct held_at ordering
            h.state._db.execute(
                "UPDATE holds SET held_at = ? WHERE hold_id = ?",
                (f"2026-10-0{i + 1}T00:00:00Z", h.state.holds()[-1]["hold_id"]),
            )
            h.state._db.commit()
        self._enroll_late(h)
        dry = h.sidecar.reevaluate_holds(apply=False, limit=2)
        self.assertEqual([i["logical_path"] for i in dry["items"]], ["docs/d0.md", "docs/d1.md"])
        self.assertTrue(dry["stopped_at_limit"])
        self.assertEqual(dry["not_examined"], 1)
        h.sidecar.reevaluate_holds(apply=True, limit=2)
        self.assertEqual(len(h.state.holds()), 1)
        self.assertEqual(h.state.holds()[0]["title"], "d2.md")
        # A basis that matches nothing examines nothing.
        none = h.sidecar.reevaluate_holds(apply=True, bases={"conversation_reply_delivered"})
        self.assertEqual(none["examined"], 0)
        self.assertEqual(len(h.state.holds()), 1)

    def test_reply_holds_are_not_widened_but_reported_by_cwd_and_producer(self):
        h = self._world()
        home = str(Path.home())
        for i, (wd, producer) in enumerate((
            (home, "hermes-agent:penny"),
            (f"{home}/.agents/workforce/penny", "hermes-agent:penny"),
            (home, "hermes-agent:rererere"),
        )):
            env = turn_completed_envelope(
                reply_text=f"status reply number {i} " + "y" * 120,
                working_directory=wd, thread_id=f"t{i}", extra_data={"delivered": True},
            )
            env["producer"] = producer
            h.sidecar.process(env)
        self.assertEqual(len(h.state.holds()), 3)
        report = h.sidecar.reevaluate_holds(apply=True)
        self.assertEqual(report["outcomes"], {"still_held": 3})
        reply = report["conversation_reply_delivered"]
        self.assertEqual(reply["by_cwd_bucket"], {
            "home": {"still_held": 2}, "workforce": {"still_held": 1},
        })
        self.assertEqual({p["key"]: p["count"] for p in reply["by_producer"]},
                         {"hermes-agent:penny": 2, "hermes-agent:rererere": 1})
        self.assertEqual(len(h.state.holds()), 3)

    def test_inline_reply_hold_attributes_once_cwd_is_enrolled(self):
        h = self._world()
        env = turn_completed_envelope(
            reply_text="a deliverable reply " + "z" * 120,
            working_directory=str(h.tmp / "late"), extra_data={"delivered": True},
        )
        h.sidecar.process(env)
        self.assertEqual(len(h.state.holds()), 1)
        self._enroll_late(h)
        report = h.sidecar.reevaluate_holds(apply=True)
        self.assertEqual(report["by_basis"], {"conversation_reply_delivered": {"enqueued": 1}})
        [event] = h.drain()
        self.assertEqual(event["type"], "bloodbank.project.artifact.create")
        self.assertEqual(event["data"]["project"]["slug"], "late")
        self.assertTrue(event["data"]["artifact"]["name"].startswith("inline-replies-"))
        # New-shape hold carried the live correlation id into the command.
        self.assertEqual(event["correlationid"], env["correlationid"])
        self.assertEqual(event["data"]["origin"]["tool"], "artifact-sidecar")

    def test_denied_location_is_reported_not_published(self):
        h = self._world()
        sha, _ = put_blob(h.store, b"cfg")
        h.state.add_hold(artifact_lib.hold_record(
            reason="t", source_event_id=str(uuid.uuid4()),
            source_event_type="bloodbank.agent.tool.completed",
            source_event_time="2026-10-16T20:11:00Z",
            working_directory=str(h.tmp / "late"), title="app.md", sha256=sha,
            bytes_len=3, media_type="text/markdown", ref=f"sha256:{sha}",
            logical_path=str(h.tmp / "late" / "config" / "app.md"),
        ))
        self._enroll_late(h)
        (h.tmp / "late" / "config").mkdir(parents=True)
        report = h.sidecar.reevaluate_holds(apply=True)
        self.assertEqual(report["outcomes"], {"denied": 1})
        self.assertEqual(h.drain(), [])
        self.assertEqual(len(h.state.holds()), 1)


class PublishResolutionNormalisationTests(unittest.TestCase):
    """--hold-publish must build the same artifact_id a live write would."""

    def _world(self):
        h = Harness()
        self.addCleanup(h.close)
        return h

    def test_absolute_logical_path_becomes_project_relative(self):
        h = self._world()
        path = h.tmp / "repos" / "bb" / "docs" / "n.md"
        # Path-first attributes this write live; craft the pre-fix hold (a
        # distinct source event) as the old cwd-first rule would have left it.
        sha, _ = put_blob(h.store, b"held body")
        h.state.add_hold(artifact_lib.hold_record(
            reason="legacy", source_event_id=str(uuid.uuid4()),
            source_event_type="bloodbank.agent.tool.completed",
            source_event_time="2026-10-16T20:11:00Z", working_directory=None,
            title="n.md", sha256=sha, bytes_len=9, media_type="text/markdown",
            ref=f"sha256:{sha}", logical_path=str(path),
        ))
        [hold] = h.state.holds()
        self.assertTrue(h.state.resolve_hold(hold["hold_id"], "bb"))
        out = h.sidecar.publish_resolution(hold["hold_id"])
        self.assertEqual(out.kind, "enqueued", out.detail)
        self.assertEqual(out.artifact_id, artifact_id_for("bb", "docs/n.md"))
        # A file under no root at all keeps the operator's decision under a
        # synthetic held/ path, never the absolute workstation path.
        lost = artifact_lib.hold_record(
            reason="legacy", source_event_id=str(uuid.uuid4()),
            source_event_type="bloodbank.agent.tool.completed",
            source_event_time="2026-10-16T20:11:00Z", working_directory=None,
            title="z.md", sha256=sha, bytes_len=9, media_type="text/markdown",
            ref=f"sha256:{sha}", logical_path="/nowhere/z.md",
        )
        h.state.add_hold(lost)
        h.state.resolve_hold(lost["hold_id"], "bb")
        out2 = h.sidecar.publish_resolution(lost["hold_id"])
        self.assertEqual(out2.artifact_id, artifact_id_for("bb", f"held/{lost['hold_id'][:16]}"))
        [event, _event2] = h.drain()
        self.assertEqual(event["type"], "bloodbank.project.artifact.create")
        self.assertEqual(event["data"]["origin"]["tool"], "artifact-sidecar")
        validate_envelope(event)

    def test_operator_mapped_deleted_repo_uses_working_directory_relative_path(self):
        h = self._world()
        gone = h.tmp / "deleted-checkout"
        env = tool_completed_envelope(
            path=str(gone / "_bmad-output" / "e.md"), content="epic body",
            working_directory=str(gone),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held")
        [hold] = h.state.holds()
        h.state.resolve_hold(hold["hold_id"], "bb")
        out = h.sidecar.publish_resolution(hold["hold_id"])
        self.assertEqual(out.kind, "enqueued", out.detail)
        self.assertEqual(out.artifact_id, artifact_id_for("bb", "_bmad-output/e.md"))

    def test_resolution_carries_producer_and_correlation(self):
        h = self._world()
        env = turn_completed_envelope(
            reply_text="reply to hold " + "q" * 120, working_directory="/nowhere",
            extra_data={"delivered": True},
        )
        h.sidecar.process(env)
        [hold] = h.state.holds()
        h.state.resolve_hold(hold["hold_id"], "bb")
        out = h.sidecar.publish_resolution(hold["hold_id"])
        self.assertEqual(out.kind, "enqueued", out.detail)
        [event] = h.drain()
        self.assertEqual(event["correlationid"], env["correlationid"])
        self.assertEqual(event["data"]["origin"]["tool"], "artifact-sidecar")

    def test_denied_path_is_not_published_on_resolution(self):
        h = self._world()
        gone = h.tmp / "elsewhere"
        env = tool_completed_envelope(
            path=str(gone / "secrets" / "k.md"), content="k", working_directory=str(gone),
        )
        h.sidecar.process(env)
        # the live pre-check refuses 'secrets/' relative to wd, so craft the hold directly
        sha, _ = put_blob(h.store, b"k")
        h.state.add_hold(artifact_lib.hold_record(
            reason="t", source_event_id=str(uuid.uuid4()), source_event_type="bloodbank.agent.tool.completed",
            source_event_time="2026-10-16T20:11:00Z", working_directory=str(gone), title="k.md",
            sha256=sha, bytes_len=1, media_type="text/markdown", ref=f"sha256:{sha}",
            logical_path=str(gone / "secrets" / "k.md"),
        ))
        [hold] = h.state.holds()
        h.state.resolve_hold(hold["hold_id"], "bb")
        out = h.sidecar.publish_resolution(hold["hold_id"])
        self.assertEqual(out.kind, "skipped", out.detail)
        self.assertEqual(h.drain(), [])


class DismissReplyTextHoldsTests(unittest.TestCase):
    """Reply-text holds from the retired 'every Hermes reply is delivered'
    policy are dismissed (not published, not deleted); file holds stay."""

    def _world(self):
        h = Harness()
        self.addCleanup(h.close)
        return h

    def _reply_hold(self, h, n=0):
        env = turn_completed_envelope(
            reply_text=f"status chatter {n} " + "x" * 200,
            working_directory=str(h.tmp / "nowhere"),
            thread_id=f"thr-{n}",
            extra_data={"delivered": True},
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held", d.detail)

    def _file_hold(self, h):
        env = tool_completed_envelope(
            path=str(h.tmp / "late" / "_bmad-output" / "x.md"), content="body",
            working_directory=str(h.tmp / "late"),
        )
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held", d.detail)

    def test_dry_run_counts_only_reply_text_and_writes_nothing(self):
        h = self._world()
        self._reply_hold(h, 1)
        self._reply_hold(h, 2)
        self._file_hold(h)
        report = h.sidecar.dismiss_reply_text_holds(apply=False)
        self.assertEqual((report["matched"], report["dismissed"]), (2, 0))
        self.assertEqual(len(h.state.holds()), 3)

    def test_apply_dismisses_idempotently_and_keeps_records(self):
        h = self._world()
        self._reply_hold(h, 1)
        self._file_hold(h)
        first = h.sidecar.dismiss_reply_text_holds(apply=True)
        self.assertEqual((first["matched"], first["dismissed"]), (1, 1))
        remaining = h.state.holds()
        self.assertEqual(len(remaining), 1)
        self.assertFalse(remaining[0]["logical_path"].startswith("inline/replies/"))
        self.assertEqual(len(h.state.holds(include_resolved=True)), 2)
        again = h.sidecar.dismiss_reply_text_holds(apply=True)
        self.assertEqual((again["matched"], again["dismissed"]), (0, 0))
        self.assertEqual(h.drain(), [])

    def test_dismissed_hold_cannot_be_published(self):
        h = self._world()
        self._reply_hold(h, 1)
        [hold] = h.state.holds()
        h.sidecar.dismiss_reply_text_holds(apply=True)
        d = h.sidecar.publish_resolution(hold["hold_id"])
        self.assertEqual(d.kind, "error")
        self.assertIn("dismissed", d.detail)
        self.assertFalse(h.state.resolve_hold("nope", "bb"))

    def _hold_in(self, h, workdir, name):
        env = tool_completed_envelope(
            path=str(workdir / "_bmad-output" / name), content=f"body {name}", working_directory=str(workdir))
        [d] = h.sidecar.process(env)
        self.assertEqual(d.kind, "held", d.detail)

    def test_dismiss_workdir_matches_the_clone_and_below_but_not_a_prefix_sibling(self):
        h = self._world()
        clone = h.tmp / "bloodbank-loop"
        self._hold_in(h, clone, "a.md")
        self._hold_in(h, clone / "services" / "artifact-service", "b.md")
        self._hold_in(h, h.tmp / "bloodbank-loop-other", "c.md")
        dry = h.sidecar.dismiss_workdir_holds(str(clone), apply=False)
        self.assertEqual((dry["mode"], dry["matched"], dry["dismissed"]), ("dry-run", 2, 0))
        self.assertEqual(len(h.state.holds()), 3)
        done = h.sidecar.dismiss_workdir_holds(str(clone) + "/", apply=True)
        self.assertEqual((done["matched"], done["dismissed"]), (2, 2))
        [left] = h.state.holds()
        self.assertTrue(left["working_directory"].endswith("bloodbank-loop-other"))
        self.assertEqual(len(h.state.holds(include_resolved=True)), 3)  # records kept
        again = h.sidecar.dismiss_workdir_holds(str(clone), apply=True)
        self.assertEqual((again["matched"], again["dismissed"]), (0, 0))
        self.assertEqual(h.drain(), [])

    def test_dismiss_workdir_refuses_a_relative_or_empty_path(self):
        h = self._world()
        for bad in ("", "relative/dir", "/"):
            with self.assertRaises(ValueError):
                h.sidecar.dismiss_workdir_holds(bad)

    def test_a_dismissed_workdir_hold_cannot_be_published(self):
        h = self._world()
        self._hold_in(h, h.tmp / "clone", "a.md")
        [hold] = h.state.holds()
        h.sidecar.dismiss_workdir_holds(str(h.tmp / "clone"), apply=True)
        d = h.sidecar.publish_resolution(hold["hold_id"])
        self.assertEqual(d.kind, "error")
        self.assertIn("dismissed", d.detail)


if __name__ == "__main__":
    unittest.main(verbosity=2, warnings="error")
