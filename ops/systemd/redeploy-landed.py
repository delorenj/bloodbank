#!/usr/bin/env python3
"""Restart every bloodbank systemd --user unit whose code landed in the shared checkout.

A unit runs ~/code/33GOD/bloodbank (the "shared" checkout). When an epic lands there by pull, nothing
restarts the units, so they keep running the code they started with. This closes that gap for every
bloodbank unit, not for one service:

  * an ACTIVE unit with a tracked file under its WorkingDirectory newer than its ActiveEnterTimestamp is
    restarted;
  * a unit bridged to the loop clone by a `loop-clone.conf` drop-in (the documented way to run an epic
    before it lands) loses that drop-in once the clone's subtree is in the shared checkout (the clone
    HEAD is an ancestor of the shared HEAD, or the subtree tree hashes are equal), and is restarted if it
    was active. A bridge whose subtree has not landed is kept, with the reason printed;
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
import subprocess
import sys
import time
from pathlib import Path

BRIDGE = "loop-clone.conf"
DEFAULT_SHARED = "~/code/33GOD/bloodbank"
DEFAULT_CLONE = "~/code/bloodbank-loop"


def _under(path: str, root: str) -> bool:
    try:
        Path(path).relative_to(root)
        return True
    except ValueError:
        return False


def plan(units: list, repo: dict) -> list:
    """Decide what to do with each unit. Pure.

    unit: {name, active (bool), entered (epoch float | None), workdir, dropins [paths],
           newest (newest mtime of a tracked file under workdir, epoch | None),
           dirty (reason str when the shared checkout is mid-rebase or has tracked modifications under the
                  unit's subtree, else None)}
    repo: {shared, clone, landed: {unit name: (bool, reason)}}  -- `landed` is only read for bridged units
    Returns one {unit, action, reason, dropin?} per unit; action is one of
    restart | retire-bridge | keep-bridge | dirty | current | skip-stopped | skip-foreign."""
    out = []
    for u in units:
        name = u["name"]
        bridge = next((d for d in u.get("dropins") or [] if os.path.basename(d) == BRIDGE), None)
        workdir = u.get("workdir") or ""
        if bridge:
            landed, why = (repo.get("landed") or {}).get(name, (False, "no landing check available"))
            if not landed:
                out.append({"unit": name, "action": "keep-bridge", "reason": f"clone code not landed: {why}"})
            elif u.get("dirty"):
                out.append({"unit": name, "action": "keep-bridge",
                            "reason": f"landed ({why}) but the shared checkout is not settled: {u['dirty']}"})
            else:
                out.append({"unit": name, "action": "retire-bridge", "dropin": bridge, "restart": u["active"],
                            "reason": why if u["active"] else f"{why}; unit is not active, not started"})
            continue
        if not (workdir and _under(workdir, repo["shared"])):
            out.append({"unit": name, "action": "skip-foreign",
                        "reason": f"WorkingDirectory {workdir or '(none)'} is not in the shared checkout"})
            continue
        if not u["active"]:
            out.append({"unit": name, "action": "skip-stopped", "reason": "not active: never started here"})
            continue
        entered, newest = u.get("entered"), u.get("newest")
        if entered is None or newest is None:
            out.append({"unit": name, "action": "current", "reason": "no start time or tracked files to compare"})
        elif newest > entered and u.get("dirty"):
            out.append({"unit": name, "action": "dirty",
                        "reason": f"newer tracked code, but not restarting onto it: {u['dirty']}"})
        elif newest > entered:
            out.append({"unit": name, "action": "restart",
                        "reason": f"tracked code is {int(newest - entered)}s newer than the running process"})
        else:
            out.append({"unit": name, "action": "current", "reason": "running the code on disk"})
    return out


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
        listing = self._run(["systemctl", "--user", "list-unit-files", "bloodbank-*.service", "--no-legend"])
        if listing.returncode != 0 and listing.stderr.strip():  # no match is rc 1 with nothing on stderr
            raise SystemdError(listing.stderr.strip())
        names = sorted({line.split()[0] for line in listing.stdout.splitlines() if line.strip()})
        out = []
        for name in names:
            show = self._run(["systemctl", "--user", "show", name, "--timestamp=unix", "-p",
                              "WorkingDirectory,ActiveState,ActiveEnterTimestamp,DropInPaths"]).stdout
            kv = dict(line.split("=", 1) for line in show.splitlines() if "=" in line)
            ts = kv.get("ActiveEnterTimestamp", "")
            entered = float(ts[1:]) if ts.startswith("@") else None
            workdir = kv.get("WorkingDirectory", "")
            if workdir.startswith("!"):  # systemd marks an optional directory with a leading "!"
                workdir = workdir[1:]
            if workdir:  # --shared/--clone are resolved; a symlinked WorkingDirectory must compare equal
                workdir = str(Path(workdir).resolve())
            out.append({"name": name, "active": kv.get("ActiveState") == "active", "entered": entered,
                        "workdir": workdir, "dropins": kv.get("DropInPaths", "").split(),
                        "newest": self.newest_tracked(workdir), "dirty": self.dirty(workdir)})
        return out

    def dirty(self, workdir: str) -> str | None:
        """Why the shared checkout is not settled for the unit at `workdir`, or None. The shared checkout
        is mid-rebase, or has tracked modifications under the unit's subtree (the same relative path,
        whether the unit runs the shared checkout or the clone through a bridge)."""
        if not workdir:
            return None
        for root in (self.shared, self.clone):
            if root and _under(workdir, root):
                sub = str(Path(workdir).relative_to(root))
                break
        else:
            return None
        for marker in ("rebase-merge", "rebase-apply"):
            r = self._run(["git", "-C", self.shared, "rev-parse", "--git-path", marker])
            if r.returncode == 0:
                path = Path(r.stdout.strip())
                if not path.is_absolute():
                    path = Path(self.shared) / path
                if path.exists():
                    return f"the shared checkout is mid-rebase ({marker})"
        st = self._run(["git", "-C", self.shared, "status", "--porcelain", "--untracked-files=no", "--", sub])
        if st.returncode == 0 and st.stdout.strip():
            return f"{len(st.stdout.splitlines())} tracked file(s) under {sub} modified in the shared checkout"
        return None

    def newest_tracked(self, workdir: str) -> float | None:
        if not workdir or not Path(workdir).is_dir():
            return None
        listing = self._run(["git", "-C", workdir, "ls-files", "-z", "--", "."])
        if listing.returncode != 0:
            return None
        newest = None
        for rel in filter(None, listing.stdout.split("\0")):
            try:
                m = (Path(workdir) / rel).stat().st_mtime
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
    results = []
    for s in steps:
        name, act = s["unit"], s["action"]
        if act == "retire-bridge":
            try:
                system.remove_dropin(s["dropin"])
            except OSError as exc:
                results.append((name, act, f"could not remove {s['dropin']}: {exc}", False))
                continue
            ok, msg = system.daemon_reload()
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
        print("no bloodbank-* units installed")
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
