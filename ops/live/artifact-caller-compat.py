#!/usr/bin/env python3
"""Caller compatibility harness for artifact-service (story 2.4). Reusable by 2.5 and by any later change
to the publish.py receipt: every script that shells `publish.py` runs its REAL parse path against the
receipts the artifact-service path prints, and the per-caller proof table is written down.

    ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-caller-compat.py \\
        [--only atlas.py,waybill] [--live]

How it works. For each state in {published, duplicate, superseded, pending, failed, rejected} the harness installs the artifacts
skill's `receipt_fixture.py` stand-in under a scratch HOME (it runs the real publish.py and replaces only the
bus round trip; `pending` is real: a refused connect to an unreachable bus and a real spool entry under the
scratch HOME) and runs each caller with HOME=<scratch> ARTIFACTS_VIA_SERVICE=1. A caller runs either as a whole
entry point or as the exact block extracted from its CURRENT file by anchors (no parse code is copied here); a
missing anchor is a row error and the harness exits 1. A row is `ok` when the caller reports the URL and
succeeds for published, duplicate, superseded and pending, and takes its own failure path (no URL accepted) for
failed and rejected. Every row also checks the scratch spool: one command for pending, none for the other
states. The real ~/.local/state/artifacts/command-spool is compared before and after and must not change.

Callers (the tenth, starship install.sh, was found by the sweep):
  atlas.py hubs --publish    atlas-drift.sh      factory-forge.sh     waybill publish()    asks.py publish
  holocene reviews.ts        tolt build.mjs      GIB match_two_device  GIB android_novice   starship install.sh

Writes ops/live/evidence/artifact-service-2-4/compat.json and compat.md (the table); exit 1 on any non-ok row.
--only runs a subset, prints the summary and writes no evidence (exit 1 when no caller matches).

--live runs three callers once against the live service with the real HOME and ARTIFACTS_VIA_SERVICE=1:
atlas hubs --publish, the factory-forge publish block on a copy of a past run's showcase, and `waybill publish`
of the last traffic waybill. It records state, command_id, URL and an anonymous GET status per receipt in
live.json, then runs `bus.py --pending`. Run it from a checkout whose artifact-service unit runs the epic 2
code (staged refs need it). Prints states, ids and URLs only: never a credential or a share token.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EVIDENCE = REPO / "ops" / "live" / "evidence" / "artifact-service-2-4"
HOME = Path.home()
SKILL_SCRIPTS = HOME / "code" / "skillex" / "all-skills" / "artifacts" / "scripts"
PLATFORM = HOME / "code" / "33GOD" / "33god-platform"
ATLAS = PLATFORM / "scripts" / "atlas.py"
ATLAS_DRIFT = PLATFORM / "scripts" / "atlas-drift.sh"
FACTORY_FORGE = PLATFORM / "scripts" / "factory-forge.sh"
WAYBILL_DIR = PLATFORM / "waybill"
ASKS_DIR = HOME / "code" / "skillex" / "all-skills" / "asks-ledger" / "scripts"
HOLOCENE_API = HOME / "code" / "33GOD" / "holocene" / "apps" / "api"
TOLT_DESK = HOME / "code" / "tolt" / "tools" / "owner-desk"
GIB_QA = HOME / "code" / "green-in-between" / "native" / "tools" / "qa"
STARSHIP = HOME / ".config" / "zshyzsh" / "starship" / "install.sh"
REAL_SPOOL = HOME / ".local" / "state" / "artifacts"
SUCCESS_STATES = ("published", "duplicate", "superseded", "pending")  # ok:true, exit 0, URL last
FAILURE_STATES = ("failed", "rejected")  # exit 1, no URL on stdout
STATES = SUCCESS_STATES + FAILURE_STATES
PUBLIC = "https://s3.delo.sh"
NODE = shutil.which("node") or "node"
BASH = shutil.which("bash") or "bash"

sys.path.insert(0, str(SKILL_SCRIPTS))
import receipt_fixture  # noqa: E402


class AnchorError(Exception):
    """A caller file no longer contains the line the harness extracts by."""


# ---------------------------------------------------------------- plumbing

def base_env(home: Path, **extra) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("XDG_STATE_HOME", "ARTIFACTS_COMMAND_SPOOL", "ARTIFACTS_BUS_SPOOL", "ARTIFACTS_BUS",
                        "WAYBILL_PUBLISH_SCRIPT", "HOLOCENE_PUBLISH_PY")}
    env.update(HOME=str(home), ARTIFACTS_VIA_SERVICE="1", PYTHONDONTWRITEBYTECODE="1")
    env.update(extra)
    return env


def run(argv, env, cwd=None, timeout=300, input=None):
    return subprocess.run([str(a) for a in argv], capture_output=True, text=True, env=env,
                          cwd=str(cwd) if cwd else None, timeout=timeout, input=input,
                          stdin=None if input is not None else subprocess.DEVNULL)


def last_line(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def tail(text: str, n: int = 240) -> str:
    return (text or "").strip()[-n:].replace("\n", " | ")


def extract(path: Path, start: str, end: str, *, end_before: bool = False, end_from_start: bool = False) -> str:
    """The lines of `path` from the first one containing `start` through the first later one containing `end`
    (or up to, not including, it with end_before). A missing anchor raises AnchorError."""
    lines = path.read_text(encoding="utf-8").splitlines()
    first = next((i for i, ln in enumerate(lines) if start in ln), None)
    if first is None:
        raise AnchorError(f"anchor not found: {start!r} in {path.name}")
    last = next((i for i in range(first if end_from_start else first + 1, len(lines)) if end in lines[i]), None)
    if last is None:
        raise AnchorError(f"anchor not found: {end!r} after {start!r} in {path.name}")
    return "\n".join(lines[first:last] if end_before else lines[first:last + 1])


def spool_count(home: Path) -> int:
    d = home / ".local" / "state" / "artifacts" / "command-spool"
    return len([p for p in d.glob("*.json")]) if d.is_dir() else 0


def real_spool_snapshot() -> list:
    """The real command spool, where a stand-in leak would land (the event bus-spool is left out: any legacy
    publish by another agent touches it)."""
    out = []
    spool = REAL_SPOOL / "command-spool"
    if spool.is_dir():
        for p in sorted(spool.rglob("*")):
            try:
                st = p.stat()
            except OSError:
                continue
            out.append((str(p.relative_to(spool)), st.st_size, st.st_mtime_ns))
    return out


class Ctx:
    """One probe run: a scratch HOME holding the stand-in for `state`, and a scratch work dir."""

    def __init__(self, root: Path, state: str, label: str):
        self.state = state
        self.home = root / f"home-{label}-{state}"
        self.work = root / f"work-{label}-{state}"
        self.home.mkdir(parents=True)
        self.work.mkdir(parents=True)
        self.standin = receipt_fixture.install(self.home, state)
        self.env = base_env(self.home)

    def page_dir(self, name: str = "page") -> Path:
        d = self.work / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "index.html").write_text("<!doctype html><meta charset=utf-8><title>compat</title><p>compat</p>\n",
                                      encoding="utf-8")
        return d


def verdict(ctx: Ctx, got_url: bool, failed: bool, detail: str, url: str = ""):
    """published/duplicate/superseded/pending: the URL came back and the caller succeeded. failed/rejected: the
    caller took its failure path and accepted no URL."""
    if ctx.state in SUCCESS_STATES:
        ok = got_url and not failed
        return ok, ("" if ok else "caller did not succeed with the URL: ") + detail, url
    ok = failed and not got_url
    return ok, ("" if ok else f"caller did NOT fail on a {ctx.state} receipt: ") + detail, url


# ---------------------------------------------------------------- probes (one per caller)

_skillex_envelope: dict = {}


def skillex_envelope(root: Path) -> Path:
    """One real `skillex graph --json --context catalog` envelope for atlas to join (captured once per run)."""
    if "path" not in _skillex_envelope:
        out = run(["skillex", "graph", "--json", "--context", "catalog"], dict(os.environ), timeout=120)
        try:
            json.loads(out.stdout)
        except ValueError as exc:
            raise RuntimeError(f"skillex graph gave no JSON: {tail(out.stderr)}") from exc
        p = root / "skillex-graph.json"
        p.write_text(out.stdout, encoding="utf-8")
        _skillex_envelope["path"] = p
    return _skillex_envelope["path"]


def fake_skillex(root: Path) -> Path:
    p = root / "fake-skillex"
    p.write_text(f"#!/bin/sh\ncat {skillex_envelope(root)}\n", encoding="utf-8")
    p.chmod(0o755)
    return p


def probe_atlas(ctx: Ctx, root: Path):
    out = ctx.work / "hubs"
    proc = run([sys.executable, ATLAS, "hubs", "--publish", "--out", out, "--skillex", fake_skillex(root)],
               ctx.env, cwd=PLATFORM)
    url = last_line(proc.stdout)
    got = url.startswith(PUBLIC + "/projects/33god/") and url.endswith("/atlas-hubs/index.html")
    return verdict(ctx, got, proc.returncode != 0, f"exit {proc.returncode}, last line {url[:90]!r}"
                   + ("" if proc.returncode == 0 else f", stderr {tail(proc.stderr)}"), url if got else "")


def probe_atlas_drift(ctx: Ctx, root: Path):
    block = extract(ATLAS_DRIFT, 'URL="$(python3', "esac")
    set_line = extract(ATLAS_DRIFT, "set -uo pipefail", "set -uo pipefail", end_from_start=True)
    out = ctx.work / "drift"
    out.mkdir()
    (out / "atlas-drift.md").write_text("# Atlas drift: 0 finding(s)\n", encoding="utf-8")
    script = f'{set_line}\nOUT={shlex.quote(str(out))}\n{block}\nprintf "RESULT_URL=[%s]\\n" "$URL"\n'
    proc = run([BASH, "-c", script], ctx.env)
    m = re.search(r"^RESULT_URL=\[(.*)\]$", proc.stdout, re.M)
    url = m.group(1) if m else ""
    got = url.startswith(PUBLIC + "/projects/33god/") and url.endswith("/atlas-drift/atlas-drift.md")
    says_failed = "atlas-drift: publish failed" in proc.stderr
    return verdict(ctx, got, says_failed or not m, f"URL={url[:90]!r}" + (f", stderr {tail(proc.stderr)}" if proc.stderr else ""),
                   url if got else "")


STUB_FORGE = """\
import pathlib, shutil, sys
a = sys.argv[1:]
assert a[0] == "showcase", a
out = pathlib.Path(a[a.index("--out") + 1])
src = pathlib.Path(sys.argv[0]).with_name("showcase-src")
if src.is_dir():
    shutil.copytree(src, out, dirs_exist_ok=True)
else:
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text("<!doctype html><title>showcase</title><p>showcase</p>\\n")
"""


def forge_block(run_dir: Path, forge: Path, forge_id: str, publish_script: Path, env: dict):
    block = extract(FACTORY_FORGE, 'SHOWCASE_URL=""', "ledger shipped", end_before=True)
    script = textwrap.dedent(f"""\
        set -uo pipefail
        PUBLISH_PAGE=1; NOTE=""; PY={shlex.quote(sys.executable)}; FORGE={shlex.quote(str(forge))}
        RUN={shlex.quote(str(run_dir))}; ID={shlex.quote(forge_id)}
        PUBLISH={shlex.quote(str(publish_script))}; TOKENS_JSON='{{}}'; COMMIT=abc1234
        {block}
        printf 'RESULT_URL=[%s]\\nRESULT_NOTE=[%s]\\n' "$SHOWCASE_URL" "$NOTE"
        """)
    return run([BASH, "-c", script], env)


def probe_factory_forge(ctx: Ctx, root: Path):
    run_dir = ctx.work / "run"
    run_dir.mkdir()
    forge = ctx.work / "forge_stub.py"
    forge.write_text(STUB_FORGE, encoding="utf-8")
    proc = forge_block(run_dir, forge, "compat-asset", ctx.standin, ctx.env)
    m = re.search(r"^RESULT_URL=\[(.*)\]$", proc.stdout, re.M)
    n = re.search(r"^RESULT_NOTE=\[(.*)\]$", proc.stdout, re.M)
    url, note = (m.group(1) if m else ""), (n.group(1) if n else "")
    got = url.startswith(PUBLIC + "/projects/33god/") and url.endswith("/factory-forge-compat-asset/index.html")
    says_failed = "showcase not published" in note
    return verdict(ctx, got, says_failed or not m, f"SHOWCASE_URL={url[:90]!r}" + (f", note {note[:120]!r}" if note else ""),
                   url if got else "")


WAYBILL_PROBE = """\
import json, sys
sys.path.insert(0, {wb_dir!r})
from waybill import publish as pub
try:
    r = pub.publish({file!r}, project="33god", name="compat-waybill")
    print(json.dumps({{"ok": True, "json_url": r["json_url"], "state": r["receipt"].get("state")}}))
except Exception as exc:
    print(json.dumps({{"ok": False, "error": type(exc).__name__ + ": " + str(exc)}}))
"""


def probe_waybill(ctx: Ctx, root: Path):
    f = ctx.work / "compat.waybill.json"
    f.write_text(json.dumps({"format": "33god.waybill", "version": 1, "id": "wb_COMPAT",
                             "recorder": {"profile": "public", "mode": "capture"}}), encoding="utf-8")
    env = {**ctx.env, "WAYBILL_PUBLISH_SCRIPT": str(ctx.standin)}
    proc = run([sys.executable, "-c", WAYBILL_PROBE.format(wb_dir=str(WAYBILL_DIR), file=str(f))], env, cwd=WAYBILL_DIR)
    try:
        res = json.loads(last_line(proc.stdout))
    except ValueError:
        return False, f"probe printed no JSON: {tail(proc.stdout + proc.stderr)}", ""
    url = res.get("json_url", "")
    got = res.get("ok") is True and url.startswith(PUBLIC + "/projects/33god/") and url.endswith("wb_COMPAT.waybill.json")
    return verdict(ctx, got, not res.get("ok"), res.get("error") or f"json_url={url[:90]!r} state={res.get('state')}",
                   url if got else "")


def probe_asks(ctx: Ctx, root: Path):
    led = ctx.work / "ledger.json"
    gen = run([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ASKS_DIR)!r}); import test_asks; "
              f"from pathlib import Path; print(test_asks.ledger(Path({str(ctx.work)!r})))"], ctx.env)
    if gen.returncode != 0:
        return False, f"could not build the ledger fixture: {tail(gen.stderr)}", ""
    led = Path(last_line(gen.stdout))
    proc = run([sys.executable, ASKS_DIR / "asks.py", "publish", led], ctx.env, cwd=ASKS_DIR)
    url = last_line(proc.stdout)
    saved = json.loads(led.read_text(encoding="utf-8")).get("publish", {}).get("url")
    got = url.startswith(PUBLIC + "/projects/p/2026-01-01/t/") and saved == url
    return verdict(ctx, got, proc.returncode != 0, f"exit {proc.returncode}, url {url[:90]!r}, saved {str(saved)[:60]!r}"
                   + ("" if proc.returncode == 0 else f", stderr {tail(proc.stderr)}"), url if got else "")


HOLOCENE_PROBE = """\
import {{ defaultPublisher }} from {mod!r};
try {{
  const url = await defaultPublisher({dir!r}, "bloodbank", "compat-review", "index.html");
  console.log(JSON.stringify({{ ok: true, url }}));
}} catch (e) {{
  console.log(JSON.stringify({{ ok: false, error: String(e && e.message || e).slice(0, 300) }}));
}}
"""


def probe_holocene(ctx: Ctx, root: Path):
    page = ctx.page_dir()
    script = ctx.work / "probe.mjs"
    script.write_text(HOLOCENE_PROBE.format(mod=(HOLOCENE_API / "src" / "reviews.ts").as_uri(), dir=str(page)),
                      encoding="utf-8")
    env = {**ctx.env, "HOLOCENE_PUBLISH_PY": str(ctx.standin)}
    proc = run([NODE, "--import", "tsx", script], env, cwd=HOLOCENE_API, timeout=180)
    try:
        res = json.loads(last_line(proc.stdout))
    except ValueError:
        return False, f"probe printed no JSON: {tail(proc.stdout + proc.stderr)}", ""
    url = res.get("url", "")
    got = res.get("ok") is True and url.startswith(PUBLIC + "/projects/bloodbank/") and url.endswith("/compat-review/index.html")
    return verdict(ctx, got, not res.get("ok"), res.get("error") or f"url={url[:90]!r}", url if got else "")


def fake_px(root: Path) -> Path:
    d = root / "fakebin"
    d.mkdir(exist_ok=True)
    px = d / "px"
    px.write_text('#!/bin/sh\necho \'{"issues": []}\'\n', encoding="utf-8")
    px.chmod(0o755)
    return d


def probe_tolt(ctx: Ctx, root: Path):
    for name in ("build.mjs", "classify.mjs"):  # keeps the real files; ROOT (two levels up) becomes the scratch dir
        src = TOLT_DESK / name
        if not src.is_file():
            raise AnchorError(f"anchor not found: {src}")
    desk = ctx.work / "tools" / "owner-desk"
    desk.mkdir(parents=True)
    for name in ("build.mjs", "classify.mjs"):
        shutil.copy(TOLT_DESK / name, desk / name)
    env = {**ctx.env, "PATH": f"{fake_px(root)}:{ctx.env.get('PATH', '')}"}
    proc = run([NODE, desk / "build.mjs"], env, cwd=ctx.work, timeout=180)
    url = last_line(proc.stdout)
    got = url.startswith(PUBLIC + "/projects/tolt/2026-11-19/jarad-desk/")
    return verdict(ctx, got, proc.returncode != 0, f"exit {proc.returncode}, last stdout line {url[:90]!r}"
                   + ("" if proc.returncode == 0 else f", stderr {tail(proc.stderr)}"), url if got else "")


GIB_PROBE = """\
import json, sys, types
sys.path.insert(0, {qa!r})
import android_novice
import match_two_device
ctx = types.SimpleNamespace(runner=android_novice.subprocess_runner)
try:
    if {which!r} == "match":
        url = match_two_device.default_publish(ctx, "compat-run")({dir!r})
    else:
        url = android_novice.real_publish(ctx, {dir!r}, "compat-run")
    print(json.dumps({{"ok": True, "url": url}}))
except BaseException as exc:
    print(json.dumps({{"ok": False, "error": type(exc).__name__ + ": " + str(exc)[:300]}}))
"""


def gib(which: str):
    def probe(ctx: Ctx, root: Path):
        page = ctx.page_dir()
        proc = run([sys.executable, "-c", GIB_PROBE.format(qa=str(GIB_QA), which=which, dir=str(page))], ctx.env,
                   cwd=GIB_QA, timeout=180)
        try:
            res = json.loads(last_line(proc.stdout))
        except ValueError:
            return False, f"probe printed no JSON: {tail(proc.stdout + proc.stderr)}", ""
        url = res.get("url", "")
        got = res.get("ok") is True and url.startswith(PUBLIC + "/projects/green-in-between/")
        return verdict(ctx, got, not res.get("ok"), res.get("error") or f"url={url[:90]!r}", url if got else "")
    return probe


def probe_starship(ctx: Ctx, root: Path):
    head = extract(STARSHIP, "set -eu", "set -eu", end_from_start=True)
    cmd = extract(STARSHIP, 'publish.py" "$d/install.sh"', "--share-token")
    token = re.search(r'^SHARE_TOKEN="([0-9a-f]+)"', STARSHIP.read_text(encoding="utf-8"), re.M)
    name = re.search(r'^PUBLISH_NAME="([^"]+)"', STARSHIP.read_text(encoding="utf-8"), re.M)
    if not token or not name:
        raise AnchorError("anchor not found: SHARE_TOKEN/PUBLISH_NAME in install.sh")
    d = ctx.work / "build"
    d.mkdir()
    (d / "install.sh").write_text("#!/bin/sh\necho installed\n", encoding="utf-8")
    cmd = cmd.replace("python3 ", f"{shlex.quote(sys.executable)} ", 1)
    script = (f'{head}\nd={shlex.quote(str(d))}\nSHARE_TOKEN={shlex.quote(token.group(1))}\nPUBLISH_NAME={shlex.quote(name.group(1))}\n{cmd}\n'
              f'echo REACHED_AFTER_PUBLISH\n')
    proc = run([BASH, "-c", script], ctx.env)
    reached = "REACHED_AFTER_PUBLISH" in proc.stdout
    url = last_line(proc.stdout.replace("REACHED_AFTER_PUBLISH", ""))
    return verdict(ctx, reached, not reached and proc.returncode != 0,
                   f"exit {proc.returncode}, continued past publish: {reached}"
                   + ("" if proc.returncode == 0 else f", stderr {tail(proc.stderr)}"), "")


def callers():
    return [
        ("atlas.py", "33god-platform/scripts/atlas.py cmd_hubs", "last stdout line startswith https:// + exit code", probe_atlas),
        ("atlas-drift.sh", "33god-platform/scripts/atlas-drift.sh", "tail -1 + case https://*", probe_atlas_drift),
        ("factory-forge.sh", "33god-platform/scripts/factory-forge.sh", "tail -1 + case https://*", probe_factory_forge),
        ("waybill", "33god-platform/waybill/waybill/publish.py publish()", "JSON receipt ok is True + entry_url", probe_waybill),
        ("asks.py", "skillex/all-skills/asks-ledger/scripts/asks.py cmd_publish", "exit code + last stdout line", probe_asks),
        ("holocene reviews.ts", "holocene/apps/api/src/reviews.ts defaultPublisher", "JSON.parse(lines before last), ok, entry_url === last line", probe_holocene),
        ("tolt build.mjs", "tolt/tools/owner-desk/build.mjs", "execFileSync exit code only", probe_tolt),
        ("GIB match_two_device", "green-in-between/native/tools/qa/match_two_device.py default_publish", "last line startswith PUBLISH_URL + exit code", gib("match")),
        ("GIB android_novice", "green-in-between/native/tools/qa/android_novice.py real_publish", "last line startswith URL + exit code", gib("novice")),
        ("starship install.sh", "~/.config/zshyzsh/starship/install.sh --publish", "set -e exit code only (share)", probe_starship),
    ]


# ---------------------------------------------------------------- the matrix and the table

def matrix(only: set | None) -> list:
    rows = []
    with tempfile.TemporaryDirectory(prefix="artifact-caller-compat-") as tmp:
        root = Path(tmp)
        for n, (caller, where, parse, probe) in enumerate(callers()):
            if only and not any(o in caller for o in only):
                continue
            row = {"caller": caller, "where": where, "parse": parse, "states": {}}
            for state in STATES:
                t0 = time.time()
                try:
                    ctx = Ctx(root, state, f"c{n}")
                    ok, detail, url = probe(ctx, root)
                    spool = spool_count(ctx.home)
                    want = 1 if state == "pending" else 0
                    if spool != want:
                        ok, detail = False, f"{detail} [scratch spool has {spool} command(s), wanted {want}]"
                    cell = {"ok": ok, "status": "ok" if ok else "FAIL", "detail": detail, "url": url, "spool": spool}
                except AnchorError as exc:
                    cell = {"ok": False, "status": f"error: {exc}", "detail": str(exc), "url": "", "spool": 0}
                except Exception as exc:  # a probe that cannot run is a failed row, never a pass
                    cell = {"ok": False, "status": f"error: {type(exc).__name__}: {exc}", "detail": str(exc),
                            "url": "", "spool": 0}
                cell["seconds"] = round(time.time() - t0, 1)
                row["states"][state] = cell
                print(f"  {caller:22s} {state:10s} {cell['status']:6s} {cell['detail'][:110]}", flush=True)
            row["ok"] = all(c["ok"] for c in row["states"].values())
            rows.append(row)
    return rows


def write_table(rows: list) -> None:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "compat.json").write_text(json.dumps({"rows": rows, "ok": all(r["ok"] for r in rows)}, indent=2) + "\n")
    lines = ["# Story 2.4 caller compatibility (via-service receipts)", "",
             "Each caller runs its real parse path (whole entry point, or the block extracted from the current file) "
             "with HOME=<scratch> and the `receipt_fixture.py` stand-in. `ok` = URL reported and success for "
             "published/duplicate/superseded/pending; failure path taken, no URL accepted, for failed/rejected. "
             "Every row also holds the scratch spool at 1 command for pending and 0 for the rest.", "",
             "| caller | file | parse path | " + " | ".join(STATES) + " |",
             "|---|---|---|" + "---|" * len(STATES)]
    for r in rows:
        cells = " | ".join(r["states"][s]["status"] for s in STATES)
        lines.append(f"| {r['caller']} | `{r['where']}` | {r['parse']} | {cells} |")
    lines += ["", f"Result: {'all rows ok' if all(r['ok'] for r in rows) else 'FAILING ROWS'}", ""]
    (EVIDENCE / "compat.md").write_text("\n".join(lines))


# ---------------------------------------------------------------- live mode

def anonymous_status(url: str) -> int:
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
            return r.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError:
        return 0


def receipt_of(stdout: str) -> dict:
    start = stdout.find("{")
    if start < 0:
        return {}
    try:
        obj, _ = json.JSONDecoder().raw_decode(stdout[start:])
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


class SpyPublish:
    """A publish.py wrapper that runs the REAL client and tees its receipt to a log, so the live mode can
    record state and command_id for callers that only print the URL."""

    def __init__(self, root: Path, name: str):
        self.path = root / f"spy-publish-{name}.py"
        self.log = root / f"spy-receipts-{name}.jsonl"
        real = HOME / ".agents" / "skills" / "artifacts" / "scripts" / "publish.py"
        self.path.write_text(textwrap.dedent(f"""\
            import json, subprocess, sys
            p = subprocess.run([sys.executable, {str(real)!r}] + sys.argv[1:], capture_output=True, text=True)
            sys.stdout.write(p.stdout); sys.stderr.write(p.stderr)
            with open({str(self.log)!r}, "a") as fh:
                fh.write(json.dumps({{"rc": p.returncode, "stdout": p.stdout}}) + "\\n")
            raise SystemExit(p.returncode)
            """), encoding="utf-8")

    def receipt(self) -> dict:
        if not self.log.is_file():
            return {}
        for line in reversed(self.log.read_text().splitlines()):
            got = receipt_of(json.loads(line)["stdout"])
            if got:
                return got
        return {}


def spy_home(root: Path, spy: SpyPublish) -> Path:
    """A HOME that mirrors the real one entry for entry, except the artifacts skill's publish.py is the spy.
    For callers that build the publish.py path from Path.home() and offer no override (atlas.py)."""
    home = root / "spy-home"
    skills_artifacts = HOME / ".agents" / "skills" / "artifacts"
    layers = [(HOME, home, ".agents"), (HOME / ".agents", home / ".agents", "skills"),
              (HOME / ".agents" / "skills", home / ".agents" / "skills", "artifacts"),
              (skills_artifacts, home / ".agents" / "skills" / "artifacts", "scripts"),
              (skills_artifacts / "scripts", home / ".agents" / "skills" / "artifacts" / "scripts", "publish.py")]
    for src, dst, special in layers:
        dst.mkdir(parents=True, exist_ok=True)
        for entry in src.iterdir():
            if entry.name != special:
                os.symlink(entry, dst / entry.name)
    os.symlink(spy.path, home / ".agents" / "skills" / "artifacts" / "scripts" / "publish.py")
    return home


def live() -> bool:
    records = []
    with tempfile.TemporaryDirectory(prefix="artifact-caller-live-") as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if k not in ("ARTIFACTS_BUS", "XDG_STATE_HOME")}
        env["ARTIFACTS_VIA_SERVICE"] = "1"

        def record(name: str, proc, spy: SpyPublish, url: str, rc: int):
            receipt = spy.receipt()
            status = anonymous_status(url) if url.startswith("https://") else 0
            ok = (rc == 0 and url.startswith("https://") and receipt.get("state") in ("published", "duplicate")
                  and receipt.get("entry_url", url) == url and status == 200)
            rec = {"caller": name, "exit": rc, "state": receipt.get("state"), "command_id": receipt.get("command_id"),
                   "url": url, "anonymous_get": status, "ok": ok}
            if not ok:
                rec["stderr"] = tail(proc.stderr, 400)
            records.append(rec)
            print(f"  live {name:16s} exit {rc} state {rec['state']} GET {status} {url}", flush=True)

        # 1. atlas hubs --publish: the real caller, the real skillex, a HOME whose publish.py tees its receipt
        spy = SpyPublish(root, "atlas")
        proc = run([sys.executable, ATLAS, "hubs", "--publish", "--out", root / "hubs"],
                   {**env, "HOME": str(spy_home(root, spy))}, cwd=PLATFORM)
        record("atlas hubs", proc, spy, last_line(proc.stdout), proc.returncode)

        # 2. factory-forge's publish block on a copy of a past run's showcase
        spy = SpyPublish(root, "forge")
        showcases = sorted((HOME / ".local" / "state" / "factory-forge" / "runs").glob("*/showcase"),
                           key=lambda p: p.stat().st_mtime)
        if not showcases:
            records.append({"caller": "factory-forge", "ok": False, "stderr": "no past run holds a showcase"})
        else:
            past = showcases[-1].parent
            run_dir = root / "forge-run"
            run_dir.mkdir()
            forge = root / "forge_stub.py"
            forge.write_text(STUB_FORGE, encoding="utf-8")
            shutil.copytree(showcases[-1], root / "showcase-src")  # the stub copies it into $RUN/showcase
            proc = forge_block(run_dir, forge, past.name.rsplit("-", 1)[0], spy.path, env)
            m = re.search(r"^RESULT_URL=\[(.*)\]$", proc.stdout, re.M)
            url = m.group(1) if m else ""
            record("factory-forge", proc, spy, url, proc.returncode)

        # 3. waybill publish of the last traffic waybill
        spy = SpyPublish(root, "waybill")
        traffic = HOME / ".local" / "state" / "factory-forge" / "traffic" / "last-night.waybill.json.gz"
        if not traffic.is_file():
            records.append({"caller": "waybill publish", "ok": False, "stderr": f"no traffic waybill at {traffic}"})
        else:
            proc = run([WAYBILL_DIR / "bin" / "waybill", "publish", traffic],
                       {**env, "WAYBILL_PUBLISH_SCRIPT": str(spy.path)}, cwd=WAYBILL_DIR, timeout=600)
            record("waybill publish", proc, spy, (proc.stdout.strip().splitlines() or [""])[0], proc.returncode)

        pend = run([sys.executable, SKILL_SCRIPTS / "bus.py", "--pending"], env)
        try:
            pending = json.loads(pend.stdout)
        except ValueError:
            pending = {}
    ok_all = bool(records) and len(records) == 3 and all(r["ok"] for r in records)
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "live.json").write_text(json.dumps({"receipts": records, "pending_after": pending, "ok": ok_all}, indent=2) + "\n")
    print(f"  bus.py --pending after: {len(pending.get('pending', []))} pending, {len(pending.get('rejected', []))} rejected")
    return ok_all


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="comma-separated substrings of caller names")
    ap.add_argument("--live", action="store_true", help="publish atlas hubs, a factory-forge showcase and a waybill to the live service")
    args = ap.parse_args()
    only = {o.strip() for o in args.only.split(",") if o.strip()} if args.only is not None else None
    if args.only is not None and not only:
        print("--only needs at least one caller name", file=sys.stderr)
        return 1
    if args.live:
        return 0 if live() else 1
    before = real_spool_snapshot()
    rows = matrix(only)
    if not rows:
        print(f"no caller matches --only {args.only!r} (callers: {', '.join(c[0] for c in callers())})", file=sys.stderr)
        return 1
    if not only:  # a partial run never overwrites the committed full evidence
        write_table(rows)
    if real_spool_snapshot() != before:
        print("FAIL: the real artifacts spool changed during the run", file=sys.stderr)
        return 1
    bad = [r["caller"] for r in rows if not r["ok"]]
    print(f"\n{len(rows)} callers x {len(STATES)} states: {'all ok' if not bad else 'FAILING: ' + ', '.join(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
