"""Content policy (AD-14), the one copy. Stdlib only.

``publish.py`` keeps its own ``guard()`` until story 5.5; this module is the canonical one. The
semantics are the same: ``REFUSE_FILES`` is matched against the basename of each file ``path``,
and ``KEY_MATERIAL`` is searched in the materialized bytes when they are under ``KEY_SCAN_LIMIT``.
The first file in manifest order wins, and for one file the credential-name rule runs before the
key-material rule.

The policy is a rule list every producer passes through: a rule is a callable
``(view, material) -> Refusal | None`` and ``ContentPolicy`` runs them in order. Story 2.3 adds
the share ``internal_link`` lint by appending one rule to ``DEFAULT_RULES``.

Messages carry the relative path only, never a byte of content.
"""
from __future__ import annotations

import re
from typing import Callable, Sequence

from .contract import CommandView
from .pipeline import Material, Refusal

__all__ = [
    "DEFAULT_RULES",
    "KEY_MATERIAL",
    "KEY_SCAN_LIMIT",
    "REFUSE_FILES",
    "ContentPolicy",
    "Rule",
    "credential_file",
    "key_material",
]

# Identical to publish.py (parity-tested while both exist).
REFUSE_FILES = re.compile(r"(^\.env($|\.)|\.pem$|\.key$|^id_(rsa|ed25519|ecdsa)|^credentials|\.s3cfg$|\.pgpass$)")
KEY_MATERIAL = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
KEY_SCAN_LIMIT = 5_000_000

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


DEFAULT_RULES: tuple[Rule, ...] = (credential_file, key_material)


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
