#!/usr/bin/env python3
"""Live default-on proof for publish.py (story 2.5). Reusable by any later change to the flag default.

With ARTIFACTS_VIA_SERVICE unset, `publish.py` must use artifact-service. Run it with the unit running
the epic 2 code (real MinIO, NATS). It drives the real client scripts and only observes:

  python3 ops/live/artifact-service-default-on-proof.py [--tag T] [--timeout 90]
  python3 ops/live/artifact-service-default-on-proof.py --ssh mac      # the same, on another machine

Local steps (the flag is removed from the child environment, never set):

  V  `publish.py --version` prints `publish.py contract <create>.v1 <delete>.v1; path service; alias artifacts`
     (the create contract must be one of the listed contracts)
  P  publish a unique small page: exit 0, receipt `ok`, `state: published`, a `command_id`, URL last on stdout,
     anonymous GET sha256 equals the source
  D  the same page again: `state: duplicate`, same URL, bytes still equal
  L  ARTIFACTS_VIA_SERVICE=0: `--version` says `path legacy`; `--dry-run` prints the plan, exit 0, and
     creates no command spool (nothing was built, spooled or sent)

--ssh HOST runs V, P and D on HOST instead, after it resolves HOST's `~/.agents/skills/artifacts` checkout,
runs `git pull --ff-only` in that checkout's repo and checks that its HEAD equals this machine's all-skills
HEAD. The remote interpreter is /usr/bin/python3 (macOS system python 3.9). The anonymous GET runs here.

Prints ids, states, digests and counts only. Evidence goes to ops/live/evidence/artifact-service-2-5/.
Exit 1 when any check fails. Stdlib only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ALL_SKILLS = Path.home() / "code" / "skillex" / "all-skills"
EVIDENCE = REPO / "ops" / "live" / "evidence" / "artifact-service-2-5"
CONTRACT = "bloodbank.project.artifact.create.v1"
# story 5.4: `publish.py contract <create>.v1 <delete>.v1; path service|legacy; alias <alias>`
VERSION_RE = re.compile(r"^publish\.py contract ((?:\S+ )*\S+); path (service|legacy)(?:; alias (\S+))?$")

CHECKS: list = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""), flush=True)
    return bool(ok)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def anonymous(url: str) -> tuple:
    try:
        request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (urllib.error.URLError, OSError, ValueError):  # ValueError: an empty or non-URL (a failed publish)
        return 0, b""


def page_for(tag: str) -> bytes:
    return (f"<!doctype html><meta charset=utf-8><title>default-on {tag}</title>"
            f"<h1>default-on proof {tag}</h1>\n").encode()


def parse_receipt(out: str) -> tuple:
    """(receipt dict, url) from publish.py stdout: a JSON object, then the URL as the last line."""
    lines = out.rstrip("\n").split("\n")
    try:
        return json.loads("\n".join(lines[:-1])), lines[-1]
    except (ValueError, IndexError):
        return {}, lines[-1] if lines else ""


class Runner:
    """Runs publish.py here or over ssh, with ARTIFACTS_VIA_SERVICE removed (or set explicitly)."""

    def __init__(self, ssh: str | None, scripts: str, python: str, spool: str | None):
        self.ssh, self.scripts, self.python, self.spool = ssh, scripts, python, spool

    def run(self, args: list, flag: str | None = None, stdin: bytes | None = None, timeout: int = 120):
        publish = f"{self.scripts}/publish.py"
        if self.ssh:
            env = "env -u ARTIFACTS_VIA_SERVICE" if flag is None else f"env ARTIFACTS_VIA_SERVICE={shlex.quote(flag)}"
            cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", self.ssh,
                   f"{env} {self.python} {shlex.quote(publish)} " + " ".join(shlex.quote(a) for a in args)]
        else:
            env = {k: v for k, v in os.environ.items() if k != "ARTIFACTS_VIA_SERVICE"}
            if flag is not None:
                env["ARTIFACTS_VIA_SERVICE"] = flag
            if self.spool:
                env["ARTIFACTS_COMMAND_SPOOL"] = self.spool
            cmd = [self.python, publish, *args]
        kw = {"env": env} if not self.ssh else {}
        return subprocess.run(cmd, input=stdin, capture_output=True, timeout=timeout, **kw)


def ssh_out(host: str, remote: str, timeout: int = 120, stdin: bytes | None = None):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, remote],
                          input=stdin, capture_output=True, timeout=timeout)


def local_head() -> str:
    return subprocess.run(["git", "-C", str(ALL_SKILLS), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()


def resolve_remote(host: str) -> tuple:
    """(artifacts dir, all-skills repo root, head after the pull) on HOST, or raises RuntimeError."""
    r = ssh_out(host, "python3 -c \"import os;print(os.path.realpath(os.path.expanduser('~/.agents/skills/artifacts')))\"")
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError(f"cannot resolve ~/.agents/skills/artifacts on {host}: {r.stderr.decode().strip()[:200]}")
    art = r.stdout.decode().strip()
    top = ssh_out(host, f"git -C {shlex.quote(art)} rev-parse --show-toplevel")
    if top.returncode != 0:
        raise RuntimeError(f"{art} on {host} is not in a git checkout")
    repo = top.stdout.decode().strip()
    pull = ssh_out(host, f"git -C {shlex.quote(repo)} pull --ff-only", timeout=180)
    check("remote git pull --ff-only", pull.returncode == 0, (pull.stderr or pull.stdout).decode().strip()[-160:])
    head = ssh_out(host, f"git -C {shlex.quote(repo)} rev-parse HEAD").stdout.decode().strip()
    return art, repo, head


def step_version(runner: Runner, label: str) -> None:
    r = runner.run(["--version"])
    m = VERSION_RE.match(r.stdout.decode().strip())
    check(f"V {label}: --version with the flag unset says path service and the contract",
          r.returncode == 0 and bool(m) and CONTRACT in m.group(1).split() and m.group(2) == "service",
          r.stdout.decode().strip() or r.stderr.decode().strip()[:160])


def step_publish(runner: Runner, label: str, tag: str, timeout: int) -> dict:
    """P and D. The page is written where the publisher runs (here, or on the remote host)."""
    body = page_for(tag)
    name = f"default-on-{tag}"
    summary: dict = {"name": name, "sha256": sha(body)}
    if runner.ssh:
        remote_dir = f"/tmp/default-on-{tag}"
        remote_file = f"{remote_dir}/{name}.html"
        w = ssh_out(runner.ssh, f"mkdir -p {shlex.quote(remote_dir)} && cat > {shlex.quote(remote_file)}", stdin=body)
        check(f"P {label}: page written on the host", w.returncode == 0, w.stderr.decode().strip()[:120])
        src = remote_file
    else:
        tmp = Path(tempfile.mkdtemp(prefix="default-on-"))
        (tmp / f"{name}.html").write_bytes(body)
        src = str(tmp / f"{name}.html")
    argv = [src, "--project", "bloodbank", "--name", name]
    first = runner.run(argv, timeout=timeout)
    receipt, url = parse_receipt(first.stdout.decode())
    summary.update(first={"exit": first.returncode, "state": receipt.get("state"),
                          "command_id": receipt.get("command_id"), "ok": receipt.get("ok")}, url=url)
    check(f"P {label}: exit 0, ok, state published, command_id present",
          first.returncode == 0 and receipt.get("ok") is True and receipt.get("state") == "published"
          and bool(receipt.get("command_id")),
          f"exit={first.returncode} state={receipt.get('state')} stderr={first.stderr.decode().strip()[:160]}")
    check(f"P {label}: the URL is the last stdout line", url.startswith("https://") and url.endswith("/index.html"), url)
    status, got = anonymous(url)
    check(f"P {label}: anonymous GET sha256 equals the source", status == 200 and sha(got) == sha(body),
          f"http {status} sha256 {sha(got)[:12]}")
    time.sleep(1)
    second = runner.run(argv, timeout=timeout)
    receipt2, url2 = parse_receipt(second.stdout.decode())
    summary["second"] = {"exit": second.returncode, "state": receipt2.get("state"),
                         "command_id": receipt2.get("command_id")}
    check(f"D {label}: the rerun is duplicate with the same URL",
          second.returncode == 0 and receipt2.get("state") == "duplicate" and url2 == url,
          f"state={receipt2.get('state')} stderr={second.stderr.decode().strip()[:160]}")
    status, got = anonymous(url)
    check(f"D {label}: bytes still equal after the rerun", status == 200 and sha(got) == sha(body), f"http {status}")
    return summary


def step_legacy(runner: Runner, tag: str, spool: Path) -> None:
    r = runner.run(["--version"], flag="0")
    m = VERSION_RE.match(r.stdout.decode().strip())
    check("L --version with ARTIFACTS_VIA_SERVICE=0 says path legacy", r.returncode == 0 and bool(m) and m.group(2) == "legacy",
          r.stdout.decode().strip())
    tmp = Path(tempfile.mkdtemp(prefix="default-on-legacy-"))
    (tmp / "legacy.html").write_bytes(page_for(tag + "-legacy"))
    d = runner.run([str(tmp / "legacy.html"), "--project", "bloodbank", "--name", f"default-on-{tag}-legacy",
                    "--dry-run"], flag="0")
    plan = {}
    try:
        plan = json.loads(d.stdout.decode())
    except ValueError:
        pass
    check("L --dry-run prints the plan and exits 0", d.returncode == 0 and plan.get("dry_run") is True
          and str(plan.get("entry_url", "")).endswith(f"/default-on-{tag}-legacy/index.html"),
          d.stderr.decode().strip()[:160])
    check("L the dry run built and spooled nothing", not spool.exists() or not any(spool.iterdir()),
          str(sorted(p.name for p in spool.iterdir())) if spool.exists() else "no spool dir")


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tag", default=datetime.now().strftime("%Y%m%d-%H%M%S"))
    ap.add_argument("--timeout", type=int, default=90)
    ap.add_argument("--ssh", metavar="HOST", help="run on HOST (pull its skillex checkout, use /usr/bin/python3)")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.tag):
        ap.error("--tag may contain only letters, digits, dot, underscore and dash")
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    result: dict = {"tag": args.tag, "host": args.ssh or "local"}
    print(f"default-on proof {args.tag} on {args.ssh or 'this machine'}")
    if args.ssh:
        try:
            art, repo, head = resolve_remote(args.ssh)
        except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
            check("remote checkout resolved", False, str(exc)[:200])
            return finish(result, 1)
        mine = local_head()
        result.update(remote_artifacts=art, remote_head=head[:12], local_head=mine[:12])
        check("remote all-skills HEAD equals local HEAD", head == mine, f"remote {head[:12]} local {mine[:12]}")
        runner = Runner(args.ssh, f"{art}/scripts", "/usr/bin/python3", None)
        step_version(runner, args.ssh)
        result["publish"] = step_publish(runner, args.ssh, args.tag, args.timeout)
    else:
        spool = Path(tempfile.mkdtemp(prefix="default-on-spool-")) / "spool"
        runner = Runner(None, str(ALL_SKILLS / "artifacts" / "scripts"), sys.executable, None)
        step_version(runner, "local")
        result["publish"] = step_publish(runner, "local", args.tag, args.timeout)
        legacy = Runner(None, str(ALL_SKILLS / "artifacts" / "scripts"), sys.executable, str(spool))
        step_legacy(legacy, args.tag, spool)
    return finish(result, 0)


def finish(result: dict, rc: int) -> int:
    failed = [c for c in CHECKS if not c[1]]
    result["checks"] = [{"name": n, "ok": ok, "detail": d} for n, ok, d in CHECKS]
    result["ok"] = not failed and rc == 0
    out = EVIDENCE / f"default-on-proof-{result['host']}-{result['tag']}.json"
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} checks ok; evidence {out.relative_to(REPO)}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
