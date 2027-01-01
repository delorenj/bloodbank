"""One ``messaging.<platform>.received`` fact per chat message a person sends a Hermes bot (BB-50).

Hermes calls ``pre_gateway_dispatch`` once for every external message, slash commands and messages typed into a
running turn included, on the gateway's own event loop. So the callback only copies plain values and hands them to
one background thread, which builds and publishes the fact. It never blocks, never raises and never changes what
happens to the message.

The reply is not published here: its text is already stored once, in ``conversation.turn.completed``.
"""

from __future__ import annotations

import logging
import os
import queue
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .contract import _UUID_NAMESPACE, validate_fact

logger = logging.getLogger(__name__)

# The chat platforms with a declared messaging.<platform>.received type. Others (bloodbank commands, webhooks,
# email, which target-watch publishes) are not chat messages to a bot.
PLATFORMS = frozenset({"google_chat", "slack", "teams", "telegram", "whatsapp"})
QUEUE_MAX = 1000
# Waits between attempts while the bus is away. Hermes keeps the message whatever happens here.
RETRY_DELAYS_S = (1.0, 5.0, 30.0, 120.0)


@dataclass(frozen=True)
class Inbound:
    platform: str
    profile: str
    cwd: str
    text: str
    chat_id: str
    topic_id: str
    user_id: str
    user_name: str
    bot_username: str
    message_id: str
    edit_revision: str
    sent_at: datetime


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _bot_username(event: Any) -> str:
    try:
        return _text(event.raw_message.get_bot().username)
    except Exception:  # only Telegram's message object knows its bot, and only once the bot is connected
        return ""


def _snapshot(event: Any) -> Inbound | None:
    source = getattr(event, "source", None)
    platform = _text(getattr(getattr(source, "platform", None), "value", getattr(source, "platform", None)))
    message_id = _text(getattr(event, "message_id", None))
    chat_id = _text(getattr(source, "chat_id", None))
    if platform not in PLATFORMS or getattr(event, "internal", False) or not message_id or not chat_id:
        return None
    from hermes_cli.plugin_session import session_cwd
    from hermes_cli.profiles import get_active_profile_name

    return Inbound(
        platform=platform,
        profile=_text(getattr(source, "profile", None)) or get_active_profile_name(),
        cwd=session_cwd(),
        text=_text(getattr(event, "text", None)),
        chat_id=chat_id,
        topic_id=_text(getattr(source, "thread_id", None)),
        user_id=_text(getattr(source, "user_id", None)),
        user_name=_text(getattr(source, "user_name", None)),
        bot_username=_bot_username(event),
        message_id=message_id,
        edit_revision=_text(getattr(event, "edit_revision", None)),
        sent_at=getattr(event, "timestamp", None) or datetime.now(timezone.utc),
    )


def received_event(inbound: Inbound) -> dict[str, Any]:
    """The fact for one message. The same message always gets the same event id."""
    hooks = Path(__file__).resolve().parents[2] / "agent-hooks"
    if str(hooks) not in sys.path:
        sys.path.insert(0, str(hooks))
    from core import opt_out, secret_scrub
    from core.envelope import build_envelope

    text = inbound.text
    if opt_out.opted_out(inbound.cwd):
        text = opt_out.REDACTED
    thread_id = f"{inbound.chat_id}:{inbound.topic_id}" if inbound.topic_id else inbound.chat_id
    event_id = str(uuid.uuid5(_UUID_NAMESPACE, "|".join((
        "messaging.received", inbound.platform, inbound.profile, inbound.chat_id, inbound.message_id,
        inbound.edit_revision))))
    sender = {"handle": inbound.user_id or inbound.chat_id}
    if inbound.user_name:
        sender["display_name"] = inbound.user_name
    sent_at = inbound.sent_at.astimezone(timezone.utc)  # a naive time is Hermes's own local clock
    envelope = build_envelope(
        ce_type=f"bloodbank.messaging.{inbound.platform}.received",
        source="urn:33god:service:bloodbank-hermes-gateway",
        producer=f"hermes-agent:{inbound.profile}",
        service="bloodbank-hermes-gateway",
        actor={"type": "service", "agent_id": "bloodbank.service.hermes-gateway"},
        correlation_id=event_id,
        causation_id=event_id,
        event_id=event_id,
        ordering_key=f"messaging:{inbound.platform}:{thread_id}",
        data={
            "schema_version": 1,
            "direction": "inbound",
            "sender": sender,
            "recipient": {
                "handle": f"@{inbound.bot_username}" if inbound.bot_username else inbound.profile,
                "display_name": inbound.profile,
            },
            "content": {"text": secret_scrub.scrub_text(text, set()), "format": "plain"},
            "received_at": sent_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            # Every bot numbers its chats from 1, so the native id alone would name two messages.
            "message_id": f"{inbound.profile}:{inbound.chat_id}:{inbound.message_id}",
            "thread_id": thread_id,
        },
    )
    validate_fact(envelope)
    return envelope


def publish(envelope: dict[str, Any]) -> None:
    import json

    from core.nats_publish import publish_stored

    publish_stored(envelope["subject"], json.dumps(envelope).encode("utf-8"),
                   client_name="bloodbank-hermes-inbound", msg_id=envelope["id"])


class Publisher:
    """One daemon thread behind a bounded queue, so a bus that is away never holds up a chat or a gateway stop."""

    def __init__(self, maxsize: int = QUEUE_MAX) -> None:
        self._queue: queue.Queue[Inbound] = queue.Queue(maxsize=maxsize)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def put(self, inbound: Inbound) -> None:
        try:
            self._queue.put_nowait(inbound)
        except queue.Full:
            logger.warning("messaging.%s.received not published: %d messages already wait for the bus",
                           inbound.platform, self._queue.maxsize)
            return
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="bloodbank-inbound", daemon=True)
                self._thread.start()

    def join(self) -> None:
        self._queue.join()

    def _run(self) -> None:
        while True:
            inbound = self._queue.get()
            try:
                self._send(inbound)
            except Exception as exc:  # a message that cannot be a fact must not stop the next one
                logger.warning("messaging.%s.received not published (%s)", inbound.platform, type(exc).__name__)
            finally:
                self._queue.task_done()

    @staticmethod
    def _send(inbound: Inbound) -> None:
        envelope = received_event(inbound)
        for delay in (*RETRY_DELAYS_S, None):
            try:
                return publish(envelope)
            except (OSError, RuntimeError):
                if delay is None:
                    raise
                time.sleep(delay)


_publisher = Publisher()


def pre_gateway_dispatch(event: Any = None, **_: Any) -> None:
    if os.environ.get("BLOODBANK_ENABLED", "true").strip().lower() != "true":
        return
    try:
        inbound = _snapshot(event)
        if inbound is not None:
            _publisher.put(inbound)
    except Exception as exc:  # the message itself matters more than its copy on the bus
        logger.warning("messaging.received not published (%s)", type(exc).__name__)
