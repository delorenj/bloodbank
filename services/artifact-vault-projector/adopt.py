"""Adopt the files the projector wrote before ownership rows existed, and split folders two artifacts share (DW-37).

Until the epic 4 gate the sink recorded no `vault_files` row for what it wrote, so a republish could not tell its
own earlier copy from a hand edit: it wrote a `-<sha8>` sibling beside the old file and never took the old file
over. This module reads the recorded published facts (every revision's sha256 per manifest path, from Candystore
or a JSONL file), looks at what is on disk in each projected folder, and:

  adopt     a file whose bytes equal one of the artifact's own fact revisions for that path is the sink's own copy:
            it gets an ownership row with those bytes. A file that matches no revision is a hand edit and is left
            alone (reported as `unmatched`).
  collapse  the current revision sits in a `-<sha8>` sibling while the primary still holds an older revision of the
            same artifact: the primary is replaced atomically with the current bytes and the sibling is removed,
            so the folder reads `index.html`, current and owned. An edited primary is never touched.
  split     (--split) a folder two artifacts share is divided: the artifact that was projected first keeps `<name>/`,
            every other artifact gets `<name>-<token8>/`, the folder the sink's own rule already picks for a new
            artifact. A file goes to the artifact whose fact sha matches it; identical bytes both published are
            copied, not shared; a file matching neither is left where it is and reported. The other artifact's
            pointer note and projection rows follow, and links into the files that moved are rewritten.

Dry run by default: the report says exactly what an `--apply` would do. Never runs git, never writes outside the
vault folders it reports, and every file it moves or replaces is written to a temp name first and renamed in.
Stdlib only.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import fact_history
import vault_moves
from retire import RETIRED_PREFIX

_SIBLING_RE = re.compile(r"^(?P<stem>.+)-(?P<sha8>[0-9a-f]{8})(?P<suffix>\.[^.]*)?$")
_FRONT_FOLDER_RE = re.compile(r"^vault_folder:.*$", re.M)
_WHERE_RE = re.compile(r"^- Vault copy: `[^`\n]*/` next to this note$", re.M)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class History:
    """What one artifact ever published, by manifest path."""

    artifact_id: str
    name: str
    slug: str
    revs: dict[str, dict[str, int]]  # path -> {sha256: bytes}
    newest: dict[str, str]  # path -> sha256 of the newest fact


@dataclass
class Disk:
    """The regular files under one folder, with lazily computed sha256."""

    root: Path
    strip: Callable[[bytes], bytes | None] = lambda data: None  # the vault editor's frontmatter rule (main.py)
    files: dict[str, Path] = field(default_factory=dict)  # rel -> absolute path
    _sha: dict[str, str] = field(default_factory=dict)

    @classmethod
    def scan(cls, root: Path, strip: Callable[[bytes], bytes | None] | None = None) -> "Disk":
        disk = cls(root, strip) if strip is not None else cls(root)
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            for name in filenames:
                full = Path(dirpath) / name
                if full.is_symlink() or name.startswith(".tmp-") or not full.is_file():
                    continue
                disk.files[str(full.relative_to(root))] = full
        return disk

    def sha(self, rel: str) -> str:
        if rel not in self._sha:
            self._sha[rel] = _sha256_file(self.files[rel])
        return self._sha[rel]

    def size(self, rel: str) -> int:
        return self.files[rel].stat().st_size

    def candidates(self, path: str) -> list[tuple[str, str]]:
        """[(rel, kind)] for a manifest path: the primary, then every `<stem>-<sha8><suffix>` sibling."""
        head, _, leaf = path.rpartition("/")
        stem, suffix = Path(leaf).stem, Path(leaf).suffix
        out = [(path, "primary")] if path in self.files else []
        rx = re.compile(rf"^{re.escape(stem)}-[0-9a-f]{{8}}{re.escape(suffix)}$")
        for rel in sorted(self.files):
            rhead, _, rleaf = rel.rpartition("/")
            if rhead == head and rel != path and rx.match(rleaf):
                out.append((rel, "sibling"))
        return out

    def matches(self, rel: str, kind: str, hist: dict[str, int]) -> str | None:
        """The sha256 of `rel` when it is one of the revisions in `hist` (a sibling's name must also carry that
        sha's first 8 hex digits), else None. The size is compared first so a big unrelated file is never hashed."""
        is_md = rel.lower().endswith(".md")
        # a markdown file may carry the vault editor's own frontmatter key (the Obsidian plugin adds it within
        # seconds of every write), so its size is not compared and its editor-free bytes count as the sink's own
        if not is_md and self.size(rel) not in set(hist.values()):
            return None
        sha = self.sha(rel)
        if sha not in hist and is_md:
            stripped = self.strip(self.files[rel].read_bytes())
            stripped_sha = hashlib.sha256(stripped).hexdigest() if stripped is not None else None
            if stripped_sha in hist:
                sha = stripped_sha
        if sha not in hist:
            return None
        if kind == "sibling":
            m = _SIBLING_RE.match(rel.rpartition("/")[2])
            if not m or m.group("sha8") != sha[:8]:
                return None
        return sha


def build_histories(facts: list[dict[str, Any]]) -> dict[str, History]:
    newest, superseded = fact_history.newest_per_artifact(facts)
    last_of = {fact_history.artifact_id_of(env): env for env in newest if fact_history.artifact_id_of(env)}
    by_id: dict[str, list[dict[str, Any]]] = {}
    for env in [*superseded, *newest]:
        aid = fact_history.artifact_id_of(env)
        if aid:
            by_id.setdefault(aid, []).append(env)
    out: dict[str, History] = {}
    for aid, envs in by_id.items():
        last = last_of[aid]
        data = last.get("data") or {}
        art = data.get("artifact") or {}
        cur = fact_history.sha_history([last])
        out[aid] = History(
            artifact_id=aid,
            name=str(art.get("name") or ""),
            slug=str((data.get("project") or {}).get("slug") or ""),
            revs=fact_history.sha_history(envs),
            newest={p: next(iter(v)) for p, v in cur.items()},
        )
    return out


class Adoption:
    def __init__(self, projector: Any, facts: list[dict[str, Any]], *, split: bool = False, apply: bool = False,
                 log: Callable[[str], None] | None = None,
                 strip_frontmatter: Callable[[bytes], bytes | None] | None = None,
                 note_identity: Callable[[bytes], str | None] | None = None):
        if strip_frontmatter is None or note_identity is None:
            import main as pm  # run as a script, main.py hands its own functions in (a second `main` would not be it)

            strip_frontmatter = strip_frontmatter or pm.strip_editor_frontmatter
            note_identity = note_identity or pm.pointer_note_identity
        self.strip, self.note_identity = strip_frontmatter, note_identity
        self.p = projector
        self.state = projector.state
        self.writer = projector.writer
        self.root: Path = self.writer.root
        self.hist = build_histories(facts)
        self.split = split
        self.apply = apply
        self.log = log or (lambda _m: None)
        self.report: dict[str, Any] = {
            "applied": apply, "split": split, "folders": 0, "artifacts": 0, "adopted": 0, "collapsed": 0,
            "dropped_siblings": 0, "already_owned": 0, "unmatched": [], "shared_unowned": [], "splits": [],
            "no_facts": 0, "missing_folder": 0,
        }
        self.moves: dict[str, str] = {}  # old abs -> new abs, for rewrite_links
        self._planned: dict[str, str] = {}  # vault_path -> artifact_id, so a dry run sees what an apply would take first

    # ── discovery ──────────────────────────────────────────────────────────

    def folders(self) -> dict[str, list[str]]:
        """{folder: [artifact_id by first projection]} for every projected folder (a directory on disk)."""
        rows = self.state._db.execute(
            "SELECT artifact_id, vault_path FROM projections ORDER BY projected_at, event_id"
        ).fetchall()
        out: dict[str, list[str]] = {}
        for r in rows:
            vp = r["vault_path"]
            if vp.startswith(RETIRED_PREFIX):
                continue  # DW-38: a retired artifact's tombstone row is not a folder
            if vp.endswith(".md") or not os.path.isdir(vp):
                if not vp.endswith(".md") and not os.path.lexists(vp):
                    self.report["missing_folder"] += 1
                continue
            if r["artifact_id"] not in self.hist:
                self.report["no_facts"] += 1
                continue
            lst = out.setdefault(vp, [])
            if r["artifact_id"] not in lst:
                lst.append(r["artifact_id"])
        return out

    # ── the run ────────────────────────────────────────────────────────────

    def run(self) -> dict[str, Any]:
        folders = self.folders()
        self.report["folders"] = len(folders)
        arts = set()
        for folder, ids in sorted(folders.items()):
            arts.update(ids)
            if len(ids) > 1 and self.split:
                self._split_folder(Path(folder), ids)
            else:
                shared = len(ids) > 1
                for aid in ids:
                    self._settle(Path(folder), aid, shared=shared)
        self.report["artifacts"] = len(arts)
        if self.apply and self.moves:
            self.report["relinked_notes"] = vault_moves.rewrite_links(self.root, self.moves)
        self.report["unmatched"] = self.report["unmatched"][:200]
        return self.report

    # ── one artifact in one folder ─────────────────────────────────────────

    def _own(self, folder: Path, aid: str, rel: str, sha: str, *, shared: bool = False) -> bool:
        vp = str(folder / rel)
        owned = self.state.owned_file(vp)
        taker = owned["artifact_id"] if owned is not None else self._planned.get(vp)
        if taker is not None and taker != aid:
            self.report["shared_unowned"].append(os.path.relpath(vp, self.root))
            return False
        self._planned[vp] = aid
        if owned is not None and owned["sha256"] == sha:
            self.report["already_owned"] += 1
            return True
        if self.apply:
            self.state.own_file(vault_path=vp, artifact_id=aid, folder=str(folder), rel=rel, sha256=sha)
        self.report["adopted"] += 1
        return True

    def _settle(self, folder: Path, aid: str, *, shared: bool = False) -> None:
        h = self.hist[aid]
        disk = Disk.scan(folder, self.strip)
        claimed: set[str] = set()
        for path in sorted(h.revs):
            self._settle_path(folder, disk, h, path, claimed, shared=shared)
        rel_folder = os.path.relpath(folder, self.root)
        for rel in sorted(disk.files):
            if rel in claimed or rel not in disk.files:
                continue
            if self.state.owned_file(str(folder / rel)):
                continue
            if shared:
                continue  # judged against every artifact of the folder by the caller's other passes
            self.report["unmatched"].append(f"{rel_folder}/{rel}")

    def _settle_path(self, folder: Path, disk: Disk, h: History, path: str, claimed: set[str], *, shared: bool) -> None:
        hist = h.revs[path]
        cur = h.newest.get(path)
        primary = path if path in disk.files else None
        psha = disk.matches(path, "primary", hist) if primary else None
        siblings: list[tuple[str, str]] = []  # (rel, sha) of the sink's own `-<sha8>` copies
        for rel, kind in disk.candidates(path):
            if kind == "sibling":
                sha = disk.matches(rel, "sibling", hist)
                if sha:
                    siblings.append((rel, sha))
        if primary and psha:
            claimed.add(primary)
        for rel, _sha in siblings:
            claimed.add(rel)
        cur_sibling = next((rel for rel, sha in siblings if sha == cur), None)

        if cur and psha == cur:
            # the primary is current: own it; the older sink siblings are stale copies
            self._own(folder, h.artifact_id, path, cur, shared=shared)
            for rel, sha in siblings:
                self._drop(folder, h.artifact_id, rel, sha)
            return
        if cur and cur_sibling:
            if primary is None:
                self._rename(folder, h.artifact_id, cur_sibling, path, cur)
            elif psha:
                self._replace(folder, h.artifact_id, path, cur_sibling, cur)
            else:
                # the primary holds bytes no fact ever listed: a hand edit, left alone. The sibling stays where
                # it is, owned, exactly as a republish would have left it.
                self._own(folder, h.artifact_id, cur_sibling, cur, shared=shared)
            for rel, sha in siblings:
                if rel != cur_sibling:
                    self._drop(folder, h.artifact_id, rel, sha)
            return
        # the current bytes are not on disk: own whatever older sink copies are, a republish will replace them
        if primary and psha:
            self._own(folder, h.artifact_id, path, psha, shared=shared)
        for rel, sha in siblings:
            self._own(folder, h.artifact_id, rel, sha, shared=shared)

    # ── the three file operations (each is a no-op in a dry run, and counted either way) ──

    def _tmp(self, dest: Path) -> Path:
        return dest.with_name(f".tmp-adopt-{os.getpid()}-{uuid.uuid4().hex[:8]}")

    def _replace(self, folder: Path, aid: str, path: str, sibling: str, sha: str) -> None:
        """Replace the primary (the sink's own older bytes) with the sibling's current bytes, drop the sibling."""
        self.report["collapsed"] += 1
        if not self.apply:
            return
        primary, sib = folder / path, folder / sibling
        old = _sha256_file(primary)
        tmp = self._tmp(primary)
        shutil.copyfile(sib, tmp)
        try:
            if _sha256_file(primary) != old or _sha256_file(tmp) != sha:  # changed under us: leave both
                return
            os.replace(tmp, primary)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        self.state.disown_file(str(sib))
        os.unlink(sib)
        self.state.own_file(vault_path=str(primary), artifact_id=aid, folder=str(folder), rel=path, sha256=sha)
        self.report["dropped_siblings"] += 1

    def _rename(self, folder: Path, aid: str, sibling: str, path: str, sha: str) -> None:
        self.report["collapsed"] += 1
        if not self.apply:
            return
        src, dst = folder / sibling, folder / path
        if os.path.lexists(dst):
            return
        os.rename(src, dst)
        self.state.disown_file(str(src))
        self.state.own_file(vault_path=str(dst), artifact_id=aid, folder=str(folder), rel=path, sha256=sha)
        self.moves[str(src)] = str(dst)

    def _drop(self, folder: Path, aid: str, rel: str, sha: str) -> None:
        """A stale sink-written sibling next to a current primary: removed only while it still holds those bytes."""
        self.report["dropped_siblings"] += 1
        if not self.apply:
            return
        self.writer.remove_if_untouched(folder / rel, sha, keep=folder)
        self.state.disown_file(str(folder / rel))

    # ── splitting a shared folder ──────────────────────────────────────────

    def _split_folder(self, folder: Path, ids: list[str]) -> None:
        keeper, others = ids[0], ids[1:]
        date_dir, name = folder.parent, folder.name
        disk = Disk.scan(folder, self.strip)
        plan: dict[str, dict[str, Any]] = {aid: {"move": [], "copy": []} for aid in others}
        for rel in sorted(disk.files):
            for aid in others:
                hit = self._match_any(disk, rel, self.hist[aid])
                if hit is None:
                    continue
                canon, _sha = hit
                kept = self._match_any(disk, rel, self.hist[keeper]) is not None
                plan[aid]["copy" if kept else "move"].append((rel, canon))
        for aid in others:
            token = aid.replace("-", "")[:8]
            new_folder = date_dir / f"{name}-{token}"
            entry = {
                "folder": os.path.relpath(folder, self.root), "keeper": keeper, "artifact": aid,
                "new_folder": os.path.relpath(new_folder, self.root),
                "moved": [r for r, _ in plan[aid]["move"]], "copied": [r for r, _ in plan[aid]["copy"]],
            }
            self.report["splits"].append(entry)
            if self.apply:
                self._do_split(folder, new_folder, aid, plan[aid], disk)
        # the keeper settles in the folder it kept; what is left there matches neither artifact (a hand edit):
        # reported, never moved
        self._settle(folder, keeper, shared=True)
        rel_folder = os.path.relpath(folder, self.root)
        disk = Disk.scan(folder, self.strip) if self.apply else disk
        for rel in sorted(disk.files):
            if self._match_any(disk, rel, self.hist[keeper]) is None and not any(
                self._match_any(disk, rel, self.hist[a]) for a in others
            ):
                self.report["unmatched"].append(f"{rel_folder}/{rel}")
        if self.apply:
            for aid in others:
                new_folder = date_dir / f"{name}-{aid.replace('-', '')[:8]}"
                if new_folder.is_dir():
                    self._settle(new_folder, aid)

    def _match_any(self, disk: Disk, rel: str, h: History) -> tuple[str, str] | None:
        """(manifest path, sha) when the file `rel` is one of h's revisions under its own name or as a sibling."""
        cands = [(rel, "primary")]
        m = _SIBLING_RE.match(rel.rpartition("/")[2])
        if m:
            head = rel.rpartition("/")[0]
            leaf = m.group("stem") + (m.group("suffix") or "")
            cands.append((f"{head}/{leaf}" if head else leaf, "sibling"))
        for path, kind in cands:
            hist = h.revs.get(path)
            if hist:
                sha = disk.matches(rel, kind, hist)
                if sha:
                    return path, sha
        return None

    def _do_split(self, folder: Path, new_folder: Path, aid: str, plan: dict, disk: Disk) -> None:
        if new_folder.is_symlink() or (new_folder.exists() and not new_folder.is_dir()):
            raise vault_moves.MoveError(f"{new_folder} is in the way")
        new_folder.mkdir(exist_ok=True)
        old_rel = folder.name
        for kind in ("move", "copy"):
            for rel, canon in plan[kind]:
                src = folder / rel
                dst = new_folder / canon
                if os.path.lexists(dst):
                    dst = new_folder / rel  # canonical name taken: keep the file's own name, settle sorts it out
                    if os.path.lexists(dst):
                        continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                if kind == "copy":
                    tmp = self._tmp(dst)
                    shutil.copyfile(src, tmp)
                    os.replace(tmp, dst)
                else:
                    os.rename(src, dst)
                    self.moves[str(src)] = str(dst)
        for dirpath, _dirs, _files in os.walk(folder, topdown=False):
            if Path(dirpath) != folder:
                try:
                    os.rmdir(dirpath)
                except OSError:
                    pass
        self.state.repoint_projections(aid, str(folder), str(new_folder))
        self._rewrite_pointer_note(folder.parent, old_rel, new_folder.name, aid)

    def _rewrite_pointer_note(self, date_dir: Path, name: str, new_folder_name: str, aid: str) -> None:
        for note in sorted(date_dir.glob("*.md")):
            if not (note.stem == name or note.stem.startswith(name + "-")):
                continue
            try:
                data = note.read_bytes()
            except OSError:
                continue
            if self.note_identity(data) != aid:
                continue
            text = data.decode("utf-8")
            new = _FRONT_FOLDER_RE.sub(f'vault_folder: "{new_folder_name}"', text, count=1)
            new = _WHERE_RE.sub(f"- Vault copy: `{new_folder_name}/` next to this note", new, count=1)
            if new != text:
                tmp = self._tmp(note)
                tmp.write_text(new, encoding="utf-8")
                os.chmod(tmp, note.stat().st_mode & 0o7777)
                os.replace(tmp, note)
            return
