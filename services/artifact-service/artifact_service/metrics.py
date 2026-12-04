"""node-exporter textfile for the service (AD-20, the story 1.3 subset).

Gauges carry no labels at all: never an id, a slug or a token. The commands/seconds metrics
arrive with story 1.5.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Mapping

__all__ = ["default_textfile_path", "remove_textfile", "render", "write_textfile"]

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


def render(snapshot: dict) -> str:
    """Prometheus text for a snapshot; a missing or None value omits that gauge."""
    lines: list[str] = []
    for name, key, help_text in _GAUGES:
        value = _number(snapshot.get(key))
        if value is None:
            continue
        lines += [f"# HELP {name} {help_text}", f"# TYPE {name} gauge", f"{name} {value}"]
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
