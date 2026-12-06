"""Content policy (AD-14), the one copy. Stdlib only.

This module is the only copy: story 5.5 deleted the legacy ``guard()`` in publish.py. ``REFUSE_FILES``
is matched, case-insensitively, against the basename of each file ``path``, and ``KEY_MATERIAL`` is
searched in the materialized bytes when they are under ``KEY_SCAN_LIMIT``.
The first file in manifest order wins, and for one file the credential-name rule runs before the
key-material rule.

The policy is a rule list every producer passes through: a rule is a callable
``(view, material) -> Refusal | None`` and ``ContentPolicy`` runs them in order. Story 2.3 adds
the share ``internal_link`` lint by appending one rule to ``DEFAULT_RULES``: an outsider-facing
artifact (host ``minio-share``) may not point back into private surfaces. The lint reads every text-like
file (by extension or media type, any size, in chunks that tick the delivery's progress), and it never runs for an internal artifact. Its hits are links, never the share
token, so the refusal message is safe to carry in the reply.

Credential-file and key-material messages carry the relative path only. ``internal_link`` messages carry the
path plus the regex-matched link substrings (never any other content, never the share token).
"""
from __future__ import annotations

import codecs
import re
from contextvars import ContextVar
from pathlib import PurePosixPath
from typing import Callable, Iterator, Sequence

from .contract import CommandView
from .pipeline import Material, Refusal

__all__ = [
    "DEFAULT_RULES",
    "KEY_MATERIAL",
    "KEY_SCAN_LIMIT",
    "REFUSE_FILES",
    "INTERNAL_LINK",
    "SHARE_LINT_EXT",
    "ContentPolicy",
    "Rule",
    "credential_file",
    "internal_link",
    "key_material",
]

# DW-10: case-insensitive (``.ENV``, ``ID_RSA``, ``Credentials.json``, ``x.PEM``), plus the keystore and
# password-manager formats (.p12 .pfx .jks .keystore .ppk .kdbx) and ``.netrc``.
REFUSE_FILES = re.compile(
    r"(^\.env($|\.)|\.pem$|\.key$|^id_(rsa|ed25519|ecdsa)|^credentials|\.s3cfg$|\.pgpass$|"
    r"\.(p12|pfx|jks|keystore|ppk|kdbx)$|\.netrc$)", re.I)
# A PEM private key (any type), an armored PGP private key block, or a PuTTY .ppk header.
KEY_MATERIAL = re.compile(rb"-----BEGIN (?:[A-Z ]*PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----|PuTTY-User-Key-File-")
KEY_SCAN_LIMIT = 5_000_000
# Links an outsider-facing page must not carry.
INTERNAL_LINK = re.compile(
    r"(s3\.delo\.sh/(?!share/)[\w.-]+|s3\.delo\.sh:\d+|"
    r"(?<![\w.-])(?!s3\.delo\.sh\b|v\.delo\.sh\b)(?:[\w-]+\.)+delo\.sh|192\.168\.\d+\.\d+|"
    r"\b10\.\d+\.\d+\.\d+\b|(?<![\w-])[\w-]+\.ts\.net|op://|localhost:\d+|127\.0\.0\.1)", re.I)
# DW-18: text a share can carry. A file is linted when its suffix is here or its media type is text-like.
SHARE_LINT_EXT = {".html", ".htm", ".js", ".mjs", ".css", ".json", ".md", ".txt", ".svg",
                  ".xml", ".csv", ".tsv", ".yaml", ".yml", ".toml", ".map", ".webmanifest", ".ipynb"}
MAX_HITS = 12

Rule = Callable[[CommandView, Material], "Refusal | None"]


def credential_file(view: CommandView, item: Material) -> Refusal | None:
    """Refuse a file whose basename looks like a credential file."""
    path = item.file.path
    if REFUSE_FILES.search(path.rsplit("/", 1)[-1]):
        return Refusal("credential_file", f"refusing to make {path} public: it looks like a credential file")
    return None


def key_material(view: CommandView, item: Material) -> Refusal | None:
    """Refuse a file (under ``KEY_SCAN_LIMIT`` bytes) holding a PEM private key header."""
    if len(item.data) < KEY_SCAN_LIMIT and KEY_MATERIAL.search(item.data):
        return Refusal("key_material", f"refusing to make {item.file.path} public: it contains private key material")
    return None


def _is_lintable(path: str, media_type: str) -> bool:
    if PurePosixPath(path).suffix.lower() in SHARE_LINT_EXT:
        return True
    bare = (media_type or "").split(";")[0].strip().lower()
    return bare.startswith("text/") or bare.endswith(("json", "xml"))


_BOMS = ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
         (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"), (codecs.BOM_UTF8, "utf-8-sig"))

# The lint scans a big file in chunks and ticks ``progress`` between them: ``re`` holds the GIL for a whole
# scan, so a heartbeat thread could not keep the command's ``ack_wait`` alive across a 1 GiB file (the fast
# lane admits that much) and the command would redeliver mid-scan. The tick reaches the rule through this
# variable so the ``(view, material)`` rule signature stays the same.
_progress: ContextVar["Callable[[], None] | None"] = ContextVar("artifact_policy_progress", default=None)
LINT_CHUNK_BYTES = 8 * 1024 * 1024  # about 0.6 s of regex at the measured 13 MB/s
# No INTERNAL_LINK match holds a character outside [\w.:/-], so a window may be cut at such a character.
_LAST_BREAK = re.compile(r"[^\w.:/-](?=[\w.:/-]*\Z)")


def _readings(data: bytes) -> list[str]:
    """The codecs worth linting: UTF-8 with replacement always (latin-1 text still shows its ASCII links, and a
    stray BOM in front of ASCII does not hide them), plus UTF-16/32 when a BOM says so."""
    out = ["utf-8"]
    for bom, codec in _BOMS:
        if data.startswith(bom):
            out.append(codec)
            break
    return out


def _windows(data: bytes, codec: str, progress: "Callable[[], None] | None") -> Iterator[str]:
    """Decode ``data`` in ``LINT_CHUNK_BYTES`` steps and yield text windows that split only at a character no
    match can contain (the next window starts with it, so lookbehinds see the same context), so the union of the
    windows' matches is exactly the matches in the whole text. A run with no break grows the window."""
    decoder = codecs.getincrementaldecoder(codec)(errors="replace")
    view = memoryview(data)
    parts: list[str] = []
    for start in range(0, max(len(data), 1), LINT_CHUNK_BYTES):
        final = start + LINT_CHUNK_BYTES >= len(data)
        text = decoder.decode(view[start:start + LINT_CHUNK_BYTES], final)
        if final:
            parts.append(text)
            yield "".join(parts)
            return
        cut = _LAST_BREAK.search(text)
        if cut is None:
            parts.append(text)
            continue
        parts.append(text[:cut.start()])
        window, parts = "".join(parts), [text[cut.start():]]
        yield window
        if progress is not None:
            progress()


def _link_hits(data: bytes, allow: Sequence[str], progress: "Callable[[], None] | None") -> set[str]:
    hits: set[str] = set()
    for codec in _readings(data):
        for window in _windows(data, codec, progress):
            for m in INTERNAL_LINK.finditer(window):
                hit = m.group(0)
                if not any(allowed.lower() in hit.lower() for allowed in allow):
                    hits.add(hit)
    return hits


def internal_link(view: CommandView, item: Material) -> Refusal | None:
    """Refuse a shared (``minio-share``) text file that links back into a private surface, unless
    the hit contains one of the command's ``options.allow_link`` substrings."""
    if view.host != "minio-share":
        return None
    path = item.file.path
    if not _is_lintable(path, item.file.media_type):
        return None
    hits = _link_hits(item.data, view.allow_link, _progress.get())
    if not hits:
        return None
    listed = "; ".join(sorted(f"{path}: {hit}" for hit in hits)[:MAX_HITS])
    return Refusal(
        "internal_link",
        f"refusing to share {path}: internal links/addresses found (remove them, or pass "
        f"--allow-link SUBSTRING for a deliberate one): {listed}",
    )


DEFAULT_RULES: tuple[Rule, ...] = (credential_file, key_material, internal_link)


class ContentPolicy:
    """The ``Policy`` port: the first refusal over (file in manifest order, rule in order)."""

    def __init__(self, rules: Sequence[Rule] = DEFAULT_RULES) -> None:
        self.rules = tuple(rules)

    def check(
        self, view: CommandView, items: "list[Material]", progress: "Callable[[], None] | None" = None
    ) -> Refusal | None:
        """``progress`` is ticked between the chunks of a long scan (it must not raise)."""
        token = _progress.set(progress)
        try:
            for item in items:
                for rule in self.rules:
                    refusal = rule(view, item)
                    if refusal is not None:
                        return refusal
            return None
        finally:
            _progress.reset(token)
