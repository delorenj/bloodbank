#!/usr/bin/env python3
"""Scripted live gate: flips an Atlas record to `live` once a measured zero streak has soaked.

Generic on purpose (belsky-doctrine): a gate is one JSON file under ops/live/live-gates/, so the next
Atlas component whose `live` status hangs on a measured streak adds a file, not code. A daily Candybar
(`artifact-live-gate`) runs it; nothing here is for a human to run by hand to "make it live".

  python3 live-gate.py --gate ops/live/live-gates/artifact-service.json [--apply] [--no-git]

Gate file fields:
  id, initiative            names (the commit message, the initiative status line)
  streak_state              the zero-streak state written by artifact-parity.py (`~` allowed)
  min_days                  streak length that opens the gate
  max_state_age_hours       the state's `last_full_run` must be this fresh, else the gate is blind
  marker                    e.g. `live-gate:I-16`: every `<marker> begin` .. `<marker> end` line block is deleted
  atlas_record              the component yaml whose top-level `status:` becomes `live`
  initiatives, initiative_heading   the doc and the heading line (prefix) that gets the `complete` status
  marker_files              every file the marker blocks are removed from (the atlas record is always included)
  required_legs             optional: legs that must be present in the state (a missing or malformed one blocks)
  complete_note             optional: the clause naming what the gate removed, in the initiative status line
  runner                    optional: the candybar's name, in the commit body (default artifact-live-gate)

Exit codes: 2 the state is missing, unreadable or stale (a blind gate never opens, and the Candybar pages);
0 not met (JSON summary with the streak and what blocks it), or met (the plan without --apply, the applied
steps with it; a rerun after the flip is a no-op, except that files left uncommitted or commits left unpushed
by an earlier partial failure are landed: "landed pending"); 1 an apply step failed or the gate file is bad.

Apply steps, each idempotent: (1) delete the marker blocks, (2) set the Atlas status to `live` and add one
header comment (verified with yaml.safe_load), (3) insert the `complete` status line under the initiative
heading, (4) per touched repo: add, commit, push (pull --rebase --autostash on a rejected push), then the
same for the gitlink in every superproject. --no-git stops after step 3.

`git commit -- <path>` commits a whole file, so the gate never edits or lands a file that carries a hunk
it did not write: a target that is dirty before the edit, or dirty on a rerun with content other than the
sha256 the gate journaled when it wrote it (`<state dir>/live-gate-<id>.written.json`), exits 1 and names the
path. Another agent's half written change to initiatives.md or the Atlas record is never committed under the
gate's message.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path


class GateError(RuntimeError):
    """An apply step failed (exit 1)."""


class StateError(RuntimeError):
    """The streak state cannot be trusted (exit 2)."""


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_ts(value) -> dt.datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc)


def expand(path: str) -> Path:
    return Path(path).expanduser()


# ----------------------------------------------------------------------------- the measurement

REQUIRED = ("id", "initiative", "streak_state", "min_days", "max_state_age_hours", "marker", "atlas_record",
            "initiatives", "initiative_heading", "marker_files")


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load_gate(path: Path) -> dict:
    try:
        gate = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise GateError(f"gate file {path} unreadable: {exc}") from exc
    if not isinstance(gate, dict):
        raise GateError(f"gate file {path} is not an object")
    missing = [k for k in REQUIRED if k not in gate]
    if missing:
        raise GateError(f"gate file {path} lacks {', '.join(missing)}")
    for key in ("min_days", "max_state_age_hours"):
        if not _number(gate[key]):
            raise GateError(f"gate file {path}: {key} must be a number, not {gate[key]!r}")
    if not isinstance(gate["marker_files"], list) or not all(isinstance(f, str) for f in gate["marker_files"]):
        raise GateError(f"gate file {path}: marker_files must be a list of paths")
    legs = gate.get("required_legs")
    if legs is not None and (not isinstance(legs, list) or not all(isinstance(x, str) for x in legs)):
        raise GateError(f"gate file {path}: required_legs must be a list of leg names")
    return gate


def read_state(gate: dict, now: dt.datetime) -> dict:
    path = expand(gate["streak_state"])
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise StateError(f"streak state {path} missing or unreadable: {exc}") from exc
    if not isinstance(state, dict):
        raise StateError(f"streak state {path} is not an object")
    last = parse_ts(state.get("last_full_run"))
    if last is None:
        raise StateError(f"streak state {path} has no last_full_run")
    age_h = (now - last).total_seconds() / 3600
    if age_h > float(gate["max_state_age_hours"]):
        raise StateError(f"streak state is {age_h:.1f}h old (last_full_run {state['last_full_run']}), "
                         f"limit {gate['max_state_age_hours']}h")
    return state


def evaluate(gate: dict, state: dict, now: dt.datetime) -> dict:
    """{met, streak_days, blocking:[{leg, days[, reason]}]}: met when the overall streak and every leg reach
    min_days. A `required_legs` entry absent from the state ("missing") or any leg entry that is not an object
    ("malformed") blocks."""
    min_days = float(gate["min_days"])

    def days(since) -> float:
        start = parse_ts(since)
        return 0.0 if start is None else max(0.0, (now - start).total_seconds() / 86400)

    overall = days(state.get("zero_since"))
    legs = state.get("legs") if isinstance(state.get("legs"), dict) else {}
    blocking = []
    for name in gate.get("required_legs") or []:
        if name not in legs:
            blocking.append({"leg": name, "days": 0.0, "reason": "missing"})
    for name, ent in sorted(legs.items()):
        if not isinstance(ent, dict):
            blocking.append({"leg": name, "days": 0.0, "reason": "malformed"})
        elif days(ent.get("zero_since")) < min_days:
            blocking.append({"leg": name, "days": round(days(ent.get("zero_since")), 2)})
    blocking.sort(key=lambda b: b["leg"])
    met = bool(legs) and overall >= min_days and not blocking
    return {"gate": gate["id"], "met": met, "streak_days": round(overall, 2), "min_days": min_days,
            "resets": state.get("resets"), "blocking": blocking}


# ----------------------------------------------------------------------------- the edits (pure text)

def _marker_line(line: str, marker: str, word: str) -> bool:
    """Only a line that is nothing but the marker counts: `<!-- M begin -->`, `# M begin` or `M begin`.
    Prose that mentions the marker inline is left alone."""
    return line.strip() in (f"<!-- {marker} {word} -->", f"# {marker} {word}", f"{marker} {word}")


def strip_marker_blocks(text: str, marker: str) -> str:
    """Delete every begin .. end marker line block, marker lines included.

    A begin with no end is an error (it would eat the rest of the file). A block with a blank line on both
    sides leaves one blank line, so the removal never leaves a double gap."""
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        if not _marker_line(lines[i], marker, "begin"):
            out.append(lines[i])
            i += 1
            continue
        j = i + 1
        while j < len(lines) and not _marker_line(lines[j], marker, "end"):
            j += 1
        if j >= len(lines):
            raise GateError(f"'{marker} begin' has no matching '{marker} end'")
        i = j + 1
        if out and out[-1] == "" and i < len(lines) and lines[i] == "":
            i += 1  # blank above and below the block: keep one
    return "\n".join(out + lines[i:])


def flip_atlas(text: str, gate: dict, days: float, today: str) -> tuple[str, bool]:
    """Set the top-level `status:` to live and add one header comment. (text, changed). Idempotent."""
    status = re.compile(r"^status:[ \t]*(\S.*?)?[ \t]*(#.*)?$", re.M)
    found = status.search(text)
    if not found:
        raise GateError(f"{gate['atlas_record']}: no top-level status: line")
    if (found.group(1) or "").strip().strip("'\"") == "live":
        return text, False
    text = text[:found.start()] + "status: live" + text[found.end():]
    comment = (f"# Flipped to live by the scripted live gate ({gate['id']}) on {today}: "
               f"zero streak {days:.1f} days (needs {gate['min_days']}).")
    return comment + "\n" + text, True


def verify_live(text: str, path) -> None:
    try:
        import yaml
    except ImportError as exc:  # no fallback parser: an unverifiable flip is not written
        raise GateError(f"{path}: PyYAML is not importable, cannot verify the flipped record") from exc
    try:
        status = yaml.safe_load(text).get("status")
    except Exception as exc:
        raise GateError(f"{path}: the flipped record no longer parses: {exc}") from exc
    if status != "live":
        raise GateError(f"{path}: status is {status!r} after the flip, not 'live'")


DEFAULT_COMPLETE_NOTE = 'removed the "under construction" notes from the skills'
DEFAULT_RUNNER = "artifact-live-gate"


def complete_block(gate: dict, days: float, today: str) -> list[str]:
    marker = gate["marker"]
    note = gate.get("complete_note") or DEFAULT_COMPLETE_NOTE
    return [f"<!-- {marker} complete -->",
            f"**Status ({today}, scripted live gate): complete.** The zero-parity soak reached {days:.1f} days "
            f"(gate: {gate['min_days']}) with every leg clean, so the scripted live gate flipped the Atlas record to "
            f"`live`, {note} and closed {gate['initiative']}. "
            f"Nobody flipped it by hand."]


def insert_complete(text: str, gate: dict, days: float, today: str) -> tuple[str, bool]:
    marker_line = f"<!-- {gate['marker']} complete -->"
    if marker_line in text:
        return text, False
    lines = text.split("\n")
    heading = gate["initiative_heading"]
    for i, line in enumerate(lines):
        if line.startswith(heading):
            lines[i + 1:i + 1] = ["", *complete_block(gate, days, today)]
            return "\n".join(lines), True
    raise GateError(f"{gate['initiatives']}: heading {heading!r} not found")


# ----------------------------------------------------------------------------- git

def git(repo: Path, *argv: str, check: bool = True, env: dict | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, text=True,
                          env={**os.environ, **env} if env else None)
    if check and proc.returncode != 0:
        raise GateError(f"git {' '.join(argv[:2])} in {repo} failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    return proc


def repo_of(path: Path) -> Path:
    proc = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if proc.returncode != 0:
        raise GateError(f"{path} is not inside a git repository")
    return Path(proc.stdout.strip())


def branch_of(repo: Path, env: dict | None = None) -> str:
    """The checked-out branch; on a detached HEAD the remote's default branch, else main."""
    proc = git(repo, "symbolic-ref", "--short", "-q", "HEAD", check=False, env=env)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    proc = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False, env=env)
    name = proc.stdout.strip() if proc.returncode == 0 else ""
    return (name[len("origin/"):] if name.startswith("origin/") else name) or "main"


def push(repo: Path, env: dict | None = None) -> None:
    """Push HEAD to its branch; a rejected push fetches and rebases (autostash; works on a detached HEAD) first."""
    ref = f"HEAD:refs/heads/{branch_of(repo, env)}"
    branch = ref.rsplit("/", 1)[1]
    if git(repo, "push", "-q", "origin", ref, check=False, env=env).returncode == 0:
        return
    git(repo, "fetch", "-q", "origin", branch, env=env)
    rebase = git(repo, "rebase", "--autostash", f"origin/{branch}", check=False, env=env)
    if rebase.returncode != 0:  # never leave a shared checkout mid-rebase
        git(repo, "rebase", "--abort", check=False, env=env)
        raise GateError(f"git rebase in {repo} failed (aborted): {(rebase.stderr or rebase.stdout).strip()[:300]}")
    git(repo, "push", "-q", "origin", ref, env=env)


def ahead(repo: Path, env: dict | None = None) -> bool:
    """Commits not on the remote. A missing upstream falls back to origin/<branch>; neither means a push is owed."""
    for rev in ("@{u}", f"origin/{branch_of(repo, env)}"):
        proc = git(repo, "rev-list", "--count", f"{rev}..HEAD", check=False, env=env)
        if proc.returncode == 0:
            return proc.stdout.strip() != "0"
    return True


# A gitlink bump stages no source file, so lefthook has nothing to check, and it cannot stash around a submodule
# that holds untracked work ("Couldn't stash partially staged files"): that failure would stop every bump.
GITLINK_ENV = {"LEFTHOOK": "0"}


def chain(repo: Path, paths: list[str]):
    """(repo, paths, env) for the repo itself, then the gitlink in each superproject up the tree."""
    env = None
    while True:
        yield repo, paths, env
        sup = subprocess.run(["git", "-C", str(repo), "rev-parse", "--show-superproject-working-tree"],
                             capture_output=True, text=True).stdout.strip()
        if not sup:
            return
        sup_repo = Path(sup)
        paths = [str(repo.resolve().relative_to(sup_repo.resolve()))]
        repo, env = sup_repo, GITLINK_ENV


def pending(repo: Path, paths: list[str]) -> list[str]:
    """What an earlier partial failure left: dirty target paths or unpushed commits, per repo in the chain."""
    left = []
    for r, p, env in chain(repo, paths):
        if git(r, "status", "--porcelain", "--ignore-submodules=dirty", "--", *p, env=env).stdout.strip():
            left.append(f"{r}: uncommitted {', '.join(p)}")
        elif ahead(r, env):
            left.append(f"{r}: unpushed commits")
    return left


def land(repo: Path, paths: list[str], message: str, runner: str = DEFAULT_RUNNER) -> dict:
    """add, commit and push exactly `paths` in `repo`; then the same for the gitlink in each superproject.
    A repo with nothing to commit but commits ahead of its remote is pushed too."""
    landed: list[dict] = []
    base = message.split(' (')[0]
    for r, p, env in chain(repo, paths):
        msg = message if env is None else f"{base}: bump {p[0]}"
        git(r, "add", "--", *p, env=env)
        # a submodule with unrelated dirty content but an unchanged gitlink has nothing to commit
        committed = bool(git(r, "status", "--porcelain", "--ignore-submodules=dirty", "--", *p, env=env).stdout.strip())
        if committed:
            git(r, "commit", "-q", "-m", msg, "-m",
                f"Automated by the {runner} candybar (bloodbank/ops/live/live-gate.py).", "--", *p, env=env)
        if committed or ahead(r, env):
            push(r, env)
        landed.append({"repo": str(r), "paths": p, "committed": committed})
    return {"landed": landed}


# ----------------------------------------------------------------------------- the gate

def target_files(gate: dict) -> list[Path]:
    files = [expand(p) for p in gate["marker_files"]]
    for extra in (expand(gate["atlas_record"]), expand(gate["initiatives"])):
        if extra not in files:
            files.append(extra)
    return files


def plan_edits(gate: dict, days: float, today: str) -> dict[Path, str]:
    """{file: new text} for every file the gate would change, nothing written yet."""
    files = target_files(gate)
    atlas, initiatives = expand(gate["atlas_record"]), expand(gate["initiatives"])
    changes: dict[Path, str] = {}
    for path in files:
        try:
            original = path.read_text()
        except OSError as exc:
            raise GateError(f"{path} unreadable: {exc}") from exc
        text = strip_marker_blocks(original, gate["marker"])
        if path == atlas:
            text, _ = flip_atlas(text, gate, days, today)
            verify_live(text, path)
        if path == initiatives:
            text, _ = insert_complete(text, gate, days, today)
        if text != original:
            changes[path] = text
    return changes


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def journal_path(gate: dict) -> Path:
    return expand(gate["streak_state"]).parent / f"live-gate-{gate['id']}.written.json"


def read_journal(gate: dict) -> dict:
    try:
        data = json.loads(journal_path(gate).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_dirty(path: Path) -> bool:
    repo = repo_of(path).resolve()
    rel = str(path.resolve().relative_to(repo))
    return bool(git(repo, "status", "--porcelain", "--ignore-submodules=dirty", "--", rel).stdout.strip())


def refuse_foreign_changes(paths, journal: dict, what: str) -> None:
    """Fail closed: a dirty target is only ours when its content is exactly what the gate journaled."""
    foreign = []
    for path in paths:
        if not is_dirty(path):
            continue
        try:
            mine = journal.get(str(path.resolve())) == _sha(path.read_text())
        except OSError:
            mine = False
        if what == "before the edit" or not mine:
            foreign.append(str(path))
    if foreign:
        raise GateError(f"uncommitted changes the gate did not write {what}: {', '.join(foreign)}; "
                        "commit or stash them, the gate commits whole files")


def git_targets(files) -> dict[Path, list[str]]:
    by_repo: dict[Path, list[str]] = {}
    for path in files:
        repo = repo_of(path).resolve()
        by_repo.setdefault(repo, []).append(str(path.resolve().relative_to(repo)))
    return by_repo


def run(gate: dict, apply: bool, no_git: bool, now: dt.datetime) -> tuple[int, dict]:
    try:
        state = read_state(gate, now)
    except StateError as exc:
        return 2, {"gate": gate["id"], "met": None, "error": str(exc)}
    result = evaluate(gate, state, now)
    if not result["met"]:
        return 0, result
    today = now.date().isoformat()
    message = f"chore(live-gate): {gate['id']} soak complete, {gate['initiative']} live ({result['streak_days']:.1f} days clean)"
    runner = gate.get("runner") or DEFAULT_RUNNER
    try:
        changes = plan_edits(gate, result["streak_days"], today)
        result["plan"] = [str(p) for p in changes]
        if not changes:
            # Already flipped. Files written but not committed, or commits not pushed, by an earlier run that
            # failed half way are still owed to the remotes: land them.
            left = [] if no_git else [x for repo, paths in git_targets(target_files(gate)).items()
                                      for x in pending(repo, paths)]
            if not left:
                result["applied"] = "no-op: already live"
                return 0, result
            result["pending_git"] = left
            if not apply:
                result["applied"] = False
                return 0, result
            refuse_foreign_changes(target_files(gate), read_journal(gate), "on the rerun")
            result["git"] = [land(repo, paths, message, runner) for repo, paths in git_targets(target_files(gate)).items()]
            result["applied"] = "landed pending"
            journal_path(gate).unlink(missing_ok=True)
            return 0, result
        if not apply:
            result["applied"] = False
            return 0, result
        if not no_git:
            refuse_foreign_changes(list(changes), {}, "before the edit")
        journal = {str(p.resolve()): _sha(t) for p, t in changes.items()}
        jp = journal_path(gate)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(journal, indent=1))
        for path, text in changes.items():
            path.write_text(text)
        result["applied"] = True
        if no_git:
            return 0, result
        result["git"] = [land(repo, paths, message, runner) for repo, paths in git_targets(changes).items()]
        jp.unlink(missing_ok=True)
        return 0, result
    except GateError as exc:
        result["error"] = str(exc)
        return 1, result


def main(argv=None, now: dt.datetime | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--gate", type=Path, required=True)
    ap.add_argument("--apply", action="store_true", help="make the edits (default: print the plan when met)")
    ap.add_argument("--no-git", action="store_true", help="edit files only; no add, commit or push")
    a = ap.parse_args(argv)
    try:
        gate = load_gate(a.gate)
    except GateError as exc:
        print(json.dumps({"gate": None, "met": None, "error": str(exc)}, indent=2))
        return 1
    code, result = run(gate, a.apply, a.no_git, now or now_utc())
    print(json.dumps(result, indent=2, default=str))
    return code


if __name__ == "__main__":
    sys.exit(main())
