"""In-memory stand-ins for storage, verification and policy (story 1.3).

The live bus runtime runs against these behind an explicit flag until real MinIO arrives
(story 1.4) and policy arrives (story 1.5). Nothing here persists: a restart forgets every
object, while the fake-storage sqlite (kept apart so the real ledger never holds a fake row)
still says ``published``. A resend after a restart is therefore answered ``duplicate`` for
bytes that are gone; that is acceptable for a fake and impossible with real storage.
"""
from __future__ import annotations

import hashlib
import threading

from .contract import CommandView
from .pipeline import Material, Refusal

__all__ = ["AllowAllPolicy", "MemoryStore", "MemoryVerifier"]


class MemoryStore:
    def __init__(self) -> None:
        self._objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self._lock = threading.Lock()

    def put(self, host: str, key: str, data: bytes, content_type: str) -> None:
        with self._lock:
            self._objects[(host, key)] = (bytes(data), content_type)

    def list_keys(self, host: str, prefix: str) -> list[str]:
        with self._lock:
            return sorted(k for (h, k) in self._objects if h == host and k.startswith(prefix))

    def delete(self, host: str, key: str) -> None:
        with self._lock:
            self._objects.pop((host, key), None)

    def get(self, host: str, key: str) -> bytes | None:
        with self._lock:
            found = self._objects.get((host, key))
        return found[0] if found else None


class MemoryVerifier:
    """sha256 of the bytes the store holds (the real verifier reads anonymous https in 1.4)."""

    def __init__(self, store: MemoryStore) -> None:
        self._store = store

    def sha256(self, host: str, key: str) -> str | None:
        data = self._store.get(host, key)
        return hashlib.sha256(data).hexdigest() if data is not None else None


class AllowAllPolicy:
    """Content policy arrives in story 1.5; until then nothing is refused."""

    def check(self, view: CommandView, items: "list[Material]") -> Refusal | None:
        return None
