"""Content policy (AD-14), the one copy. Stdlib only.

``publish.py`` keeps its own ``guard()`` until story 5.5; this module is the canonical one. The
semantics are the same: ``REFUSE_FILES`` is matched against the basename of each file ``path``,
and ``KEY_MATERIAL`` is searched in the materialized bytes when they are under ``KEY_SCAN_LIMIT``.
The first file in manifest order wins, and for one file the credential-name rule runs before the
key-material rule.

The policy is a rule list every producer passes through: a rule is a callable
``(view, material) -> Refusal | None`` and ``ContentPolicy`` runs them in order. Story 2.3 adds
the share ``internal_link`` lint by appending one rule to ``DEFAULT_RULES``: an outsider-facing
artifact (host ``minio-share``) may not point back into private surfaces. The lint reads text-like
files of at most 5 MB, and it never runs for an internal artifact. Its hits are links, never the share
token, so the refusal message is safe to carry in the reply.

Credential-file and key-material messages carry the relative path only. ``internal_link`` messages carry the
path plus the regex-matched link substrings (never any other content, never the share token).
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Callable, Sequence

from .contract import CommandView
from .pipeline import Material, Refusal

__all__ = [
    "DEFAULT_RULES",
    "KEY_MATERIAL",
    "KEY_SCAN_LIMIT",
    "REFUSE_FILES",
    "INTERNAL_LINK",
    "LINT_SIZE_LIMIT",
    "SHARE_LINT_EXT",
    "ContentPolicy",
    "Rule",
    "credential_file",
    "internal_link",
    "key_material",
]

# Identical to publish.py (parity-tested while both exist).
REFUSE_FILES = re.compile(r"(^\.env($|\.)|\.pem$|\.key$|^id_(rsa|ed25519|ecdsa)|^credentials|\.s3cfg$|\.pgpass$)")
KEY_MATERIAL = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
KEY_SCAN_LIMIT = 5_000_000
# Links an outsider-facing page must not carry (identical to publish.py's legacy copy, parity-tested).
INTERNAL_LINK = re.compile(
    r"(s3\.delo\.sh/(?!share/)[\w.-]+|s3\.delo\.sh:\d+|"
    r"(?<![\w.-])(?!s3\.delo\.sh\b|v\.delo\.sh\b)(?:[\w-]+\.)+delo\.sh|192\.168\.\d+\.\d+|"
    r"\b10\.\d+\.\d+\.\d+\b|(?<![\w-])[\w-]+\.ts\.net|op://|localhost:\d+|127\.0\.0\.1)", re.I)
SHARE_LINT_EXT = {".html", ".htm", ".js", ".mjs", ".css", ".json", ".md", ".txt", ".svg"}
LINT_SIZE_LIMIT = 5_000_000  # a file over this is not linted (legacy parity: ``> 5_000_000`` skips)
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


def internal_link(view: CommandView, item: Material) -> Refusal | None:
    """Refuse a shared (``minio-share``) text file that links back into a private surface, unless
    the hit contains one of the command's ``options.allow_link`` substrings."""
    if view.host != "minio-share":
        return None
    path = item.file.path
    if PurePosixPath(path).suffix.lower() not in SHARE_LINT_EXT or len(item.data) > LINT_SIZE_LIMIT:
        return None
    text = item.data.decode("utf-8", errors="replace")
    hits = {m.group(0) for m in INTERNAL_LINK.finditer(text)
            if not any(allowed.lower() in m.group(0).lower() for allowed in view.allow_link)}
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

    def check(self, view: CommandView, items: "list[Material]") -> Refusal | None:
        for item in items:
            for rule in self.rules:
                refusal = rule(view, item)
                if refusal is not None:
                    return refusal
        return None
