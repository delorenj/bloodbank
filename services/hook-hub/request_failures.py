"""Payload-free record of hook requests the hub could not parse or dispatch.

Before this existed a malformed or oversized request was logged as the bare
exception class and answered with exit 0, so a lost tool.completed left no
trace beyond one log line (1.7% of claude tool calls over 7 days). Every such
request now leaves a record here and a counter on /status.

A record holds NO payload bytes: cli, native, role, reason, byte size and a
timestamp. The journal is a bounded JSONL file next to the hub log; counters
resume from it after a restart so /status keeps showing the loss.
"""
from __future__ import annotations

import json
import re
import threading
import time
from collections import Counter
from pathlib import Path

MAX_FILE_BYTES = 1 << 20
_NAME = r'"{}"\s*:\s*"([A-Za-z0-9_.\-]{{1,64}})"'
_CLI = re.compile(_NAME.format("cli").encode())
_NATIVE = re.compile(_NAME.format("native").encode())


def sniff(head: bytes) -> tuple[str, str]:
    """cli/native from the first bytes of a request that would not parse.

    The client serialises `cli` and `native` right after `v`, so the head of an
    oversized or truncated frame still names them. Returns "" when absent.
    """
    head = head[:512]
    cli, native = _CLI.search(head), _NATIVE.search(head)
    return (cli.group(1).decode() if cli else "", native.group(1).decode() if native else "")


class RequestFailures:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.since_start = 0
        self.by_reason: Counter[str] = Counter()
        self.by_cli: Counter[str] = Counter()
        self.last: dict | None = None
        self.recorded = self._count_existing()

    def _files(self) -> list[Path]:
        return [self.path.with_suffix(self.path.suffix + ".1"), self.path]

    def _count_existing(self) -> int:
        total = 0
        for file in self._files():
            try:
                with file.open("rb") as fh:
                    total += sum(1 for _ in fh)
            except OSError:
                pass
        return total

    def record(self, *, reason: str, size: int, cli: str = "", native: str = "",
               role: str | None = None) -> dict:
        row = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "reason": reason,
               "cli": cli or None, "native": native or None, "role": role or None,
               "bytes": int(size)}
        with self._lock:
            self.since_start += 1
            self.recorded += 1
            self.by_reason[reason] += 1
            self.by_cli[cli or "unknown"] += 1
            self.last = row
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size > MAX_FILE_BYTES:
                    self.path.replace(self.path.with_suffix(self.path.suffix + ".1"))
                with self.path.open("a") as fh:
                    fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            except OSError:
                pass                      # the counters still carry it
        return row

    def summary(self) -> dict:
        with self._lock:
            return {"since_start": self.since_start, "recorded": self.recorded,
                    "by_reason": dict(self.by_reason), "by_cli": dict(self.by_cli),
                    "last": self.last}
