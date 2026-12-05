"""node-exporter textfile for the service (AD-20).

The gauges carry no labels at all. The command metrics (story 1.5) carry ``state``, ``kind`` and
``host`` only, each from a closed set (anything else is ``unknown``): never an id, a slug, a path or
a token. ``CommandStats`` counts what the service answered in this process; Prometheus handles
resets, and the last-success gauge is seeded from the ledger so a restart does not look like a stall.
"""
from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path
from typing import Mapping

__all__ = [
    "HOSTS",
    "KINDS",
    "STATES",
    "CommandStats",
    "default_textfile_path",
    "remove_textfile",
    "render",
    "write_textfile",
]

UNKNOWN = "unknown"
STATES = frozenset({"published", "duplicate", "superseded", "rejected", "failed", "deleted", "absent"})
KINDS = frozenset({"page", "file", "folder", "video", "gallery"})
HOSTS = frozenset({"minio-projects", "minio-share", "minio-private", "r2-video"})
SUCCESS_STATES = frozenset({"published", "duplicate", "deleted"})

_GAUGES = (
    ("artifact_service_stream_bytes", "stream_bytes", "Bytes held by the BLOODBANK_COMMANDS stream."),
    ("artifact_service_stream_messages", "stream_messages", "Messages held by the BLOODBANK_COMMANDS stream."),
    ("artifact_service_outbox_pending", "outbox_pending", "Facts committed but not yet acknowledged by the bus."),
    ("artifact_service_dead_letters", "dead_letters", "Commands that exhausted their deliveries."),
    ("artifact_service_fake_storage", "fake_storage", "1 while the service runs against in-memory fake storage."),
    ("artifact_service_metrics_timestamp_seconds", "timestamp", "Unix time this file was written."),
)


def default_textfile_path(env: Mapping[str, str] | None = None) -> Path:
    override = (os.environ if env is None else env).get("ARTIFACT_SERVICE_TEXTFILE")
    if override:
        return Path(override).expanduser()
    return Path(os.path.expanduser("~/.local/state/node-exporter-textfile/artifact-service.prom"))


def _number(value: object) -> str | None:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return repr(int(value)) if float(value).is_integer() else repr(float(value))
    return None


def _closed(value: object, allowed: frozenset) -> str:
    return value if isinstance(value, str) and value in allowed else UNKNOWN


def _label(value: str) -> str:
    """A Prometheus label value: backslash, double quote and newline escaped."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class CommandStats:
    """Thread-safe counters of answered, non-replayed commands (``record``) and a snapshot."""

    def __init__(self, last_success: float | None = None) -> None:
        self._lock = threading.Lock()
        self._commands: dict[tuple[str, str, str], int] = {}
        self._seconds: dict[str, list[float]] = {}  # kind -> [sum, count]
        self._last_success = last_success

    def seed_last_success(self, when: float | None) -> None:
        """Start the last-success gauge from the ledger (never moves an observed one backwards)."""
        with self._lock:
            if when is not None and (self._last_success is None or when > self._last_success):
                self._last_success = when

    def record(self, state: object, kind: object, host: object, seconds: float, now: float) -> None:
        state = _closed(state, STATES)
        kind = _closed(kind, KINDS)
        host = _closed(host, HOSTS)
        with self._lock:
            key = (state, kind, host)
            self._commands[key] = self._commands.get(key, 0) + 1
            total = self._seconds.setdefault(kind, [0.0, 0])
            total[0] += max(float(seconds), 0.0)
            total[1] += 1
            if state in SUCCESS_STATES:
                self._last_success = now

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "commands": dict(self._commands),
                "command_seconds": {kind: (s, int(n)) for kind, (s, n) in self._seconds.items()},
                "last_success": self._last_success,
            }


def _render_commands(snapshot: dict) -> list[str]:
    lines: list[str] = []
    commands = snapshot.get("commands") or {}
    if commands:
        name = "artifact_service_commands_total"
        lines += [
            f"# HELP {name} Commands answered by this process, by terminal state, kind and host.",
            f"# TYPE {name} counter",
        ]
        for (state, kind, host), count in sorted(commands.items()):
            lines.append(
                f'{name}{{state="{_label(state)}",kind="{_label(kind)}",host="{_label(host)}"}} {int(count)}'
            )
    seconds = snapshot.get("command_seconds") or {}
    if seconds:
        name = "artifact_service_command_seconds"
        lines += [f"# HELP {name} Seconds spent handling answered commands, by kind.", f"# TYPE {name} summary"]
        for kind, (total, count) in sorted(seconds.items()):
            lines.append(f'{name}_sum{{kind="{_label(kind)}"}} {_number(round(total, 6))}')
            lines.append(f'{name}_count{{kind="{_label(kind)}"}} {int(count)}')
    last = _number(snapshot.get("last_success"))
    if last is not None:
        name = "artifact_service_last_success_timestamp"
        lines += [
            f"# HELP {name} Unix time of the newest published or duplicate answer.",
            f"# TYPE {name} gauge",
            f"{name} {last}",
        ]
    return lines


def render(snapshot: dict) -> str:
    """Prometheus text for a snapshot; a missing or None value omits that metric."""
    lines: list[str] = []
    for name, key, help_text in _GAUGES:
        value = _number(snapshot.get(key))
        if value is None:
            continue
        lines += [f"# HELP {name} {help_text}", f"# TYPE {name} gauge", f"{name} {value}"]
    lines += _render_commands(snapshot)
    return "\n".join(lines) + "\n" if lines else ""


def write_textfile(path: str | os.PathLike, text: str) -> None:
    """Write atomically (temp file in the same directory, then rename), mode 0644."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def remove_textfile(path: str | os.PathLike) -> None:
    """Delete the textfile (missing is fine): a stopped service reports nothing."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
