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
    hook-hub imports agent-hooks core), so a landing that touches only a dependency restarts it too, and a
    half-edited dependency holds it as `dirty`;
  * a unit whose subtree in the shared checkout has tracked, uncommitted modifications (another agent's
    work in progress, an autostash) or whose checkout is mid-rebase is left alone (`dirty`): neither a
    restart nor a bridge retire runs onto half-edited code, and that is not a failure;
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
    "hook-hub.service": ("services/agent-hooks/core", "services/agent-hooks/codex_native.py",
                         "services/agent-hooks/cli_paths.py"),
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
              "NeedDaemonReload")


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
