import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.attribution import native_context, resolve_attribution
from core.envelope import build_envelope
from core.validate import validate_envelope


import pytest


@pytest.fixture(autouse=True)
def isolate_git_context(request, monkeypatch):
    if request.node.name != "test_worktree_nested_in_other_project":
        monkeypatch.setattr("core.attribution._git_context", lambda cwd: (None, cwd))


def manifest(path, identity, kind="project"):
    path.mkdir(parents=True, exist_ok=True)
    (path / ".project.json").write_text(json.dumps({"project_id": identity, "kind": kind}))


def registry(project=None, domain=None):
    return {"projects": project or {}, "domains": domain or {}}


def test_precedence_and_fallbacks(tmp_path):
    project, domain = tmp_path / "project", tmp_path / "domain"
    manifest(project, "demo")
    manifest(domain, "midi", "domain")
    r = registry({"demo": {"repo_path": str(project)}, "bound": {"agents": {"skrillex": {}}}},
                 {"midi": {"repo_path": str(domain), "domain": {"specialist": "skrillex"}}})
    nested = project / "nested"
    nested.mkdir()
    assert resolve_attribution(cwd=str(nested), agent="skrillex", registry=r) == ("demo", "project")
    assert resolve_attribution(cwd=str(domain), agent="skrillex", registry=r) == ("bound", "project")
    r["projects"].pop("bound")
    assert resolve_attribution(cwd=str(domain), agent="penny", registry=r) == ("midi", "domain")
    assert resolve_attribution(cwd=str(tmp_path), agent="skrillex", registry=r) == ("midi", "domain")
    assert resolve_attribution(agent="penny", registry=r) == ("penny", "agent")
    assert resolve_attribution(cwd=str(tmp_path), registry=r) == (str(tmp_path), "directory")
    assert resolve_attribution(service="hook-hub", registry=r) == ("hook-hub", "service")


def test_malformed_nearest_manifest_does_not_inherit(tmp_path):
    manifest(tmp_path, "outer")
    child = tmp_path / "child"
    child.mkdir()
    (child / ".project.json").write_text('{')
    r = registry({"outer": {"repo_path": str(tmp_path)}})
    assert resolve_attribution(cwd=str(child), registry=r) == (str(child), "directory")


def test_spoofed_or_unregistered_manifest_is_directory(tmp_path):
    copied = tmp_path / "copied"
    manifest(copied, "other")
    r = registry({"other": {"repo_path": str(tmp_path / "real")}})
    assert resolve_attribution(cwd=str(copied), registry=r) == (str(copied), "directory")
    assert resolve_attribution(cwd=str(copied), registry=registry()) == (str(copied), "directory")


def test_boardless_project_and_invalid_registry(tmp_path):
    manifest(tmp_path, "boardless")
    assert resolve_attribution(cwd=str(tmp_path), registry=registry({"boardless": {"repo_path": str(tmp_path)}})) == ("boardless", "project")
    for bad in ([], None, {"projects": [], "domains": []}, {"projects": {"bad": None}}):
        if bad is None:
            continue
        assert resolve_attribution(agent="penny", registry=bad) == ("penny", "agent")


def test_ambiguous_bindings_do_not_guess():
    r = registry({"a": {"agents": {"penny": {}}}, "b": {"agents": {"penny": {}}}},
                 {"c": {"domain": {"specialist": "penny"}}, "d": {"domain": {"specialist": "penny"}}})
    assert resolve_attribution(agent="penny", registry=r) == ("penny", "agent")


def test_native_context_and_generic_actor(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", "/tmp/profiles/skrillex")
    assert native_context({"data": {"extra": {"cwd": str(tmp_path)}}}, cli="hermes") == (str(tmp_path), "skrillex")
    for key in ("workingDirectory", "workspace_dir"):
        assert native_context({key: str(tmp_path)}) == (str(tmp_path), None)
    assert native_context({"workspacePaths": [str(tmp_path)]}) == (str(tmp_path), None)
    assert native_context({"workspacePaths": [str(tmp_path), "/"]}) == (None, None)
    monkeypatch.setenv("HERMES_HOME", "/tmp/.hermes")
    assert native_context({}, cli="hermes") == (None, None)
    assert resolve_attribution(agent="claude-code", service="claude-hooks", registry=registry()) == ("claude-hooks", "service")
    assert resolve_attribution(cwd="relative", agent="bad.agent", service="hook-hub", registry=registry()) == ("hook-hub", "service")


def test_registry_failure_is_fallback(monkeypatch):
    import core.attribution as a
    monkeypatch.setattr(a, "_CACHE", None)
    def failed(*args, **kwargs):
        raise subprocess.TimeoutExpired("registry", .4)
    monkeypatch.setattr(a.subprocess, "run", failed)
    assert resolve_attribution(agent="penny") == ("penny", "agent")


def test_a_missed_registry_read_uses_the_last_good_snapshot(monkeypatch):
    import os
    import time
    import core.attribution as a
    good = registry({"earshot": {"agents": {"earshot-pm": {}}}})
    answers = [subprocess.CompletedProcess([], 0, json.dumps(good).encode())]
    def run(*args, **kwargs):
        if answers:
            return answers.pop()
        raise subprocess.TimeoutExpired("registry", 1)
    monkeypatch.setattr(a.subprocess, "run", run)
    def new_process(age):
        monkeypatch.setattr(a, "_CACHE", None)
        if age is not None:
            then = time.time() - age
            os.utime(a._snapshot_path(), (then, then))
        return resolve_attribution(agent="earshot-pm")
    assert new_process(None) == ("earshot", "project")      # read and saved
    assert new_process(5) == ("earshot", "project")         # fresh: no read needed
    assert new_process(3600) == ("earshot", "project")      # read fails: last good answers
    assert new_process(8 * 86400) == ("earshot-pm", "agent")  # too old to trust


def test_a_subagent_id_is_not_an_agent_name(monkeypatch, tmp_path):
    (tmp_path / "profiles" / "penny").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert native_context({"cwd": "/tmp", "agent_id": "adf64d8ae28d0e0a0"}) == ("/tmp", None)
    assert native_context({"cwd": "/tmp", "agent_id": "penny"}) == ("/tmp", "penny")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "other"))
    assert native_context({"agent_id": "penny"}) == (None, "penny")


def test_worktree_nested_in_other_project(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    git("init")
    git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "initial")
    manifest(repo, "own")
    # Manifest is intentionally not tracked, forcing canonical checkout resolution.
    outer = tmp_path / "outer"
    manifest(outer, "outer")
    tree = outer / "tree"
    git("worktree", "add", "--detach", str(tree), "HEAD")
    r = registry({"own": {"repo_path": str(repo)}, "outer": {"repo_path": str(outer)}})
    assert resolve_attribution(cwd=str(tree), registry=r) == ("own", "project")
    assert resolve_attribution(cwd=str(tree), registry=registry()) == (str(repo), "directory")


def test_all_fallbacks_pass_real_contract(tmp_path):
    for pair in (("bb", "project"), ("midi", "domain"), ("penny", "agent"),
                 (str(tmp_path), "directory"), ("hook-hub", "service")):
        envelope = build_envelope(ce_type="bloodbank.agent.session.started", source="urn:test",
                                  producer="test", service="test", actor={"type": "service", "agent_id": "test"},
                                  data={"session_id": "test"}, correlation_id="11111111-1111-4111-8111-111111111111",
                                  causation_id="11111111-1111-4111-8111-111111111111", ordering_key="test:1", attribution=pair)
        validate_envelope(envelope)


def test_prepared_envelope_survives_reset(tmp_path):
    from core.session import SessionState
    path = tmp_path / "session.json"
    s = SessionState(path, native_id="test")
    legacy = {"id": "fact", "type": "bloodbank.agent.session.started", "data": {}}
    s.prepare_publication("fact", legacy)
    s.reset("test")
    assert SessionState(path, native_id="test").publication_envelope("fact") == legacy
    assert s.publication_envelope("another") is None
