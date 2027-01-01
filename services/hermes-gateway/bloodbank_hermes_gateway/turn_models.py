"""Which models answered one turn, read from Hermes' own model calls (BB-31).

``data.model_override`` says what ``/model <route> --once`` did before the turn.
Hermes can still switch to a fallback model in the middle of the turn, so the
terminal fact also carries ``data.model_actual``: what Hermes really called and
who replied. The source is the hook Hermes fires around every model call; no log
is read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# The turn's first call already went to another model than the one asked for:
# Hermes was still on its fallback, or could not start the requested one.
BEFORE_FIRST_CALL = "before_first_call"
EMPTY_RESPONSE = "empty_response"
UNKNOWN = "unknown"


def _text(value: Any) -> str:
    return value.strip()[:200] if isinstance(value, str) else ""


def same_model(one: str, other: str) -> bool:
    """Hermes may keep a route as given, without its provider prefix, or respelled."""

    a, b = (re.sub(r"[^a-z0-9/]+", "-", name.lower()) for name in (one, other))
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)


@dataclass
class TurnModels:
    requested: str = ""
    # Runs of consecutive replies by one model, in the order they came: the last
    # one wrote the end of the turn.
    answered: list[dict[str, Any]] = field(default_factory=list)
    fallbacks: list[dict[str, str]] = field(default_factory=list)
    _route: tuple[str, str] | None = None
    _why: str = UNKNOWN

    def call_started(self, payload: dict[str, Any]) -> None:
        route = (_text(payload.get("model")), _text(payload.get("provider")))
        if not route[0]:
            return
        if self._route is None:
            if self.requested and not same_model(self.requested, route[0]):
                self._switched((self.requested, ""), route, BEFORE_FIRST_CALL)
        elif route != self._route:
            self._switched(self._route, route, self._why)
        self._route = route
        self._why = UNKNOWN

    def call_failed(self, payload: dict[str, Any]) -> None:
        self._why = _text(payload.get("reason")) or UNKNOWN

    def call_answered(self, payload: dict[str, Any]) -> None:
        model, provider = _text(payload.get("model")), _text(payload.get("provider"))
        if not (payload.get("assistant_content_chars") or payload.get("assistant_tool_call_count")):
            self._why = EMPTY_RESPONSE
            return
        if not model:
            return
        reply = {"model": model, **({"provider": provider} if provider else {})}
        reported = _text(payload.get("response_model"))
        if reported and not same_model(model, reported):
            reply["reported_model"] = reported
        last = self.answered[-1] if self.answered else None
        if last is not None and {k: v for k, v in last.items() if k != "calls"} == reply:
            last["calls"] += 1
        else:
            self.answered.append({**reply, "calls": 1})

    def _switched(self, old: tuple[str, str], new: tuple[str, str], reason: str) -> None:
        self.fallbacks.append({
            "from": old[0], **({"from_provider": old[1]} if old[1] else {}),
            "to": new[0], **({"to_provider": new[1]} if new[1] else {}),
            "reason": reason,
        })

    def as_data(self) -> dict[str, Any] | None:
        """``data.model_actual``, or None for a turn that called no model."""

        if self._route is None:
            return None
        return {
            **({"requested": self.requested} if self.requested else {}),
            "answered": [dict(reply) for reply in self.answered],
            "fallback": bool(self.fallbacks),
            **({"fallbacks": [dict(item) for item in self.fallbacks]} if self.fallbacks else {}),
        }
