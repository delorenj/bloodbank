#!/usr/bin/env python3
"""Run the live probes of the atom contracts in contracts/atoms/ (format and rules: contracts/atoms/README.md).

  python3 ops/live/atom-probe.py                    # every contract
  python3 ops/live/atom-probe.py artifact.write     # one atom
  python3 ops/live/atom-probe.py --check            # shape and Atlas links only, nothing is run

A probe's `run` prints one JSON observation of the live box; every jq expression in `expect` must be true of it.
Exit 0: all held. Exit 1: a contract, its Atlas link or its probe did not hold, one FAIL line for each reason.
Needs jq and Python 3.11+. Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CONTRACTS = REPO / "contracts" / "atoms"
OWNER = "bloodbank"
FILE_RE = re.compile(r"^(?P<name>[a-z]+(?:\.[a-z]+)+)\.v(?P<major>[1-9][0-9]*)\.toml$")
PROBE_TIMEOUT_S = 900


def shape_errors(path: Path, doc: dict) -> list[str]:
    named = FILE_RE.match(path.name)
    if not named:
        return ["the file is not named <atom>.v<major>.toml"]
    atom, errors = doc.get("atom", {}), []
    if atom.get("name") != named["name"] or atom.get("major") != int(named["major"]):
        errors.append("atom.name and atom.major do not match the file name")
    if not isinstance(atom.get("minor"), int):
        errors.append("atom.minor is missing")
    if atom.get("owner") != OWNER:
        errors.append(f"atom.owner is not {OWNER}: a contract lives in its owner's repo")
    errors += [f"atom.{key} is missing" for key in ("component", "summary", "interface", "returns") if not atom.get(key)]
    probes = doc.get("probe") or []
    if not probes:
        errors.append("there is no [[probe]]")
    for i, probe in enumerate(probes):
        errors += [f"probe {i + 1} has no {key}" for key in ("name", "run", "expect") if not probe.get(key)]
    return errors


def atlas_dir(start: Path = REPO) -> Path | None:
    """33god-platform/components of the 33GOD checkout this repo (or its worktree) sits in."""
    found = (p / "33god-platform" / "components" for p in start.parents)
    return next((d for d in found if d.is_dir()), None)


def atlas_errors(path: Path, atom: dict, components: Path | None) -> list[str]:
    """The component's Atlas record must name this file under `contracts:`."""
    if components is None:
        return ["no 33GOD checkout above this repo, so the Atlas link cannot be checked"]
    record = components / f"{atom['component']}.yaml"
    if not record.is_file():
        return [f"there is no Atlas record {record.name}"]
    want, section, linked = f"{OWNER}/contracts/atoms/{path.name}", "", None
    for line in record.read_text(encoding="utf-8").splitlines():
        if line and not line[0].isspace() and not line.startswith("#"):
            section = line.split(":", 1)[0]
        elif section == "contracts" and line.strip().startswith(f"{atom['name']}:"):
            linked = line.split(":", 1)[1].strip().strip("'\"")
    return [] if linked == want else [f"Atlas record {record.name} links {atom['name']} to {linked}, not {want}"]


def holds(expression: str, observed: object) -> str | None:
    """None when the jq expression is true of the observation, else why it is not."""
    proc = subprocess.run(["jq", "-e", expression], input=json.dumps(observed), capture_output=True, text=True, timeout=30)
    if proc.returncode == 0 and proc.stdout.strip() == "true":
        return None
    return proc.stderr.strip() or f"answered {proc.stdout.strip() or 'nothing'}"


def judge(probe: dict, observed: object) -> list[str]:
    return [f"{e}  ({why})" for e in probe["expect"] if (why := holds(e, observed))]


def observe(probe: dict) -> tuple[object, str | None]:
    try:
        proc = subprocess.run(probe["run"], cwd=REPO, capture_output=True, text=True, timeout=PROBE_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"the probe could not run: {type(exc).__name__}"
    if proc.returncode != 0:
        return None, f"the probe stopped with exit {proc.returncode}: {proc.stderr.strip()[-600:]}"
    try:
        return json.loads(proc.stdout), None
    except ValueError:
        return None, "the probe did not print JSON"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("atoms", nargs="*", help="atom names, default all")
    parser.add_argument("--check", action="store_true", help="check shape and Atlas links, run nothing")
    parser.add_argument("--show", action="store_true", help="print each observation")
    args = parser.parse_args(argv)
    contracts = {p: tomllib.loads(p.read_text(encoding="utf-8")) for p in sorted(CONTRACTS.glob("*.toml"))}
    unknown = set(args.atoms) - {d.get("atom", {}).get("name") for d in contracts.values()}
    if unknown or not contracts:
        print(f"FAIL no contract for {', '.join(sorted(unknown)) or 'any atom'} in {CONTRACTS}")
        return 1
    failed = False
    for path, doc in contracts.items():
        if args.atoms and doc["atom"]["name"] not in args.atoms:
            continue
        errors = shape_errors(path, doc)
        if not errors:
            errors = atlas_errors(path, doc["atom"], atlas_dir())
            for probe in [] if args.check else doc["probe"]:
                observed, stopped = observe(probe)
                if args.show and not stopped:
                    print(json.dumps(observed, indent=2))
                errors += [f"{probe['name']}: {e}" for e in ([stopped] if stopped else judge(probe, observed))]
        failed = failed or bool(errors)
        print("\n".join(f"FAIL {path.name}: {e}" for e in errors) or f"ok   {path.name}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
