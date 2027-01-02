"""Base adapter interface for client-specific hook behavior.

The shared publisher (``core.publisher``) calls these methods to get
client-specific decisions at each orchestration step.  Subclasses override
what differs; defaults mirror the most common pattern across existing
publishers.
"""
from __future__ import annotations

import json
import hashlib
import math
import os
import select
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from core.session import SessionState, _now_iso

MAX_STDIN_BYTES = 64 * 1024
# A Stop/turn-end payload carries the agent's whole final reply. The CLI hands
# it to bb-hook (cap 1 MiB) and the hub re-serializes it with ensure_ascii, so
# the publisher must read well past 64 KiB or the JSON is cut mid-string,
# fails to parse and the event loses its session id as well as the reply.
MAX_TURN_PAYLOAD_BYTES = 4 * 1024 * 1024
# reply_text bound on bloodbank.conversation.turn.completed (the schema sets
# none; this keeps the CloudEvent well under the 1 MiB NATS/Dapr limits). The
# artifact sidecar scans at most 200k chars, so 128 KiB loses no fence a
# normal reply carries. Longer replies keep their head and set reply_truncated.
REPLY_TEXT_MAX_BYTES = 128 * 1024
# Transcript fallback: only ever read this much from the END of the file.
TRANSCRIPT_TAIL_BYTES = 512 * 1024
STDIN_READ_TIMEOUT = 0.5
MAX_DIAGNOSTIC_BYTES = 512


def read_stdin_text(
    stream: Any | None = None,
    *,
    max_bytes: int = MAX_STDIN_BYTES,
    timeout: float = STDIN_READ_TIMEOUT,
) -> str:
    """Read hook stdin with one byte/time budget.

    Real hook pipes are read from the file descriptor so a harness that never
    closes stdin cannot hold the agent. In-memory streams used by adapters/tests
    still get a bounded ``read(n)`` fallback.
    """
    stream = sys.stdin if stream is None else stream
    try:
        if stream.isatty():
            return ""
    except (AttributeError, OSError):
        pass

    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        raw = stream.read(max_bytes + 1)
        if isinstance(raw, bytes):
            data = raw[:max_bytes]
        else:
            data = str(raw).encode("utf-8", errors="replace")[:max_bytes]
        return data.decode("utf-8", errors="replace")

    deadline = time.monotonic() + max(0.0, timeout)
    chunks: list[bytes] = []
    size = 0
    while size < max_bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            readable, _, _ = select.select([fd], [], [], remaining)
        except (OSError, ValueError):
            break
        if not readable:
            break
        try:
            chunk = os.read(fd, min(8192, max_bytes - size))
        except OSError:
            break
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def reply_fields(text: Any, *, max_bytes: int = REPLY_TEXT_MAX_BYTES) -> dict[str, Any]:
    """The reply_text / reply_length (/ reply_truncated) keys for turn.completed.

    ``reply_length`` is the ORIGINAL UTF-8 byte length (same meaning as the
    hermes adapter). Returns ``{}`` for a missing or blank reply so an empty
    string never masquerades as a captured reply.
    """
    if not isinstance(text, str) or not text.strip():
        return {}
    encoded = text.encode("utf-8", errors="replace")
    out: dict[str, Any] = {"reply_length": len(encoded)}
    if len(encoded) > max_bytes:
        out["reply_text"] = encoded[:max_bytes].decode("utf-8", errors="ignore")
        out["reply_truncated"] = True
    else:
        out["reply_text"] = text
    return out


def last_assistant_text_from_transcript(
    path: Any, *, tail_bytes: int = TRANSCRIPT_TAIL_BYTES
) -> str | None:
    """Final assistant text of a Claude Code JSONL transcript, tail-read only.

    Used when the Stop payload lacks ``last_assistant_message`` (older Claude
    Code). Reads at most ``tail_bytes`` from the end, never the whole file,
    and returns None on any problem -- a hook must fail open.
    """
    try:
        if not isinstance(path, str) or not path.endswith(".jsonl"):
            return None
        p = Path(path)
        if not p.is_file():
            return None
        size = p.stat().st_size
        with p.open("rb") as fh:
            fh.seek(max(0, size - tail_bytes))
            chunk = fh.read(tail_bytes)
        lines = chunk.splitlines()
        if size > tail_bytes and lines:
            lines = lines[1:]  # first line is probably cut mid-record
        parts: list[str] = []
        for raw in reversed(lines):
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            kind = rec.get("type")
            if kind == "assistant":
                msg = rec.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                if isinstance(content, str):
                    texts = [content]
                elif isinstance(content, list):
                    texts = [b.get("text") for b in content
                             if isinstance(b, dict) and b.get("type") == "text"
                             and isinstance(b.get("text"), str)]
                else:
                    texts = []
                parts[:0] = [t for t in texts if t.strip()]
            elif kind in ("user", "system"):
                if parts:
                    break  # the turn's trailing assistant text is complete
                if kind == "user":
                    break  # nothing after the last user record: no reply
        text = "\n\n".join(parts).strip()
        return text or None
    except Exception:
        return None


def bounded_scalar(value: Any) -> str | int | float | bool | None:
    """Return a JSON scalar with bounded string representation, or ``None``."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if -(1 << 63) <= value < (1 << 63):
            return value
        value = str(value)
    elif isinstance(value, float):
        return value if math.isfinite(value) else None
    elif not isinstance(value, str):
        return None
    encoded = value.encode("utf-8", errors="replace")
    if len(encoded) <= MAX_DIAGNOSTIC_BYTES:
        return value
    return encoded[:MAX_DIAGNOSTIC_BYTES].decode("utf-8", errors="ignore") + "…"


class ClientAdapter:
    """Uniform interface for client-specific hook publisher behavior.

    Subclasses set the class-level attributes and override methods that differ
    from the defaults.  The shared publisher calls these in a fixed order;
    see ``core.publisher.run``.
    """

    name: str = ""
    source: str = ""
    producer: str = ""
    service: str = ""
    actor_base: dict[str, Any] = {}
    nats_client_name: str = "bloodbank-agent-hook"

    session_file: Path = Path("/dev/null")
    sessions_dir: Path | None = None
    error_log: Path | None = None

    default_map: dict[str, tuple[str, str]] = {}

    def native_session_id(self, payload: Any) -> str | None:
        """Native identity is stable across hooks and distinct across sessions."""
        if isinstance(payload, dict):
            for candidate in (payload, payload.get("extra"), payload.get("properties")):
                if not isinstance(candidate, dict):
                    continue
                for key in ("session_id", "sessionId", "sessionID", "thread_id", "threadId"):
                    value = candidate.get(key)
                    if isinstance(value, str) and value:
                        return value
        return os.environ.get("BB_HOOK_SESSION_ID") or None

    def get_session_path(self, payload: Any) -> Path:
        native_id = self.native_session_id(payload)
        if not native_id:
            return self.session_file
        # Hash avoids path traversal and keeps opaque native ids out of paths.
        digest = hashlib.sha256(native_id.encode("utf-8")).hexdigest()
        state = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
        return state / "33god/agent-hooks" / self.name / "sessions" / f"{digest}.json"

    def native_turn_id(self, payload: Any) -> str | None:
        """Use an explicit native turn identity when the CLI provides one."""
        if isinstance(payload, dict):
            for candidate in (payload, payload.get("extra"), payload.get("properties")):
                if isinstance(candidate, dict):
                    for key in ("turn_id", "turnId", "turnID"):
                        value = candidate.get(key)
                        if isinstance(value, str) and value:
                            return value
        return None

    @property
    def agent_dir(self) -> Path:
        """Directory containing the client's event_map.generated.json."""
        raise NotImplementedError

    def read_payload(self, argv: list[str]) -> Any:
        """Read the hook payload (stdin by default; subclasses may extend)."""
        if sys.stdin.isatty():
            return {}
        raw = read_stdin_text(max_bytes=MAX_TURN_PAYLOAD_BYTES)
        if not raw.strip():
            return {}
        try:
            out = json.loads(raw)
            return out if isinstance(out, dict) else {"raw": out}
        except json.JSONDecodeError:
            return {"raw": raw}

    def resolve_hook_name(self, argv: list[str], payload: Any) -> str | None:
        """Return the hook/event name from argv or payload, or None."""
        if len(argv) > 1 and argv[1].strip():
            return argv[1].strip()
        return None

    def skip_reason(self, ce_type: str, payload: Any) -> str | None:
        """Why this hook firing is no fact to publish, or None. Overridden where a CLI fires a hook for itself."""
        return None

    def attended(self) -> bool:
        """Whether this CLI says somebody is sitting at the session. Overridden where a CLI says so at all."""
        return False

    def should_reset_session(self, ce_type: str, hook_name: str) -> bool:
        """Whether to force a fresh session id for this event."""
        return ce_type == "bloodbank.agent.session.started"

    def correlation_for_native(self, native_id: str) -> str:
        try:
            return str(uuid.UUID(native_id))
        except (ValueError, AttributeError):
            return str(uuid.uuid5(uuid.NAMESPACE_URL, f"bloodbank:{self.name}:{native_id}"))

    def get_correlation_id(self, session: SessionState, payload: Any) -> str:
        """Use a schema-valid UUID while retaining native ids in event data."""
        return self.correlation_for_native(session.session_id)

    def get_causation_id(
        self,
        session: SessionState,
        ce_type: str,
        hook_name: str,
        correlation_id: str,
    ) -> str:
        """Causation ID for the envelope (defaults to session.last_event_id)."""
        if ce_type == "bloodbank.agent.session.started":
            return correlation_id
        return session.last_event_id or correlation_id

    def get_event_id(
        self, session: SessionState, ce_type: str, correlation_id: str
    ) -> str | None:
        """Event ID for the envelope (None = auto-generate UUID).

        Session-start events self-root by default (id == correlation_id).
        """
        if ce_type == "bloodbank.agent.session.started":
            return correlation_id
        return None

    def get_actor(self, payload: Any) -> dict[str, Any]:
        """Return the actor dict for the envelope (may be payload-aware)."""
        return dict(self.actor_base)

    def shape_data(
        self,
        session: SessionState,
        ce_type: str,
        hook_name: str,
        payload: Any,
        argv: list[str],
    ) -> dict[str, Any]:
        """Project the raw hook payload into the v1 schema's data shape."""
        return {"payload": payload}

    def shape_attention_alert(self, hook_name: str, payload: Any) -> dict[str, Any]:
        """Normalize one registry-declared native alert for Deckard.

        Session and pane come only from zellij's inherited environment. Payload
        fields remain optional diagnostics and are never attribution inputs.
        """
        raw = payload if isinstance(payload, dict) else {}
        data: dict[str, Any] = {
            "alert_kind": "attention",
            "source_event": bounded_scalar(hook_name),
            "zellij_pane_id": int(os.environ["ZELLIJ_PANE_ID"]),
            "zellij_session_name": os.environ["ZELLIJ_SESSION_NAME"],
        }
        optional = {
            "message": raw.get("message"),
            "permission_mode": raw.get("permission_mode")
            or raw.get("permissionMode"),
            "tool_name": raw.get("tool_name") or raw.get("toolName"),
            "working_directory": raw.get("cwd")
            or raw.get("working_directory")
            or raw.get("workingDirectory"),
        }
        for key, value in optional.items():
            bounded = bounded_scalar(value)
            if bounded not in (None, ""):
                data[key] = bounded
        return data

    def attention_event_id(self, payload: Any) -> str:
        """Return a unique envelope id; native hook ids are not cross-client stable."""
        return str(uuid.uuid4())

    def before_publish(
        self, session: SessionState, ce_type: str, payload: Any, argv: list[str]
    ) -> None:
        """Local state updates that must happen once an envelope was built."""

    def post_publish(
        self, session: SessionState, ce_type: str, payload: Any, argv: list[str]
    ) -> None:
        """Side effects after a successful publish (bump tool, archive, etc.)."""
        if ce_type == "bloodbank.agent.session.ended" and self.sessions_dir:
            session.archive(self.sessions_dir)

    def after_publish_attempt(
        self,
        session: SessionState,
        ce_type: str,
        payload: Any,
        argv: list[str],
        *,
        published: bool,
    ) -> None:
        """Side effects that should run even when hooks fail open."""

    def log(self, msg: str) -> None:
        """Log an error/debug message (fail-open; never raises)."""
        if self.error_log:
            try:
                self.error_log.parent.mkdir(parents=True, exist_ok=True)
                if self.error_log.exists() and self.error_log.stat().st_size > 1_048_576:
                    try:
                        self.error_log.rename(
                            self.error_log.with_suffix(self.error_log.suffix + ".1")
                        )
                    except OSError:
                        pass
                with self.error_log.open("a") as f:
                    f.write(f"{_now_iso()} [{os.getpid()}] {msg}\n")
            except OSError:
                pass
        if os.environ.get("BLOODBANK_DEBUG") == "true" or os.environ.get(
            "BLOODBANK_HOOK_VERBOSE"
        ):
            print(f"[bloodbank-{self.name}-hook] {msg}", file=sys.stderr)
