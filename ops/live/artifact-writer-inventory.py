#!/usr/bin/env python3
"""Inventory of every root or shared-key writer of artifact storage on this machine (story 5.4, AC1).

    python3 ops/live/artifact-writer-inventory.py [--json] [--strict] [--registry PATH] [--home DIR]
                                                  [--crontab-file PATH | --no-crontab]

Story 5.5 may only lock `projects`, `share` and R2 `video` once nobody but the artifact-service still holds
a root or shared credential for them. This is the list that says so, and it is a gate that can be re-run,
not a one-off grep:

  * It scans ~/code, ~/.agents, ~/docker, ~/.config, ~/.local/bin and the user crontab (the registry's
    `roots`) for the registry's `patterns`: a root or root-svcacct mc alias in front of `projects` or
    `share` (`delo/`, `deloroot/`, `delodrive/`), `ARTIFACTS_MC_ALIAS`, the shared R2 item UUID, and
    `R2_VIDEO_SECRET_ACCESS_KEY`. It skips `.git`, `node_modules`, `_bmad-output`, `evidence`, virtualenvs
    and caches, never follows a symlink, and reads text files only.
  * Every file that hits must match a registry entry (ops/live/artifact-writer-inventory.json) by path glob.
    Each entry carries a disposition: migrated, scoped-grant, read-only, service-own-credential,
    or open. A hit no entry covers is `unclassified`.
  * In addition, it checks tracked source in Git repositories discovered under the registry roots, independently
    of credential names. Exceptions are read from ~/code/33GOD/artifacts/docs/exceptions.md; the legacy
    credential registry never grants a direct-write exception. Missing or invalid exceptions fail closed.
    --repo selects the checked worktree and --exceptions selects the authoritative document location.
    Canonical paths are relative to --home/code or begin ~/docker; linked worktrees use their Git common
    directory's repository identity. The selected worktree replaces its primary checkout in the scan.
    Static coverage: Python boto calls, Bucket(...).put_object and subprocess literal mc/aws/curl argument
    arrays with limited literal assignments, concatenations and f-strings; shell mc cp/pipe/mirror, aws s3
    cp/sync/mv or s3api put/copy/multipart, and curl PUT with literal destinations. Recognized valued options
    are skipped before selecting the destination. The scanner does not resolve arbitrary runtime config,
    control flow, wrappers, shell expansions, dynamically generated code, or other languages. Invalid Python,
    binary files, symlinks and untracked files are not inspected. Registry skipped directories are not searched
    for repositories. Unavailable Git repositories are reported as failures. A successful check is not proof
    no dynamic writer exists.
    The document's prose-only "one folder" exception cannot be verified at prefix granularity and is
    conservatively not granted; its owner must make the prefix machine-readable before it can pass.
    Only paths, line numbers, operation names and bucket names are printed, never matched source text.
  * It prints a markdown table, or JSON with --json. Exit 1 when any hit is unclassified or any entry that
    hit is `open`; exit 0 otherwise. A registry entry with no hits is reported `gone` and does not fail.

Globs are matched against the path relative to the home directory (`code/skillex/...`) with fnmatch, so `*`
crosses `/`. The crontab is scanned as the pseudo-path `crontab:<user>`. It prints paths and pattern ids,
never a matched line, so no secret can reach the output.

--strict is the lock gate (story 5.5, AC1: "the inventory is empty"). An entry may carry a `lock_blocker`: what
it still needs before root can leave. With --strict, the run also exits 1 when any entry that has hits has a
non-empty `lock_blocker`, and the report names it. The default mode ignores `lock_blocker`, so it stays a
5.4-style classification check.
"""
from __future__ import annotations

import argparse
import fnmatch
import getpass
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import artifact_direct_writers as direct

HERE = Path(__file__).resolve().parent
DEFAULT_REGISTRY = HERE / "artifact-writer-inventory.json"
DISPOSITIONS = ("migrated", "scoped-grant", "read-only", "service-own-credential", "open")
MAX_FILE_BYTES = 256 * 1024  # a script or config; bigger files are data
FAILING = "open"
WORKERS = max(2, min(8, (os.cpu_count() or 4) // 4))  # never nproc: every agent shares the box


class RegistryError(Exception):
    pass


def load_registry(path: Path) -> dict:
    try:
        reg = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise RegistryError(f"cannot read registry {path}: {exc}") from exc
    for key in ("roots", "skip_dirs", "skip_paths", "scan_extensions", "patterns", "entries"):
        if not isinstance(reg.get(key), list):
            raise RegistryError(f"registry has no list {key!r}")
    ids = set()
    for pat in reg["patterns"]:
        if not pat.get("id") or not pat.get("regex"):
            raise RegistryError(f"pattern without id/regex: {pat}")
        try:
            re.compile(pat["regex"])
        except re.error as exc:
            raise RegistryError(f"pattern {pat['id']}: {exc}") from exc
    for entry in reg["entries"]:
        if entry.get("id") in ids:
            raise RegistryError(f"duplicate entry id {entry.get('id')!r}")
        ids.add(entry.get("id"))
        if entry.get("disposition") not in DISPOSITIONS:
            raise RegistryError(f"entry {entry.get('id')!r}: disposition must be one of {', '.join(DISPOSITIONS)}")
        if not entry.get("globs") or not all(isinstance(g, str) for g in entry["globs"]):
            raise RegistryError(f"entry {entry.get('id')!r}: globs must be a non-empty list of strings")
        if not isinstance(entry.get("lock_blocker", ""), str):
            raise RegistryError(f"entry {entry.get('id')!r}: lock_blocker must be a string")
    return reg


def compile_patterns(reg: dict) -> list[tuple[str, re.Pattern]]:
    return [(p["id"], re.compile(p["regex"])) for p in reg["patterns"]]


_BYTES_RX: dict[str, re.Pattern] = {}


def _as_bytes(rx: re.Pattern) -> re.Pattern:
    if rx.pattern not in _BYTES_RX:
        _BYTES_RX[rx.pattern] = re.compile(rx.pattern.encode("utf-8"), rx.flags & ~re.UNICODE)
    return _BYTES_RX[rx.pattern]


def scan_text(text: str | bytes, patterns: list[tuple[str, re.Pattern]]) -> list[str]:
    """Pattern ids that match anywhere in `text` (ids only: the matched line is never kept). Files are scanned
    as bytes, so no decode is paid for the 99.9% of files that hold nothing."""
    if isinstance(text, bytes):
        return [pid for pid, rx in patterns if _as_bytes(rx).search(text)]
    return [pid for pid, rx in patterns if rx.search(text)]


def is_text(head: bytes) -> bool:
    return b"\x00" not in head


def wanted(name: str, extensions: set[str]) -> bool:
    """A file that can hold a writer: a script or config by extension, or a file with no extension at all
    (`~/.local/bin` tools, Makefile, crontab). Images, objects, logs and docs are never read."""
    ext = os.path.splitext(name)[1].lower()
    return ext in extensions or (ext == "" and "" in extensions) or name.startswith(".env")


def walk_files(root: Path, skip_dirs: set[str], extensions: set[str], skip_paths: frozenset[str] = frozenset()):
    """Regular files under `root`, never following a symlink (dir or file), skipping `skip_dirs` by name and
    `skip_paths` (absolute directory paths: browser profiles and other app data that are never writers)."""
    if root.is_symlink() or not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=lambda _e: None):
        dirnames[:] = [d for d in dirnames
                       if d not in skip_dirs and os.path.join(dirpath, d) not in skip_paths
                       and not os.path.islink(os.path.join(dirpath, d))]
        for name in filenames:
            if not wanted(name, extensions):
                continue
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                yield Path(full)


def scan_tree(home: Path, reg: dict, patterns: list[tuple[str, re.Pattern]]) -> dict[str, list[str]]:
    """{home-relative path: [pattern ids]} for every file under the registry roots that hits."""
    skip = set(reg["skip_dirs"])
    extensions = {e.lower() for e in reg["scan_extensions"]}
    skip_paths = frozenset(str(home / p) for p in reg["skip_paths"])

    def candidates():
        for root in reg["roots"]:
            base = home / root
            if base.is_dir():
                yield from walk_files(base, skip, extensions, skip_paths)
            elif base.is_file() and not base.is_symlink():
                yield base

    def scan_one(path: Path):
        try:
            with open(path, "rb") as fh:
                data = fh.read(MAX_FILE_BYTES + 1)
        except OSError:
            return None
        if len(data) > MAX_FILE_BYTES:
            return None
        if not is_text(data[:8192]):
            return None
        found = scan_text(data, patterns)
        return (os.path.relpath(path, home), found) if found else None

    hits: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:  # reads release the GIL; bounded, never nproc
        for result in pool.map(scan_one, candidates()):
            if result:
                hits[result[0]] = result[1]
    return hits


def read_crontab(path: Path | None) -> str | None:
    if path is not None:
        try:
            return Path(path).read_text()
        except OSError:
            return None
    try:
        out = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


def match_entry(rel: str, entries: list[dict]) -> dict | None:
    for entry in entries:
        if any(fnmatch.fnmatchcase(rel, glob) for glob in entry["globs"]):
            return entry
    return None


def build_report(hits: dict[str, list[str]], reg: dict) -> dict:
    entries = reg["entries"]
    rows = []
    used: dict[str, list[str]] = {e["id"]: [] for e in entries}
    for rel in sorted(hits):
        entry = match_entry(rel, entries)
        rows.append({"path": rel, "patterns": hits[rel],
                     "entry": entry["id"] if entry else None,
                     "disposition": entry["disposition"] if entry else "unclassified"})
        if entry:
            used[entry["id"]].append(rel)
    summary = []
    for entry in entries:
        files = used[entry["id"]]
        summary.append({"entry": entry["id"], "disposition": entry["disposition"],
                        "status": "hit" if files else "gone", "files": len(files),
                        "needs": entry.get("needs", ""), "note": entry.get("note", ""),
                        "lock_blocker": entry.get("lock_blocker", "")})
    unclassified = [r for r in rows if r["disposition"] == "unclassified"]
    open_entries = [s for s in summary if s["disposition"] == FAILING and s["status"] == "hit"]
    blocked = [s for s in summary if s["status"] == "hit" and s["lock_blocker"].strip()]
    return {"ok": not unclassified and not open_entries, "hits": rows, "entries": summary,
            "unclassified": [r["path"] for r in unclassified],
            "open": [s["entry"] for s in open_entries],
            "lock_blockers": [{"entry": s["entry"], "blocker": s["lock_blocker"]} for s in blocked],
            "counts": {"files": len(rows), "unclassified": len(unclassified),
                       "gone": sum(1 for s in summary if s["status"] == "gone")}}


def strict_ok(report: dict) -> bool:
    """The lock gate: classified, nothing open, and no entry that hits still names a `lock_blocker`."""
    return report["ok"] and not report["lock_blockers"]


def render_markdown(report: dict, strict: bool = False) -> str:
    out = ["# Artifact writer inventory", "",
           f"Result: {'PASS' if (strict_ok(report) if strict else report['ok']) and not report.get('direct_writers') else 'FAIL'}"
           f"{' (strict)' if strict else ''}  files with a hit: {report['counts']['files']}  "
           f"unclassified: {report['counts']['unclassified']}  open: {len(report['open'])}  "
           f"lock blockers: {len(report['lock_blockers'])}  "
           f"registry entries gone: {report['counts']['gone']}", "",
           "## Registry entries", "",
           "| entry | disposition | status | files | what it needs for 5.5 |", "|---|---|---|---|---|"]
    for s in report["entries"]:
        out.append(f"| {s['entry']} | {s['disposition']} | {s['status']} | {s['files']} | {s['needs'] or s['note']} |")
    if report["lock_blockers"]:
        out += ["", "## Lock blockers", "", "| entry | blocker |", "|---|---|"]
        out += [f"| {b['entry']} | {b['blocker']} |" for b in report["lock_blockers"]]
    out += ["", "## Files with a hit", "", "| path | patterns | entry | disposition |", "|---|---|---|---|"]
    for r in report["hits"]:
        out.append(f"| {r['path']} | {', '.join(r['patterns'])} | {r['entry'] or '-'} | {r['disposition']} |")
    out += ["", "## Undeclared direct writers", "", "| path | line | operation | bucket |", "|---|---|---|---|"]
    for r in report.get("direct_writers", []):
        out.append(f"| {r['path']} | {r['line']} | {r['operation']} | {r['bucket']} |")
    return "\n".join(out) + "\n"


def run(home: Path, registry: Path, crontab_text: str | None, scan_cron: bool = True) -> dict:
    reg = load_registry(registry)
    patterns = compile_patterns(reg)
    hits = scan_tree(home, reg, patterns)
    if scan_cron and crontab_text:
        found = scan_text(crontab_text, patterns)
        if found:
            hits[f"crontab:{getpass.getuser()}"] = found
    return build_report(hits, reg)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true", help="print JSON instead of a markdown table")
    ap.add_argument("--strict", action="store_true",
                    help="the lock gate: also exit 1 when an entry that hits has a non-empty lock_blocker")
    ap.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    ap.add_argument("--repo", type=Path, default=HERE.parent.parent, help="git worktree to check for direct writers")
    ap.add_argument("--exceptions", type=Path, default=Path.home() / "code/33GOD/artifacts/docs/exceptions.md", help="authoritative artifacts exceptions document")
    ap.add_argument("--home", type=Path, default=Path.home(), help="directory the registry roots are relative to")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--crontab-file", type=Path, help="read the crontab text from a file instead of `crontab -l`")
    group.add_argument("--no-crontab", action="store_true", help="do not scan the crontab")
    args = ap.parse_args(argv)
    try:
        cron = None if args.no_crontab else read_crontab(args.crontab_file)
        report = run(args.home, args.registry, cron, scan_cron=not args.no_crontab)
        report["direct_writers"] = direct.scan(args.repo, args.exceptions, args.home, load_registry(args.registry))
    except (RegistryError, direct.CheckError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    passed = (strict_ok(report) if args.strict else report["ok"]) and not report["direct_writers"]
    if args.json:
        report["strict"] = args.strict
        report["passed"] = passed
    print(json.dumps(report, indent=2) if args.json else render_markdown(report, args.strict), end="\n" if args.json else "")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
