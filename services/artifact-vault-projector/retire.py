"""Retire an artifact from the vault: the operator verb behind `artifact-vault-projector --retire ARTIFACT_ID` (DW-38).

AD-16 says the vault sink never deletes: a `deleted` fact does not remove the vault copy of an artifact, because the
vault is an Obsidian tree people write in. That left every proof script's probe in the vault for good. This is the
one deliberate door, and it is narrow. For each artifact id it removes

  * the files the sink wrote and nobody edited (the `vault_files` rows: the bytes on disk still equal the sink's
    own, ignoring the vault editor's frontmatter), and any directory that removal empties, up to the day folder;
  * its pointer note, when the note is still the sink's own shape: `artifact: pointer` for that artifact id, and a
    body of nothing but the heading and the generated `- Kind/Link/Vault copy/Bytes/Not copied` lines;
  * its ownership rows. Its projection rows are kept as a tombstone (`retired:<old path>`): the event ids stay
    "seen", so a replay or a backfill of the old fact does not bring the probe back, while a NEW publish of the
    same location (a new fact) projects as usual.

A file someone edited, a note someone wrote in, and any file the sink does not own stay exactly where they are and
are named in the report. Dry run by default. Never runs git, never touches DeLoDocs history, never follows a symlink
(removal goes through `VaultWriter.remove_if_untouched`). Stdlib only.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any, Callable

RETIRED_PREFIX = "retired:"

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# a pointer note's body, line by line: the heading, a blank, or one of the generated bullets
_NOTE_LINE_RE = re.compile(r"^(# .*|- (Kind|Link|Vault copy|Bytes|Not copied)\b.*|)$")


class RetireError(Exception):
    """The request itself is wrong (not a uuid): nothing was looked up or changed."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _body_of_note(text: str) -> str | None:
    """The part of a pointer note after its frontmatter block, or None when it has no closed block."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "\n".join(lines[i + 1:])
    return None


class Retirement:
    def __init__(self, projector: Any, artifact_ids: list[str], *, apply: bool = False,
                 log: Callable[[str], None] | None = None,
                 note_identity: Callable[[bytes], str | None] | None = None,
                 untouched: Callable[[bytes, str, str], bool] | None = None):
        bad = [a for a in artifact_ids if not _UUID_RE.match(a)]
        if bad or not artifact_ids:
            raise RetireError("--retire takes artifact ids (lowercase uuids): " + ", ".join(repr(b) for b in bad or ["none given"]))
        if note_identity is None or untouched is None:
            import main as pm  # run as a script, main.py hands its own functions in (a second `main` would not be it)

            note_identity = note_identity or pm.pointer_note_identity
            untouched = untouched or pm.untouched_since_written
        self.note_identity, self.untouched = note_identity, untouched
        self.ids = list(dict.fromkeys(artifact_ids))
        self.p = projector
        self.state = projector.state
        self.writer = projector.writer
        self.root: Path = self.writer.root
        self.apply = apply
        self.log = log or (lambda _m: None)

    # ── per artifact ───────────────────────────────────────────────────────

    def _inside(self, path: Path) -> bool:
        try:
            path.relative_to(self.root)
            return True
        except ValueError:
            return False

    def _file_status(self, path: Path, sha: str, keep: Path) -> str:
        """removed | edited | gone for one owned file (what an apply does, or would do)."""
        if self.apply:
            return self.writer.remove_if_untouched(path, sha, keep=keep)
        data = self.writer.read_existing(path)
        if data is None:
            return "gone"
        return "removed" if self.untouched(data, sha, path.name) else "edited"

    def _note_status(self, note: Path, aid: str, keep: Path) -> str | None:
        """removed | edited for a pointer note of this artifact, None when `note` is not one of its notes."""
        data = self.writer.read_existing(note)
        if data is None or self.note_identity(data) != aid:
            return None
        try:
            body = _body_of_note(data.decode("utf-8"))
        except UnicodeDecodeError:
            body = None
        if body is None or not all(_NOTE_LINE_RE.match(line) for line in body.split("\n")):
            return "edited"
        if not self.apply:
            return "removed"
        # the bytes just read are the bytes it is held to: a change in between reads as 'edited'
        return self.writer.remove_if_untouched(note, _sha256(data), keep=keep)

    def _retire_one(self, aid: str) -> dict[str, Any]:
        rows = self.state.projections_of(aid)
        entry: dict[str, Any] = {"artifact_id": aid, "status": "retired" if self.apply else "would-retire",
                                 "files": {"removed": [], "edited": [], "gone": []}, "note": "none",
                                 "folder_left": False, "errors": []}
        if not rows:
            entry["status"] = "unknown"
            return entry
        live = [r for r in rows if not r["vault_path"].startswith(RETIRED_PREFIX)]
        owned = self.state.owned_files_of(aid)
        if not live and not owned:
            entry["status"] = "already-retired"
            return entry
        folders: dict[str, Path] = {}
        removed_paths: set[str] = set()
        for row in owned:
            path = Path(row["vault_path"])
            if not self._inside(path):
                entry["errors"].append(f"outside the vault, left alone: {row['vault_path']}")
                continue
            folder = Path(row["folder"])
            folders[str(folder)] = folder
            keep = folder.parent  # the day folder stays, an emptied artifact folder goes
            status = self._file_status(path, row["sha256"], keep)
            entry["files"][status].append(row["rel"])
            if status == "removed":
                removed_paths.add(str(path))
        date_dirs: set[Path] = {f.parent for f in folders.values()}
        for row in live:
            vp = Path(row["vault_path"])
            if not self._inside(vp):
                entry["errors"].append(f"projection outside the vault, left alone: {row['vault_path']}")
                continue
            if vp.suffix == ".md":
                date_dirs.add(vp.parent)
            else:
                folders.setdefault(str(vp), vp)
                date_dirs.add(vp.parent)
        notes: list[str] = []
        for date_dir in sorted(date_dirs):
            if not date_dir.is_dir():
                continue
            for note in sorted(date_dir.glob("*.md")):
                status = self._note_status(note, aid, date_dir)
                if status:
                    notes.append(status)
        entry["note"] = "edited" if "edited" in notes else ("removed" if notes else "none")
        if not self.apply:
            for folder in folders.values():
                if folder.is_dir():
                    remaining = {str(p) for p in folder.rglob("*") if p.is_file()} - removed_paths
                    entry["folder_left"] |= bool(remaining)
        if self.apply:
            entry["folder_left"] = any(f.is_dir() for f in folders.values())
            counts = self.state.retire_artifact(aid, RETIRED_PREFIX)
            entry["projections_tombstoned"] = counts["projections"]
            entry["ownership_rows_dropped"] = counts["vault_files"]
            self.log(f"retired {aid}: {len(entry['files']['removed'])} files removed, "
                     f"{len(entry['files']['edited'])} edited left, note {entry['note']}")
        entry["files"] = {k: sorted(v) for k, v in entry["files"].items()}
        return entry

    def run(self) -> dict[str, Any]:
        return {"applied": self.apply, "artifacts": [self._retire_one(a) for a in self.ids]}
