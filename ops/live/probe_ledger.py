"""Probe ledger for the live proof scripts (DW-38): every proof removes what it published, through the service.

The epic 1-3 proofs published real artifacts to MinIO, R2 and (through the vault projector) the Obsidian vault, and
left them there. The service has had a delete door since story 5.3 (`publish.py --delete`, `video.py --delete`) and
the projector has had `--retire` since DW-38, so a proof can now clean up after itself. Each proof opens one ledger,
registers the name of every artifact it publishes, and the ledger's sweep runs on the way out (also when the proof
failed halfway; deleting what was never published answers `absent`, which is fine):

    with ProbeLedger() as ledger:
        ledger.page(name, project="bloodbank")             # minio-projects (date: today unless given)
        ledger.share(name, token)                          # minio-share
        ledger.private(name, project="bloodbank")          # minio-private
        ledger.video(name)                                 # r2-video (a video or a gallery)
        ...
    result["cleanup"] = ledger.receipts                    # one receipt per probe, in the proof's evidence

Order per probe: the bucket delete first (a `deleted` fact), then, once the projector has projected the artifact
(it is asynchronous: the sweep waits for it), `artifact-vault-projector --retire ID --apply` for the vault copy.
`KEEP_PROBES=1` (or `ProbeLedger(keep=True)`) leaves everything in place, as the old `--keep` flags did.

Nothing here is a second delete path: it calls the same two clients an operator would, and only for names the proof
registered itself. Stdlib only; the artifact id is computed with the service's own contract module.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import date as _date
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = Path(os.environ.get("ARTIFACTS_SCRIPTS", str(Path.home() / ".agents" / "skills" / "artifacts" / "scripts")))
PROJECTOR = REPO / "services" / "artifact-vault-projector" / "main.py"
PROJECTOR_PYTHON = Path.home() / ".local" / "share" / "mise" / "installs" / "python" / "3.14.4" / "bin" / "python3.14"

_TOKEN_RE = re.compile(r"^[0-9a-f]{16,64}$")


def _receipt_of(text: str) -> dict:
    """The JSON object a client printed (they pretty-print it, so take the last balanced one)."""
    start = text.find("{")
    while start >= 0:
        depth = 0
        for i in range(start, len(text)):
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            if depth == 0:
                try:
                    doc = json.loads(text[start:i + 1])
                    if isinstance(doc, dict) and ("ok" in doc or "state" in doc):
                        # a later object (the URL line follows the receipt on publish) never matters on delete
                        return doc
                except ValueError:
                    pass
                break
        start = text.find("{", start + 1)
    return {}


class ProbeLedger:
    def __init__(self, *, keep: bool | None = None, scripts: Path | None = None, repo: Path | None = None,
                 env: dict[str, str] | None = None, run: Callable[..., Any] = subprocess.run,
                 sleep: Callable[[float], None] = time.sleep, vault: bool = True, vault_wait: float = 90.0,
                 timeout: float = 300.0, spool: Path | None = None, at_exit: bool = False):
        self.keep = bool(int(os.environ.get("KEEP_PROBES", "0") or 0)) if keep is None else keep
        self.scripts = Path(scripts) if scripts else SCRIPTS
        self.repo = Path(repo) if repo else REPO
        self.env = dict(os.environ if env is None else env)
        if spool is not None:
            self.env["ARTIFACTS_COMMAND_SPOOL"] = str(spool)
        self.run, self.sleep = run, sleep
        self.vault, self.vault_wait, self.timeout = vault, vault_wait, timeout
        self.probes: list[dict[str, Any]] = []
        self.receipts: list[dict[str, Any]] = []
        self._swept = False
        if at_exit:  # a proof that dies on an exception or sys.exit still removes what it published
            atexit.register(self.sweep)

    # ── registering ────────────────────────────────────────────────────────

    def _add(self, probe: dict[str, Any]) -> dict[str, Any]:
        key = (probe["kind"], probe["project"], probe.get("date"), probe["name"], probe.get("token"))
        if all((p["kind"], p["project"], p.get("date"), p["name"], p.get("token")) != key for p in self.probes):
            self.probes.append(probe)
        return probe

    def page(self, name: str, *, project: str = "bloodbank", date: str | None = None) -> None:
        self._add({"kind": "page", "name": name, "project": project, "date": date or _date.today().isoformat()})

    def share(self, name: str, token: str, *, project: str = "bloodbank") -> None:
        if not _TOKEN_RE.match(token):
            raise ValueError("a share token is the hex token of the share receipt")
        self._add({"kind": "share", "name": name, "project": project, "token": token})

    def private(self, name: str, *, project: str = "bloodbank") -> None:
        self._add({"kind": "private", "name": name, "project": project})

    def video(self, name: str, *, project: str = "bloodbank") -> None:
        self._add({"kind": "video", "name": name, "project": project})

    # ── the id the projector knows the artifact by ─────────────────────────

    def artifact_id(self, probe: dict[str, Any]) -> str | None:
        """The service's own uuid5 for this location; None for a kind the vault never holds bytes of."""
        sys.path.insert(0, str(self.repo / "services" / "artifact-service"))
        try:
            from artifact_service import contract  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return None
        finally:
            sys.path.pop(0)
        host = {"page": "minio-projects", "share": "minio-share", "private": "minio-private", "video": "r2-video"}[probe["kind"]]
        token = probe.get("token")
        token_sha = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else None
        try:
            location = contract.project_artifact_location(host, probe["project"], probe.get("date"), probe["name"], token_sha)
        except Exception:  # noqa: BLE001
            return None
        return str(uuid.uuid5(contract.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, location))

    # ── the sweep ──────────────────────────────────────────────────────────

    def _client(self, script: str, *argv: str) -> subprocess.CompletedProcess:
        return self.run([sys.executable, str(self.scripts / script), *argv], capture_output=True, text=True,
                        timeout=self.timeout, env=self.env, cwd=str(self.repo))

    def _delete(self, probe: dict[str, Any]) -> dict[str, Any]:
        kind = probe["kind"]
        if kind == "video":
            proc = self._client("video.py", "--delete", probe["name"])
        else:
            argv = ["--delete", probe["name"], "--project", probe["project"]]
            if kind == "page":
                argv += ["--date", probe["date"]]
            elif kind == "share":
                argv += ["--share-token", probe["token"]]
            else:
                argv += ["--private"]
            proc = self._client("publish.py", *argv)
        doc = _receipt_of(proc.stdout or "") or _receipt_of(proc.stderr or "")
        return {"rc": proc.returncode, "state": doc.get("state"), "objects_deleted": doc.get("objects_deleted"),
                "command_id": doc.get("command_id"),
                **({} if doc else {"raw": ((proc.stdout or "") + (proc.stderr or ""))[-200:]})}

    def _retire(self, ids: list[str]) -> dict[str, Any]:
        """The vault side, once the projector has projected each id (polls --retire's dry run: `unknown` = not yet)."""
        env = {**self.env}
        env.setdefault("ARTIFACT_VAULT_ROOT", str(Path.home() / "code" / "DeLoDocs"))
        env.setdefault("ARTIFACT_VAULT_MAPPING", str(Path.home() / ".config" / "bloodbank" / "artifact-vault-mapping.json"))
        base = [str(PROJECTOR_PYTHON if PROJECTOR_PYTHON.exists() else sys.executable),
                str(self.repo / "services" / "artifact-vault-projector" / "main.py"), "--retire"]
        deadline = time.monotonic() + self.vault_wait
        pending = list(ids)
        while True:
            dry = self.run([*base, *pending], capture_output=True, text=True, timeout=120, env=env, cwd=str(self.repo))
            try:
                known = [e["artifact_id"] for e in json.loads(dry.stdout)["artifacts"] if e["status"] != "unknown"]
            except (ValueError, KeyError, TypeError):
                return {"ok": False, "detail": ((dry.stdout or "") + (dry.stderr or ""))[-200:]}
            pending = [i for i in ids if i not in known]
            if not pending or time.monotonic() >= deadline:
                break
            self.sleep(3.0)
        done: dict[str, Any] = {"ok": True, "retired": [], "never_projected": pending}
        if known:
            proc = self.run([*base, *known, "--apply"], capture_output=True, text=True, timeout=120, env=env, cwd=str(self.repo))
            try:
                done["retired"] = [{"artifact_id": e["artifact_id"], "files": e["files"], "note": e["note"],
                                    "folder_left": e["folder_left"]} for e in json.loads(proc.stdout)["artifacts"]]
            except (ValueError, KeyError, TypeError):
                done = {"ok": False, "detail": ((proc.stdout or "") + (proc.stderr or ""))[-200:]}
        return done

    def sweep(self) -> list[dict[str, Any]]:
        if self._swept or self.keep:
            return self.receipts
        self._swept = True
        ids: list[str] = []
        published: set[str] = set()  # ids whose bucket delete answered `deleted`: the artifact existed, so the vault can hold it
        for probe in self.probes:
            try:
                receipt = self._delete(probe)
            except Exception as exc:  # noqa: BLE001  (a sweep never raises: the proof's own result matters more)
                receipt = {"rc": None, "state": None, "error": f"{type(exc).__name__}: {exc}"}
            receipt = {"kind": probe["kind"], "name": probe["name"], "project": probe["project"], **receipt}
            receipt["clean"] = receipt.get("state") in ("deleted", "absent")
            self.receipts.append(receipt)
            if self.vault:
                aid = self.artifact_id(probe)
                if aid:
                    ids.append(aid)
                    if receipt.get("state") == "deleted":
                        published.add(aid)
        if self.vault and ids:
            try:
                vault = {"kind": "vault", "ids": ids, **self._retire(ids)}
                # A deleted artifact the projector had not projected by `vault_wait` may still be projected later and
                # then stays in the vault: that is not clean (`absent` ones were never published, nothing to wait for).
                left = [i for i in vault.get("never_projected", []) if i in published]
                vault["unretired"] = left
                vault["clean"] = bool(vault.get("ok")) and not left
                self.receipts.append(vault)
            except Exception as exc:  # noqa: BLE001
                self.receipts.append({"kind": "vault", "ids": ids, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
        for r in self.receipts:
            print(f"cleanup {r['kind']} {r.get('name', '')}: {r.get('state') or r.get('ok')}")
        return self.receipts

    def all_clean(self) -> bool:
        """True when every bucket delete answered deleted/absent and the vault retire ran for every artifact that was
        deleted (an artifact the projector never projected within `vault_wait` is reported in `unretired`, not clean)."""
        return bool(self.receipts) and all(r.get("clean", r.get("ok", False)) for r in self.receipts)

    def __enter__(self) -> "ProbeLedger":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.sweep()
