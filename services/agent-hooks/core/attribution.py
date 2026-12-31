"""One bounded attribution resolver for newly constructed agent facts.

PJangler owns identities; manifests/registry are evidence, not folder basenames.
Call this off the native hook response path. Never pass a service process's cwd.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from .board import find_manifest

_LOG = logging.getLogger(__name__)
_ID = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
REGISTRY_URL = "http://127.0.0.1:8764/v1/registry"
_GENERIC = frozenset({"claude", "claude-code", "codex", "copilot", "hermes", "opencode", "gemini", "kimi"})
_CACHE = None
_CACHE_UNTIL = 0.0


def _id(value):
    return value if isinstance(value, str) and len(value) <= 128 and _ID.fullmatch(value) else None


def _directory(value):
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
        return None
    try:
        return str(Path(value).resolve())
    except (OSError, RuntimeError, ValueError):
        return None


def native_context(payload, *, cli=None):
    """Extract native workspace/profile evidence without falling back to os.getcwd()."""
    rows = [payload] if isinstance(payload, dict) else []
    # Supported adapters nest native fields in extra/data; limit traversal.
    for row in list(rows):
        for key in ("extra", "data"):
            child = row.get(key)
            if isinstance(child, dict):
                rows.append(child)
                if isinstance(child.get("extra"), dict):
                    rows.append(child["extra"])
    cwd = next((_directory(row.get(key)) for row in rows
                for key in ("cwd", "working_directory", "workingDirectory", "workspace_dir")
                if _directory(row.get(key))), None)
    if not cwd:
        paths = [path for row in rows for path in
                 (row.get("workspacePaths") if isinstance(row.get("workspacePaths"), list) else [])
                 if _directory(path)]
        unique = {_directory(path) for path in paths}
        cwd = next(iter(unique)) if len(unique) == 1 else None
    agent = next((_id(row.get(key)) for row in rows for key in ("profile_name", "target_agent_id", "agent_id")
                  if _id(row.get(key)) and row[key] not in _GENERIC), None)
    if not agent and cli == "hermes":
        home = Path(os.environ.get("HERMES_HOME", ""))
        if home.parent.name == "profiles":
            agent = _id(home.name)
    return cwd, agent


def _git_context(cwd):
    """(workspace root, canonical main checkout); a linked tree never inherits its container."""
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel"],
            capture_output=True, text=True, timeout=0.2, check=True,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        )
        common, top = map(Path, result.stdout.splitlines())
        canonical = common.parent if common.name == ".git" else top
        return str(top.resolve()), str(canonical.resolve())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, cwd


def _git_root(cwd):
    return _git_context(cwd)[1]


def _registry():
    """Use a killable child so a trickling response cannot defeat the total deadline.

    No shell, auth, file writes, or unbounded network retry. Long-lived producers
    reuse a short in-memory snapshot, including brief negative caching on outage.
    """
    global _CACHE, _CACHE_UNTIL
    if _CACHE is not None and time.monotonic() < _CACHE_UNTIL:
        return _CACHE
    source = (
        "import sys,urllib.request; "
        "r=urllib.request.urlopen(sys.argv[1],timeout=.2); "
        "b=r.read(4194305); "
        "sys.exit(2) if len(b)>4194304 else sys.stdout.buffer.write(b)"
    )
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", source,
                               os.environ.get("PJANGLER_REGISTRY_URL", REGISTRY_URL)],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=0.4, check=True)
        data = json.loads(proc.stdout)
        if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
            raise ValueError("invalid registry shape")
        if not isinstance(data.get("domains", {}), dict):
            raise ValueError("invalid domain registry shape")
        _CACHE = data
        _CACHE_UNTIL = time.monotonic() + 15
    except (OSError, ValueError, subprocess.SubprocessError):
        _LOG.warning("attribution registry unavailable or invalid; using identity fallback")
        _CACHE, _CACHE_UNTIL = {"projects": {}, "domains": {}}, time.monotonic() + 2
    return _CACHE


def _manifest(directory, top, canonical):
    path = find_manifest(directory)
    # A worktree's containing repo is not its parent project. Stop at its own git root.
    if path and top and not path.is_relative_to(Path(top)):
        path = None
    if path is None and top and canonical != top:
        path = find_manifest(canonical)
        if path and not path.is_relative_to(Path(canonical)):
            path = None
    if path is None:
        return None, None, False
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("invalid manifest")
        value = _id(data.get("project_id") or data.get("project_slug"))
        kind = data.get("kind", "project")
        if not value or kind not in ("project", "domain"):
            raise ValueError("invalid manifest identity")
        location = path.parent
        if top and canonical != top and location.is_relative_to(Path(top)):
            location = Path(canonical) / location.relative_to(Path(top))
        return (value, kind), str(location.resolve()), True
    except (OSError, ValueError, RuntimeError):
        _LOG.warning("attribution nearest manifest invalid; refusing parent inheritance")
        return None, None, True


def resolve_attribution(*, cwd=None, agent=None, service="bloodbank", registry=None):
    """Return (value, kind), falling through safely without inventing a project.

    Precedence: workspace project, bound project, workspace domain, specialist's
    domain, named agent, canonical directory, producer service. Registry membership
    AND matching canonical location are required for workspace attribution.
    """
    directory = _directory(cwd)
    agent = _id(agent)
    if agent in _GENERIC:
        agent = None
    if not directory and not agent:
        return _id(service) or "bloodbank", "service"
    registry = _registry() if registry is None else registry
    projects = registry.get("projects", {}) if isinstance(registry, dict) else {}
    domains = registry.get("domains", {}) if isinstance(registry, dict) else {}
    projects = projects if isinstance(projects, dict) else {}
    domains = domains if isinstance(domains, dict) else {}
    top, root = _git_context(directory) if directory else (None, None)
    identity, location, found = _manifest(directory, top, root) if directory else (None, None, False)

    def workspace(kind, rows):
        if not identity or identity[1] != kind:
            return None
        row = rows.get(identity[0])
        if isinstance(row, dict) and _directory(row.get("repo_path")) == location:
            return identity[0]
        _LOG.warning("attribution manifest does not match registered location")
        return None

    project = workspace("project", projects)
    if project:
        return project, "project"
    if agent:
        matches = [key for key, row in projects.items() if _id(key) and isinstance(row, dict)
                   and isinstance(row.get("agents"), dict) and agent in row["agents"]
                   and isinstance(row["agents"][agent], dict)]
        if len(matches) == 1:
            return matches[0], "project"
        if len(matches) > 1:
            _LOG.warning("attribution agent project binding ambiguous")
    domain = workspace("domain", domains)
    if domain:
        return domain, "domain"
    if directory and not found:
        matches = []
        for key, row in domains.items():
            path = _directory(row.get("repo_path")) if isinstance(row, dict) else None
            if _id(key) and path and (root == path or directory == path or directory.startswith(path + os.sep)):
                matches.append((len(path), key))
        if matches:
            return max(matches)[1], "domain"
    if agent:
        matches = [key for key, row in domains.items() if _id(key) and isinstance(row, dict)
                   and isinstance(row.get("domain"), dict) and row["domain"].get("specialist") == agent]
        if len(matches) == 1:
            return matches[0], "domain"
        if len(matches) > 1:
            _LOG.warning("attribution domain specialist binding ambiguous")
        return agent, "agent"
    if directory:
        return root, "directory"
    return _id(service) or "bloodbank", "service"


def main():
    """Shared subprocess bridge for non-Python producers; JSON on stdin/stdout."""
    data = json.loads(sys.stdin.buffer.read(65537))
    value, kind = resolve_attribution(cwd=data.get("cwd"), agent=data.get("agent"),
                                      service=data.get("service", "bloodbank"))
    print(json.dumps({"project": value, "project_kind": kind}))


if __name__ == "__main__":
    main()
