#!/usr/bin/env python3
"""Restart every systemd --user unit whose code landed in the shared checkout.

A unit runs ~/code/33GOD/bloodbank (the "shared" checkout). When an epic lands there by pull, nothing
restarts the units, so they keep running the code they started with. This closes that gap for every
unit that runs code from the checkout, whatever it is named:

  * every --user service is considered (one list-unit-files, one batched `systemctl show`); a unit's
    CODE TREE is its WorkingDirectory when that is inside the shared checkout or the clone, else the
    directory of the first ExecStart argument that is (hook-hub.service: `python3 .../hook-hub/hub.py`,
    no WorkingDirectory; it ran stale code for a whole landing while only `bloodbank-*` was looked at).
    A unit with neither, and no bridge drop-in, is not listed;
  * an ACTIVE unit with a tracked file under its code tree newer than its ActiveEnterTimestamp is
    restarted; a oneshot unit never is (each run starts on the code on disk), and a unit whose unit file
    changed on disk (NeedDaemonReload) gets one daemon-reload before its restart;
  * a unit bridged to the loop clone by a `loop-clone.conf` drop-in (the documented way to run an epic
    before it lands) loses that drop-in once the clone's subtree is in the shared checkout (the clone
    HEAD is an ancestor of the shared HEAD, or the subtree tree hashes are equal), and is restarted if it
    was active. A bridge whose subtree has not landed is kept, with the reason printed;
  * "tracked code" is the code tree plus the sibling trees and files the unit imports at run time
    (`WATCH` below: artifact-service loads its wire contract from services/agent-hooks/core and the schemas,
    hook-hub imports agent-hooks core; a unit that imports `core` or the schemas tree with no row prints
    `warn:` in the dry run, and a test fails for any tracked unit template that does), so a landing that touches only a dependency restarts it too, and a
    half-edited dependency holds it as `dirty`;
  * a unit whose subtree in the shared checkout has tracked, uncommitted modifications (another agent's
    work in progress, an autostash) or whose checkout is mid-rebase is left alone (`dirty`): neither a
    restart nor a bridge retire runs onto half-edited code, and that is not a failure;
  * the installed text of every unit that has a repo template is compared with it (comments aside, then
    comments): a difference prints `drift:` and changes nothing (an install is the operator's act, DW-52);
  * a stopped or failed unit is NEVER started;
  * a restart that systemctl accepts but that does not read `active` within ~10 s is a failure (a crash loop).

Dry run by default: it prints the plan and changes nothing. `--apply` does it. One line per unit; exit 1
when a restart failed and 2 when systemd cannot be queried. Stdlib only. The decision is `plan()`, a pure function; systemctl and git sit in
`System`, a thin adapter the tests replace.

  python3 ops/systemd/redeploy-landed.py                 # dry run
  python3 ops/systemd/redeploy-landed.py --apply --clone ~/code/bloodbank-loop
"""
from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import time
from pathlib import Path

BRIDGE = "loop-clone.conf"
DEFAULT_SHARED = "~/code/33GOD/bloodbank"
DEFAULT_CLONE = "~/code/bloodbank-loop"

# Code a unit loads from OUTSIDE its WorkingDirectory, as paths relative to the repo root (the shared
# checkout, or the clone for a bridged unit). Add a row when a service imports a sibling tree. An absent
# path is ignored, so a row is harmless on a checkout that predates it.
# The artifact units import the wire contract: core.validate (services/agent-hooks/core) and the artifact
# command/fact schemas it loads (project/, which $refs _common/).
_CONTRACT = ("services/agent-hooks/core", "schemas/bloodbank/project", "schemas/_common")
WATCH = {
    # contract.py puts services/agent-hooks on sys.path and imports core.validate; the env file is read by
    # ExecStart through `op run`.
    "bloodbank-artifact-service.service": _CONTRACT + ("ops/systemd/artifact-service",),
    # main.py / sidecar.py and the projector import core.validate and core.envelope the same way.
    "bloodbank-artifact-sidecar.service": _CONTRACT,
    # the env file with the private-host credential refs is read by ExecStart through `op run` (story 5.1).
    "bloodbank-artifact-vault-projector.service": _CONTRACT + ("ops/systemd/artifact-vault-projector",),
    # hub.py (code tree services/hook-hub) imports core.envelope/validate/nats_publish once, through facts.py
    # and observations.py; codex_native once dispatch calls orca_retirement.direct_owner_present; cli_paths
    # once the installed-inventory collector runs. No restart is needed for hooks.master.json and the
    # registries (reloaded on mtime), publish.py and every handler (a fresh process per hook), or
    # health/installed_inventory.py and sync.py (re-executed per collection).
    # core.envelope imports core.validate, which loads and caches every schema once (lru_cache), so a schema
    # landing needs a restart too: the DW-23 guard found this row missing.
    "hook-hub.service": ("services/agent-hooks/core", "schemas", "services/agent-hooks/codex_native.py",
                         "services/agent-hooks/cli_paths.py"),
    # contract.py builds its closed operation list from the whole schema tree at start, through
    # scripts/secret_topology_guard.py; the consumer's json and env file are read by ExecStart.
    "bloodbank-ephemeral-mobile-deploy-hub-pair.service": (
        "schemas", "scripts/secret_topology_guard.py", "ops/systemd/ephemeral-ingress"),
}
# target-watch (both units, WorkingDirectory services/target-watch): envelope.py puts services/agent-hooks on
# sys.path and imports core.validate once, then match_service.py / sink.py call it on every envelope;
# xsender.py and core.validate read the schemas tree. Without these rows a landing that touched only
# core/validate.py or a schema left both units on the stale validator for days (measured 2026-12-05).
_TARGET_WATCH = ("services/agent-hooks/core", "schemas")
WATCH["target-watch-match.service"] = _TARGET_WATCH
WATCH["target-watch-sink.service"] = _TARGET_WATCH
# Daemons that re-exec themselves (same PID, so systemd's start time never moves) when their script or
# services/agent-hooks/core changes: services/agent-hooks/core/hotreload.py. A restart would only repeat it.
SELF_RELOADING = frozenset({"asm-orcapaint.service", "asm-tabpaint.service"})
SHOW_PROPS = ("Id", "Type", "WorkingDirectory", "ExecStart", "ActiveState", "ActiveEnterTimestamp", "DropInPaths",
              "NeedDaemonReload", "FragmentPath")


# --- what a unit imports from OUTSIDE its code tree (DW-23) ----------------------------------------------
# `WATCH` is hand-kept, so a service that starts importing a sibling tree stayed invisible until it ran stale
# code for days (hook-hub, target-watch, both measured). `unwatched` reads the code instead: it finds the
# sibling trees a code tree reaches (agent-hooks `core`, and the `schemas` tree that core.validate loads) and
# says which no WATCH row addresses. Used by the dry-run (a `warn:` line per gap) and pinned over every
# tracked unit template by test_redeploy_landed.py, so a new unit that imports core fails a test, not a landing.
CORE_TREE = "services/agent-hooks/core"
SCHEMAS_TREE = "schemas"
_CORE_ABS = re.compile(r"^\s*(?:from\s+core\.(\w+)\s+import|import\s+core\.(\w+)|from\s+core\s+import\s+([\w, ]+))")
_CORE_REL = re.compile(r"^\s*from\s+\.(\w+)\s+import|^\s*from\s+\.\s+import\s+([\w, ]+)")
_SCHEMAS_LITERAL = re.compile(r"""["']schemas["']""")
_SKIP_DIRS = frozenset({".venv", "venv", "node_modules", "__pycache__", "tests", ".git", "build", "dist"})


def _source_files(tree: Path):
    """Non-test *.py files under a code tree (a single file counts as a tree of one)."""
    if tree.is_file():
        yield tree
        return
    for dirpath, dirnames, filenames in os.walk(tree):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.endswith(".egg-info")]
        for fn in filenames:
            if fn.endswith(".py") and not fn.startswith("test_") and fn != "conftest.py":
                yield Path(dirpath) / fn


def _imported_core_names(text: str, relative: bool) -> set:
    """Module names under agent-hooks `core` that `text` imports: `from core.x import y`, `import core.x`,
    `from core import x as y` and the parenthesised multi-line form (relative=False), or the in-package
    `from .x import y` / `from . import x` (relative=True). Parsed with ast, so aliases, parentheses,
    continuation lines and `import core.x as c` all resolve; a file that does not parse falls back to a
    line regex (best effort)."""
    mods = set()
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        for line in text.splitlines():
            m = (_CORE_REL if relative else _CORE_ABS).match(line)
            if m:
                mods.update(g.strip() for grp in m.groups() if grp for g in grp.split(","))
        return mods
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            head = (node.module or "").split(".")
            if relative:
                if node.level != 1:
                    continue
                if node.module:
                    mods.add(head[0])
                else:
                    mods.update(a.name for a in node.names)
            elif node.level == 0 and head[0] == "core":
                if len(head) > 1:
                    mods.add(head[1])
                else:
                    mods.update(a.name for a in node.names if a.name != "*")
        elif isinstance(node, ast.Import) and not relative:
            for a in node.names:
                parts = a.name.split(".")
                if parts[0] == "core" and len(parts) > 1:
                    mods.add(parts[1])
    return mods


def _core_modules(text: str) -> set:
    return _imported_core_names(text, relative=False)


def _core_closure(core: Path, mods: set) -> set:
    """`mods` plus every core module they import (`from .validate import ...`), transitively."""
    seen, todo = set(), set(mods)
    while todo:
        mod = todo.pop()
        if mod in seen:
            continue
        seen.add(mod)
        path = core / f"{mod}.py"
        if not path.is_file():
            continue
        todo.update(_imported_core_names(path.read_text(encoding="utf-8", errors="replace"), relative=True))
    return seen


def outside_trees(repo_root: str, tree: str) -> dict:
    """{sibling tree relative to the repo root: one file that reaches it} for a unit code tree. Pure reads.

    `services/agent-hooks/core` when the code does `from core.x import`, `import core.x` or
    `from core import x` (and the tree has no `core` of its own); `schemas` when it names the schemas tree
    or reaches core.validate, which loads and caches every schema (core/validate.py `_schemas_root`)."""
    root, code = Path(repo_root), Path(tree)
    out, mods, own_core = {}, set(), (code / "core").is_dir()
    for path in _source_files(code):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = str(path.relative_to(code) if code.is_dir() else path.name)
        found = set() if own_core else _core_modules(text)
        if found:
            mods |= found
            out.setdefault(CORE_TREE, rel)
        if any(_SCHEMAS_LITERAL.search(ln) for ln in text.splitlines() if not ln.lstrip().startswith("#")):
            out.setdefault(SCHEMAS_TREE, rel)
    if mods and "validate" in _core_closure(root / CORE_TREE, mods):
        out.setdefault(SCHEMAS_TREE, out[CORE_TREE])
    return out


def _addressed(dep: str, rows) -> bool:
    """A WATCH row addresses a dependency when it is the tree, an ancestor, or a deliberate narrower part."""
    return any(dep == r or dep.startswith(r.rstrip("/") + "/") or r.startswith(dep.rstrip("/") + "/") for r in rows)


def unwatched(repo_root: str, tree: str, unit_name: str, watch: dict | None = None) -> list:
    """[(sibling tree, file that reaches it)] this unit imports from outside its code tree and no WATCH row
    addresses, sorted. A dependency inside the unit's own code tree is its WorkingDirectory's job, not a row's."""
    rows = (WATCH if watch is None else watch).get(unit_name, ())
    root, code = Path(repo_root).resolve(), Path(tree).resolve()
    gaps = []
    for dep, via in sorted(outside_trees(str(root), str(code)).items()):
        target = root / dep
        if code == target or code in target.parents:
            continue
        if not _addressed(dep, rows):
            gaps.append((dep, via))
    return gaps


def watch_warnings(units: list, shared: str, watch: dict | None = None) -> list:
    """One `warn:` line per (unit, unwatched sibling tree) for the units that run the shared checkout. Pure
    reads; advisory only (a gap never changes the plan, it tells the operator a WATCH row is missing)."""
    out = []
    for u in units:
        tree = u.get("workdir") or ""
        if not tree or not _under(tree, shared) or u.get("type") == "oneshot" or u.get("self_reloads"):
            continue
        for dep, via in unwatched(shared, tree, u["name"], watch):
            out.append(f"warn: {u['name']} imports {dep} ({via}) from outside its code tree and WATCH has no row "
                       f"for it: a landing that touches only {dep} will not restart it")
    return out


# --- installed unit text vs the repo template (DW-52) ---------------------------------------------------
# NeedDaemonReload only fires when the unit file systemd loaded changed, and an installed unit is a COPY
# (render-install.py), so a repo-side edit never reaches it: the sidecar unit sat without the story 5.2
# comment block, and a changed directive would sit the same way. Advisory only: installing is the
# operator's act (`python3 ops/systemd/render-install.py --install --force`).
_INTERPRETER = re.compile(r"(?:^|/)python3(?:\.\d+)*$")


def _normalized(text: str, home: str, roots) -> tuple:
    """(directive lines, comment lines) of a unit with the per-machine rendering undone: %h expanded, the
    checkout root and the interpreter replaced by placeholders. Section headers stay in the directive list."""
    directives, comments = [], []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        line = line.replace("%h", home)
        for root in sorted({r for r in (*roots, f"{home}/code/33GOD/bloodbank") if r}, key=len, reverse=True):
            line = line.replace(root, "<repo>")
        (comments if line.startswith(("#", ";")) else directives).append(line)
    out = []
    for line in directives:
        if line.startswith("ExecStart="):
            key, _, value = line.partition("=")
            line = key + "=" + " ".join("<python>" if _INTERPRETER.search(t) else t for t in value.split())
        out.append(line)
    return out, comments


def unit_drift(installed: str, template: str, home: str, roots=()) -> tuple:
    """(directive lines that differ, comment lines that differ) between an installed unit and its repo
    template, after undoing the per-machine rendering. (0, 0) is in sync. Pure."""
    a_dir, a_com = _normalized(installed, home, roots)
    b_dir, b_com = _normalized(template, home, roots)
    d = len(set(a_dir) ^ set(b_dir)) + (0 if a_dir == b_dir or set(a_dir) != set(b_dir) else 1)
    return d, len(set(a_com) ^ set(b_com)) + (0 if a_com == b_com or set(a_com) != set(b_com) else 1)


def unit_templates(repo_root: str) -> dict:
    """{installed unit name: template path} for every tracked *.service template in the checkout. A template
    `x.service` installs as `x.service` or `bloodbank-x.service` (render-install.py), so both names map."""
    root, out = Path(repo_root), {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and d != ".worktrees"]
        for fn in filenames:
            if fn.endswith(".service"):
                path = Path(dirpath) / fn
                out.setdefault(fn, path)
                out.setdefault("bloodbank-" + fn, path)
    return out


def drift_warnings(units: list, repo_root: str, home: str, read=lambda p: Path(p).read_text(encoding="utf-8")) -> list:
    """One `drift:` line per unit whose installed text differs from its repo template. Advisory only."""
    templates, out = unit_templates(repo_root), []
    for u in units:
        template, fragment = templates.get(u["name"]), u.get("fragment") or ""
        if template is None or not fragment:
            continue
        try:
            if Path(fragment).resolve() == Path(template).resolve():
                continue  # the installed unit is a link to the template
            d, c = unit_drift(read(fragment), read(template), home, (repo_root,))
        except OSError:
            continue
        rel = Path(template).relative_to(repo_root)
        if d:
            out.append(f"drift: {u['name']} installed unit differs from {rel} ({d} directive line(s)): "
                       f"python3 ops/systemd/render-install.py --install --force, then daemon-reload and a restart")
        elif c:
            out.append(f"drift: {u['name']} installed unit has stale comments against {rel} ({c} line(s)); "
                       f"no behaviour differs: render-install.py --install --force and daemon-reload, no restart")
    return out


def _under(path: str, root: str) -> bool:
    try:
        Path(path).relative_to(root)
        return True
    except ValueError:
        return False


def code_tree(workdir: str, argv: list, roots, is_dir=lambda path: False) -> tuple:
    """(code tree, "WorkingDirectory" | "ExecStart") of a unit, or (None, "none"). Pure.

    The WorkingDirectory when it is inside one of `roots` (the shared checkout, the clone); else the
    first absolute ExecStart argument inside one: a script's directory, or the argument itself when
    `is_dir` says it is a directory. systemd reports a unit without WorkingDirectory as running in
    $HOME, which is never inside a root."""
    roots = [r for r in roots if r]
    if workdir and any(_under(workdir, r) for r in roots):
        return workdir, "WorkingDirectory"
    for arg in argv:
        if arg.startswith("/") and any(_under(arg, r) and arg != r for r in roots):
            return (arg if is_dir(arg) else str(Path(arg).parent)), "ExecStart"
    return None, "none"


def exec_argv(values: list) -> list:
    """Every argv token of `systemctl show -p ExecStart` values (one value per ExecStart line). Pure."""
    return [tok for value in values for m in re.finditer(r"argv\[\]=(.*?) ;", value) for tok in m.group(1).split()]


def parse_show(text: str) -> list:
    """`systemctl show` of several units: one dict per blank-line-separated block; ExecStart is a list
    because a unit may have several ExecStart lines. Pure."""
    blocks, cur = [], {}
    for line in text.splitlines():
        if not line.strip():
            if cur:
                blocks.append(cur)
            cur = {}
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key == "ExecStart":
            cur.setdefault("ExecStart", []).append(value)
        else:
            cur[key] = value
    if cur:
        blocks.append(cur)
    return blocks


def plan(units: list, repo: dict) -> list:
    """Decide what to do with each unit. Pure.

    unit: {name, active (bool), entered (epoch float | None), workdir (the code tree), dropins [paths],
           newest (newest mtime of a tracked file under workdir, epoch | None),
           dirty (reason str when the shared checkout is mid-rebase or has tracked modifications under the
                  unit's subtree, else None),
           optional: source ("WorkingDirectory" | "ExecStart"), type (systemd Type=), need_reload (bool),
                     self_reloads (bool: the daemon re-execs itself on a code change)}
    repo: {shared, clone, landed: {unit name: (bool, reason)}}  -- `landed` is only read for bridged units
    Returns one {unit, action, reason, reload, dropin?} per unit; action is one of
    restart | retire-bridge | keep-bridge | dirty | current | skip-stopped | skip-oneshot | skip-foreign.
    `reload` asks apply() for a daemon-reload before this unit's restart (its unit file changed on disk)."""
    out = []
    for u in units:
        out.append({**_decide(u, repo), "reload": bool(u.get("need_reload"))})
    return out


def _decide(u: dict, repo: dict) -> dict:
    name = u["name"]
    bridge = next((d for d in u.get("dropins") or [] if os.path.basename(d) == BRIDGE), None)
    workdir = u.get("workdir") or ""
    if bridge:
        landed, why = (repo.get("landed") or {}).get(name, (False, "no landing check available"))
        if not landed:
            return {"unit": name, "action": "keep-bridge", "reason": f"clone code not landed: {why}"}
        if u.get("dirty"):
            return {"unit": name, "action": "keep-bridge",
                    "reason": f"landed ({why}) but the shared checkout is not settled: {u['dirty']}"}
        return {"unit": name, "action": "retire-bridge", "dropin": bridge, "restart": u["active"],
                "reason": why if u["active"] else f"{why}; unit is not active, not started"}
    if not (workdir and _under(workdir, repo["shared"])):
        return {"unit": name, "action": "skip-foreign",
                "reason": f"{u.get('source') or 'WorkingDirectory'} code tree {workdir or '(none)'} "
                          "is not in the shared checkout"}
    if u.get("type") == "oneshot":
        return {"unit": name, "action": "skip-oneshot", "reason": "oneshot: every run starts on the code on disk"}
    if u.get("self_reloads"):
        return {"unit": name, "action": "current", "reason": "re-execs itself when its code changes (core/hotreload.py)"}
    if not u["active"]:
        return {"unit": name, "action": "skip-stopped", "reason": "not active: never started here"}
    entered, newest = u.get("entered"), u.get("newest")
    if entered is None or newest is None:
        return {"unit": name, "action": "current", "reason": "no start time or tracked files to compare"}
    if newest > entered and u.get("dirty"):
        return {"unit": name, "action": "dirty", "reason": f"newer tracked code, but not restarting onto it: {u['dirty']}"}
    if newest > entered:
        return {"unit": name, "action": "restart",
                "reason": f"tracked code is {int(newest - entered)}s newer than the running process"}
    return {"unit": name, "action": "current", "reason": "running the code on disk"}


class SystemdError(RuntimeError):
    """systemd could not be queried (no user bus, systemctl missing)."""


class System:
    """systemctl and git, as thin as possible. Tests substitute a fake with the same methods."""

    SETTLE_S = 3.0  # a restarted unit gets this long before it is judged
    GIVE_UP_S = 10.0  # ...and this long in all to read `active`

    def __init__(self, shared: str, clone: str | None):
        self.shared, self.clone = shared, clone

    @staticmethod
    def _run(cmd: list, cwd: str | None = None):
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)

    def units(self) -> list:
        """Every --user service whose code tree is in the shared checkout or the clone, or that carries a
        loop-clone bridge drop-in. One list-unit-files, one batched show (about 300 units here)."""
        listing = self._run(["systemctl", "--user", "list-unit-files", "--type=service", "--no-legend", "--no-pager"])
        if listing.returncode != 0 and listing.stderr.strip():  # no match is rc 1 with nothing on stderr
            raise SystemdError(listing.stderr.strip())
        names = sorted({line.split()[0] for line in listing.stdout.splitlines() if line.strip()})
        names = [n for n in names if n.endswith(".service") and "@." not in n]  # a template has no state
        if not names:
            return []
        show = self._run(["systemctl", "--user", "show", "--timestamp=unix", "-p", ",".join(SHOW_PROPS), *names])
        if show.returncode != 0 and not show.stdout.strip():
            raise SystemdError((show.stderr or "systemctl show failed").strip())
        roots, out, seen = (self.shared, self.clone), [], set()
        for kv in parse_show(show.stdout):
            name = kv.get("Id", "")
            if not name or name in seen:  # an alias shows its target's Id
                continue
            seen.add(name)
            ts = kv.get("ActiveEnterTimestamp", "")
            entered = float(ts[1:]) if ts.startswith("@") else None
            workdir = kv.get("WorkingDirectory", "")
            if workdir.startswith("!"):  # systemd marks an optional directory with a leading "!"
                workdir = workdir[1:]
            if workdir:  # --shared/--clone are resolved; a symlinked WorkingDirectory must compare equal
                workdir = str(Path(workdir).resolve())
            argv = [str(Path(a).resolve()) if a.startswith("/") else a for a in exec_argv(kv.get("ExecStart", []))]
            tree, source = code_tree(workdir, argv, roots, is_dir=lambda path: Path(path).is_dir())
            dropins = kv.get("DropInPaths", "").split()
            if tree is None and not any(os.path.basename(d) == BRIDGE for d in dropins):
                continue
            tree = tree or workdir
            out.append({"name": name, "active": kv.get("ActiveState") == "active", "entered": entered,
                        "workdir": tree, "source": source, "type": kv.get("Type", ""),
                        "need_reload": kv.get("NeedDaemonReload") == "yes", "dropins": dropins,
                        "fragment": kv.get("FragmentPath", ""),
                        "self_reloads": name in SELF_RELOADING,
                        "newest": self.newest_tracked(tree, name), "dirty": self.dirty(tree, name)})
        return sorted(out, key=lambda u: u["name"])

    def _root_of(self, workdir: str) -> str | None:
        for root in (self.shared, self.clone):
            if root and workdir and _under(workdir, root):
                return root
        return None

    def watched(self, workdir: str, name: str = "") -> list:
        """The unit's code trees: its WorkingDirectory first, then the `WATCH` rows that exist, all
        absolute and under the same repo root as the WorkingDirectory."""
        root = self._root_of(workdir)
        out = [workdir] if workdir else []
        if root:
            out += [str(Path(root) / rel) for rel in WATCH.get(name, ()) if (Path(root) / rel).exists()]
        return out

    def dirty(self, workdir: str, name: str = "") -> str | None:
        """Why the shared checkout is not settled for the unit at `workdir`, or None. The shared checkout
        is mid-rebase, or has tracked modifications under the unit's subtree or a watched dependency (the
        same relative path, whether the unit runs the shared checkout or the clone through a bridge)."""
        root = self._root_of(workdir)
        if not workdir or root is None:
            return None
        for marker in ("rebase-merge", "rebase-apply"):
            r = self._run(["git", "-C", self.shared, "rev-parse", "--git-path", marker])
            if r.returncode == 0:
                path = Path(r.stdout.strip())
                if not path.is_absolute():
                    path = Path(self.shared) / path
                if path.exists():
                    return f"the shared checkout is mid-rebase ({marker})"
        subs = [str(Path(w).relative_to(root)) for w in self.watched(workdir, name)]
        st = self._run(["git", "-C", self.shared, "status", "--porcelain", "--untracked-files=no", "--", *subs])
        if st.returncode == 0 and st.stdout.strip():
            return f"{len(st.stdout.splitlines())} tracked file(s) under {', '.join(subs)} modified in the shared checkout"
        return None

    def newest_tracked(self, workdir: str, name: str = "") -> float | None:
        """Newest mtime of a tracked file under the WorkingDirectory or a watched dependency."""
        if not workdir or not Path(workdir).is_dir():
            return None
        newest = None
        for tree in self.watched(workdir, name):
            path = Path(tree)  # a WATCH row is a tree or a single file
            base, spec = (path, ".") if path.is_dir() else (path.parent, path.name)
            listing = self._run(["git", "-C", str(base), "ls-files", "-z", "--", spec]) if path.exists() else None
            if listing is None or listing.returncode != 0:
                if tree == workdir:
                    return None
                continue
            for rel in filter(None, listing.stdout.split("\0")):
                try:
                    m = (base / rel).stat().st_mtime
                except OSError:
                    continue  # deleted in the working tree
                newest = m if newest is None or m > newest else newest
        return newest

    def landed(self, unit: dict) -> tuple:
        """Has the clone code a bridged unit runs reached the shared checkout?"""
        if not self.clone or not _under(unit["workdir"], self.clone):
            return False, f"WorkingDirectory {unit['workdir'] or '(none)'} is not under the clone {self.clone}"
        sub = str(Path(unit["workdir"]).relative_to(self.clone))
        head = self._run(["git", "-C", self.clone, "rev-parse", "HEAD"])
        if head.returncode != 0:
            return False, "clone HEAD unreadable"
        anc = self._run(["git", "-C", self.shared, "merge-base", "--is-ancestor", head.stdout.strip(), "HEAD"])
        if anc.returncode == 0:
            return True, f"clone HEAD {head.stdout.strip()[:7]} is in the shared checkout"
        a = self._run(["git", "-C", self.clone, "rev-parse", f"HEAD:{sub}"])
        b = self._run(["git", "-C", self.shared, "rev-parse", f"HEAD:{sub}"])
        if a.returncode == 0 and b.returncode == 0 and a.stdout.strip() == b.stdout.strip():
            return True, f"{sub} is identical in the clone and the shared checkout"
        return False, f"clone HEAD {head.stdout.strip()[:7]} is not in the shared checkout and {sub} differs"

    def restart(self, name: str) -> tuple:
        r = self._run(["systemctl", "--user", "restart", name])
        if r.returncode != 0:
            return False, (r.stderr or r.stdout).strip()
        # restart returns 0 for a Type=simple unit that crashes right after it starts: let it settle,
        # then require `active` (a crash loop reads activating/failed).
        time.sleep(self.SETTLE_S)
        waited, state = self.SETTLE_S, ""
        while True:
            state = self._run(["systemctl", "--user", "is-active", name]).stdout.strip()
            if state == "active":
                return True, ""
            if waited >= self.GIVE_UP_S:
                return False, f"restart accepted but the unit reads {state or 'unknown'!r} after {int(waited)}s"
            time.sleep(1.0)
            waited += 1.0

    def daemon_reload(self) -> tuple:
        r = self._run(["systemctl", "--user", "daemon-reload"])
        return r.returncode == 0, (r.stderr or r.stdout).strip()

    def remove_dropin(self, path: str) -> None:
        p = Path(path)
        p.unlink()
        try:
            p.parent.rmdir()  # the .d directory, once nothing else is in it
        except OSError:
            pass


def gather(system) -> tuple:
    units = system.units()
    landed = {u["name"]: system.landed(u) for u in units
              if any(os.path.basename(d) == BRIDGE for d in u.get("dropins") or [])}
    return units, landed


def apply(steps: list, system) -> list:
    """Run the plan. Returns [(unit, action, outcome line, ok)]."""
    results, reloaded = [], False
    for s in steps:
        name, act = s["unit"], s["action"]
        if act == "restart" and s.get("reload") and not reloaded:
            # The unit file changed on disk (a landed unit, e.g. a new TimeoutStopSec): restart onto it.
            ok, msg = system.daemon_reload()
            if not ok:
                results.append((name, act, f"daemon-reload before the restart FAILED: {msg}", False))
                continue
            reloaded = True
        if act == "retire-bridge":
            try:
                system.remove_dropin(s["dropin"])
            except OSError as exc:
                results.append((name, act, f"could not remove {s['dropin']}: {exc}", False))
                continue
            ok, msg = system.daemon_reload()
            reloaded = reloaded or ok
            if not ok:
                results.append((name, act, f"drop-in removed, daemon-reload failed: {msg}", False))
            elif s["restart"]:
                ok, msg = system.restart(name)
                results.append((name, act, "drop-in removed, reloaded, restarted" if ok
                                else f"drop-in removed, restart FAILED: {msg}", ok))
            else:
                results.append((name, act, "drop-in removed, reloaded (not started)", True))
        elif act == "restart":
            ok, msg = system.restart(name)
            results.append((name, act, "restarted" if ok else f"restart FAILED: {msg}", ok))
        else:
            results.append((name, act, "no change", True))
    return results


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="do it (default: print the plan only)")
    ap.add_argument("--shared", default=DEFAULT_SHARED, help=f"shared checkout (default {DEFAULT_SHARED})")
    ap.add_argument("--clone", default=DEFAULT_CLONE, help=f"loop clone (default {DEFAULT_CLONE})")
    args = ap.parse_args(argv)
    shared = str(Path(args.shared).expanduser().resolve())
    clone = str(Path(args.clone).expanduser().resolve())
    system = System(shared, clone)
    try:
        units, landed = gather(system)
    except SystemdError as exc:
        print(f"cannot query systemd --user: {exc}", file=sys.stderr)
        return 2
    steps = plan(units, {"shared": shared, "clone": clone, "landed": landed})
    for line in (*watch_warnings(units, shared), *drift_warnings(units, shared, str(Path.home()))):
        print(line)  # advisory (DW-23 a missing WATCH row, DW-52 unit text drift), never a failure
    if not steps:
        print("no --user unit runs code from the shared checkout or the clone")
        return 0
    if not args.apply:
        for s in steps:
            print(f"{s['unit']}: {s['action']} -- {s['reason']} (dry run)")
        return 0
    failed = False
    for name, act, outcome, ok in apply(steps, system):
        reason = next(s["reason"] for s in steps if s["unit"] == name)
        print(f"{name}: {act} -- {outcome} ({reason})")
        failed = failed or not ok
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
