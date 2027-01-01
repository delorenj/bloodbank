"""Bloodbank command validation, profile routing, and lifecycle envelopes.

This module deliberately has no Hermes or NATS imports.  It is the fail-closed
boundary between an untrusted broker message and the Hermes gateway adapter.
"""

from __future__ import annotations

import json
import logging
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

logger = logging.getLogger(__name__)




@dataclass(frozen=True)
class LaneSpec:
    """One command delivery lane: a command type, its subject and a lane name.

    The lanes carry the same ``data`` payload.  They differ only in which
    durable consumer (and therefore which in-flight slots) they are delivered
    through, so a human-facing command is never queued behind batch work.
    """

    name: str
    command_type: str
    subject: str


BATCH = LaneSpec(
    "batch",
    "bloodbank.agent.invocation.start",
    "bloodbank.cmd.agent.invocation.start",
)
INTERACTIVE = LaneSpec(
    "interactive",
    "bloodbank.agent.invocation.invoke",
    "bloodbank.cmd.agent.invocation.invoke",
)
FEEDBACK = LaneSpec("feedback", "bloodbank.review.feedback.send", "bloodbank.cmd.review.feedback.send")
# BB-77 operator stop. A control lane, not an invocation lane: its own small
# durable so a stop never waits behind the slots or the conversation lock of the
# turn it is stopping.
CANCEL = LaneSpec(
    "cancel",
    "bloodbank.agent.invocation.cancel",
    "bloodbank.cmd.agent.invocation.cancel",
)
# LANES is the historical invocation-lane registry; feedback is a separate opt-in
# adapter binding, not an invocation command alias.
LANES = {lane.name: lane for lane in (BATCH, INTERACTIVE)}

# The batch lane is the original single lane; keep these importable.
COMMAND_TYPE = BATCH.command_type
COMMAND_SUBJECT = BATCH.subject
COMMAND_STREAM = "BLOODBANK_COMMANDS"
EVENT_STREAM = "BLOODBANK_EVENTS"

TURN_STARTED = "bloodbank.conversation.turn.started"
INVOCATION_QUEUED = "bloodbank.agent.invocation.queued"
# invocation.failed error_code: the command was claimed (queued) and refused
# before any turn started.
REJECTED_PRE_START_CODE = "rejected_pre_start"
INVOCATION_STARTED = "bloodbank.agent.invocation.started"
INVOCATION_COMPLETED = "bloodbank.agent.invocation.completed"
INVOCATION_FAILED = "bloodbank.agent.invocation.failed"
# error_code stamped on invocation.failed when a lane's per-turn wall clock
# expired and the gateway stopped the Hermes turn.
TURN_TIMEOUT_CODE = "turn_timeout"
# timeout_source of a turn_timeout whose turn had detached at the lane limit
# and was still running at the lane's detached ceiling.
DETACHED_CEILING_SOURCE = "detached_ceiling"
TURN_COMPLETED = "bloodbank.conversation.turn.completed"
# invocation.failed error_code when an operator's agent.invocation.cancel
# stopped the turn (or closed it before dispatch).
CANCELLED_BY_OPERATOR_CODE = "cancelled_by_operator"
# The typed answer to a cancel that had nothing to stop.
INVOCATION_CANCEL_REJECTED = "bloodbank.agent.invocation.cancel_rejected"
CANCEL_REJECTION_REASONS = ("already_terminal", "unknown_invocation", "unknown_target")
CANCEL_REASON_MAX_CHARS = 200
MESSAGE_APPENDED = "bloodbank.conversation.message.appended"
# One interim assistant message ("I'll check the board first.") of a running
# command turn: what the agent said it is doing, while the human waits.
INVOCATION_PROGRESSED = "bloodbank.agent.invocation.progressed"
# A running turn outlived its lane's wall clock and gave its slot back instead
# of being stopped (extra.interactive.detach_on_timeout). Not terminal.
INVOCATION_DETACHED = "bloodbank.agent.invocation.detached"
PROGRESS_TEXT_MAX_CHARS = 500

_UUID_NAMESPACE = uuid.UUID("633de934-f359-50f8-978f-3ef4ebbdac69")
_RFC3339 = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
# Keep registry identities aligned with the fleet's canonical slug shape:
# lowercase ASCII alphanumerics and dashes, with no leading/trailing dash.
# Registry keys are evidence, not user input, so noncanonical spellings must
# invalidate the snapshot rather than be silently normalized into an identity.
_CANONICAL_AGENT_ID = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
# data.model: one Hermes model route for this turn only ("automaticai/auto/fast",
# "automaticai/personal/claude-sonnet-5.5"). It becomes the argument of an
# internal `/model <route> --once`, so it is one token: no whitespace (no extra
# flags such as --global), no leading "-" or "/".
_MODEL_ROUTE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")


def cancel_command_id(invocation_id: str) -> str:
    """The conventional command_id of an operator cancel of ``invocation_id``.

    Deterministic, so a double click or a retry of the same stop carries the
    same command_id and the gateway dedupes it to one stop."""

    return str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"bloodbank:agent.invocation.cancel:{invocation_id}")
    )


def cancel_target_key(cancel: dict[str, Any]) -> str:
    """What a cancel command asks to stop, as one stable key.

    A repeat of the same cancel (a new envelope id and time, the same
    command_id) has the same key and is deduplicated; a command_id reused for a
    different target does not."""

    import hashlib

    data = cancel["data"]
    payload = json.dumps(
        [
            str(data.get("target_agent_id") or "").strip(),
            data.get("invocation_id"),
            data.get("target_correlationid"),
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class CommandInvalid(ValueError):
    """The broker message is poison and must be terminally acknowledged."""


class RouteInvalid(CommandInvalid):
    """The requested target cannot safely resolve to a Hermes profile."""


class RegistryInvalid(RuntimeError):
    """The configured fleet registry cannot be read safely."""


def _nonempty_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CommandInvalid(f"{field} must be a non-empty string")
    return value.strip()


def _uuid_string(value: Any, field: str) -> str:
    text = _nonempty_string(value, field)
    try:
        uuid.UUID(text)
    except (ValueError, AttributeError) as exc:
        raise CommandInvalid(f"{field} must be an RFC 4122 UUID") from exc
    return text


def _positive_number(value: Any) -> bool:
    """True for a finite number > 0 (a JSON bool is not a number here)."""

    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _timestamp(value: Any) -> str:
    text = _nonempty_string(value, "time")
    if not _RFC3339.fullmatch(text):
        raise CommandInvalid("time must be an RFC 3339 timestamp")
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise CommandInvalid("time must be an RFC 3339 timestamp") from exc
    return text


def decode_command(
    payload: bytes, *, max_bytes: int = 262_144, lane: LaneSpec = BATCH
) -> dict[str, Any]:
    """Decode and validate the canonical invocation command envelope.

    ``lane`` selects the command type the envelope must carry: a ``start``
    envelope delivered on the interactive subject (or the reverse) is poison.

    The canonical schema permits a null prompt because it describes the wire
    family.  This consumer needs executable content, so an empty/null prompt is
    terminally invalid at this adapter boundary.
    """

    if not isinstance(payload, bytes):
        raise CommandInvalid("payload must be bytes")
    if len(payload) > max_bytes:
        raise CommandInvalid(f"payload exceeds max_command_bytes ({max_bytes})")
    try:
        envelope = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CommandInvalid("payload must be UTF-8 JSON") from exc
    if not isinstance(envelope, dict):
        raise CommandInvalid("envelope must be a JSON object")

    required_strings = (
        "id",
        "source",
        "type",
        "time",
        "correlationid",
        "producer",
        "service",
        "domain",
        "kind",
        "command_id",
        "idempotency_key",
        "delivery",
    )
    for field in required_strings:
        _nonempty_string(envelope.get(field), field)

    if envelope.get("specversion") != "1.0":
        raise CommandInvalid("specversion must be '1.0'")
    if envelope["type"] != lane.command_type:
        raise CommandInvalid(f"type must be {lane.command_type!r}")
    if lane == FEEDBACK:
        # Validation runs on the actual command before projecting any prompt.
        # A copied/type-shaped payload or a missing schema is not executable.
        import sys
        hooks = Path(__file__).resolve().parents[2] / "agent-hooks"
        if str(hooks) not in sys.path:
            sys.path.insert(0, str(hooks))
        from core.validate import validate_envelope
        try:
            validate_envelope(envelope)
        except (ValueError, RuntimeError, OSError) as exc:
            raise CommandInvalid(f"invalid frozen feedback ({type(exc).__name__})") from exc
        return envelope
    if envelope["kind"] != "command":
        raise CommandInvalid("kind must be 'command'")
    if envelope["domain"] != "agent":
        raise CommandInvalid("domain must be 'agent'")
    if envelope["delivery"] != "single_consumer":
        raise CommandInvalid("delivery must be 'single_consumer'")
    if envelope.get("datacontenttype", "application/json") != "application/json":
        raise CommandInvalid("datacontenttype must be 'application/json'")

    _uuid_string(envelope["id"], "id")
    _uuid_string(envelope["correlationid"], "correlationid")
    _uuid_string(envelope["command_id"], "command_id")
    causation = envelope.get("causationid")
    if causation is not None:
        _uuid_string(causation, "causationid")
    _timestamp(envelope["time"])

    actor = envelope.get("actor")
    if not isinstance(actor, dict):
        raise CommandInvalid("actor must be an object")
    _nonempty_string(actor.get("type"), "actor.type")
    _nonempty_string(actor.get("agent_id"), "actor.agent_id")

    data = envelope.get("data")
    if not isinstance(data, dict):
        raise CommandInvalid("data must be an object")
    _nonempty_string(data.get("target_agent_id"), "data.target_agent_id")
    if lane == CANCEL:
        _cancel_data(data)
    else:
        _invocation_data(data)

    expected_schema = f"apicurio://holyfields/{lane.command_type}/versions/1"
    if "dataschema" in envelope and envelope["dataschema"] != expected_schema:
        raise CommandInvalid(f"dataschema must be {expected_schema!r}")
    expected_ref = f"{lane.command_type}.v1"
    if "schemaref" in envelope and envelope["schemaref"] != expected_ref:
        raise CommandInvalid(f"schemaref must be {expected_ref!r}")

    return envelope


def _cancel_data(data: dict[str, Any]) -> None:
    """agent.invocation.cancel: a target and at least one handle on the invocation."""

    invocation_id = data.get("invocation_id")
    correlation = data.get("target_correlationid")
    if invocation_id is None and correlation is None:
        raise CommandInvalid(
            "data.invocation_id or data.target_correlationid is required"
        )
    if invocation_id is not None:
        _uuid_string(invocation_id, "data.invocation_id")
    if correlation is not None:
        _uuid_string(correlation, "data.target_correlationid")
    reason = data.get("reason")
    if reason is not None and (
        not isinstance(reason, str) or len(reason) > CANCEL_REASON_MAX_CHARS
    ):
        raise CommandInvalid(
            f"data.reason must be null or a string of at most {CANCEL_REASON_MAX_CHARS} characters"
        )


def _invocation_data(data: dict[str, Any]) -> None:
    _nonempty_string(data.get("prompt"), "data.prompt")
    for field in ("thread_id", "turn_id"):
        value = data.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise CommandInvalid(f"data.{field} must be null or a non-empty string")
    context = data.get("context")
    if context is not None and not isinstance(context, dict):
        raise CommandInvalid("data.context must be null or an object")
    deadline = data.get("deadline_seconds")
    if deadline is not None and not _positive_number(deadline):
        raise CommandInvalid("data.deadline_seconds must be null or a positive number")
    model = data.get("model")
    if model is not None and (
        not isinstance(model, str) or _MODEL_ROUTE.fullmatch(model) is None
    ):
        raise CommandInvalid(
            "data.model must be null or one model route (letters, digits and . _ : / @ + -, "
            "no spaces, at most 200 characters, not starting with - or /)"
        )


class ProfileResolver:
    """Resolve an external agent ID to one existing Hermes profile."""

    def __init__(
        self,
        *,
        target_profiles: Mapping[str, str] | None,
        fleet_registry: Path,
        allow_direct_profile_targets: bool,
        normalize_profile_name: Callable[[str], str],
        validate_profile_name: Callable[[str], Any],
        profile_exists: Callable[[str], bool],
    ) -> None:
        self.target_profiles = dict(target_profiles or {})
        self.fleet_registry = fleet_registry
        self.allow_direct_profile_targets = allow_direct_profile_targets
        self.normalize_profile_name = normalize_profile_name
        self.validate_profile_name = validate_profile_name
        self.profile_exists = profile_exists

    def _fleet_mapping(self) -> tuple[dict[str, str], frozenset[str]]:
        if not self.fleet_registry.exists():
            raise RegistryInvalid("fleet registry is missing")
        try:
            parsed = yaml.safe_load(self.fleet_registry.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise RegistryInvalid("fleet registry is unreadable or invalid") from exc
        if not isinstance(parsed, dict):
            raise RegistryInvalid("fleet registry root must be a mapping")
        schema_version = parsed.get("schema_version")
        if type(schema_version) is not int or schema_version != 1:
            raise RegistryInvalid("fleet registry schema_version must be exactly 1")
        if "agents" not in parsed or not isinstance(parsed["agents"], dict):
            raise RegistryInvalid("fleet registry agents must be a mapping")
        mapping: dict[str, str] = {}
        registered_targets: set[str] = set()
        for agent_id, metadata in parsed["agents"].items():
            if not isinstance(agent_id, str) or not agent_id.strip():
                raise RegistryInvalid(
                    "fleet registry agent identifiers must be non-empty strings"
                )
            normalized_agent_id = agent_id.strip().lower()
            if (
                agent_id != normalized_agent_id
                or _CANONICAL_AGENT_ID.fullmatch(agent_id) is None
            ):
                raise RegistryInvalid(
                    "fleet registry agent identifiers must be canonical lowercase slugs"
                )
            registered_targets.add(agent_id)
            if not isinstance(metadata, dict):
                raise RegistryInvalid(
                    f"fleet registry metadata for {agent_id!r} must be a mapping"
                )
            profile = metadata.get("profile_name")
            bloodbank = metadata.get("bloodbank")
            if (
                isinstance(profile, str)
                and profile.strip()
                and isinstance(bloodbank, dict)
                and registry_bloodbank_enabled(agent_id, bloodbank)
                and bloodbank.get("gateway_scope") == "fleet"
                and bloodbank.get("target_agent_id") == agent_id
            ):
                mapping[agent_id] = profile.strip()
        return mapping, frozenset(registered_targets)

    def resolve(self, target_agent_id: str) -> str:
        target = _nonempty_string(target_agent_id, "data.target_agent_id")
        mapped = self.target_profiles.get(target)
        if mapped is None:
            fleet_mapping, registered_targets = self._fleet_mapping()
            mapped = fleet_mapping.get(target)
            if mapped is None and target in registered_targets:
                raise RouteInvalid(
                    f"target_agent_id {target!r} is registry-defined but not eligible"
                )

        if mapped is None and self.allow_direct_profile_targets:
            normalized_direct = self.normalize_profile_name(target)
            if normalized_direct == target and self.profile_exists(target):
                mapped = target

        if mapped is None:
            raise RouteInvalid(
                f"target_agent_id {target!r} has no configured profile route"
            )
        if not isinstance(mapped, str) or not mapped.strip():
            raise RouteInvalid(f"target_agent_id {target!r} maps to an invalid profile")

        normalized = self.normalize_profile_name(mapped.strip())
        try:
            self.validate_profile_name(normalized)
        except Exception as exc:
            raise RouteInvalid(
                f"target_agent_id {target!r} maps to an invalid profile"
            ) from exc
        if not self.profile_exists(normalized):
            raise RouteInvalid(f"target_agent_id {target!r} maps to a missing profile")
        return normalized


    def resolve_feedback_target(self, target_agent_id: str) -> str:
        """Resolve the feedback lane only through the fleet registry.

        ``target_profiles`` and direct-profile targets are documented generic
        lane overrides. A frozen feedback submission is not generic work: its
        recipient must exist, be explicitly eligible, and resolve to the exact
        pilot profile even when one of those escape hatches is configured.
        """

        target = _nonempty_string(target_agent_id, "data.target_agent_id")
        mapping, registered = self._fleet_mapping()
        if target not in registered:
            raise RouteInvalid(
                f"feedback recipient {target!r} is absent from the fleet registry"
            )
        mapped = mapping.get(target)
        if mapped is None:
            raise RouteInvalid(
                f"feedback recipient {target!r} is registry-defined but not eligible"
            )
        normalized = self.normalize_profile_name(mapped.strip())
        try:
            self.validate_profile_name(normalized)
        except Exception as exc:
            raise RouteInvalid(
                f"feedback recipient {target!r} maps to an invalid profile"
            ) from exc
        if not self.profile_exists(normalized):
            raise RouteInvalid(
                f"feedback recipient {target!r} maps to a missing profile"
            )
        if normalized != "green-in-between-pm" or target != "green-in-between-pm":
            raise RouteInvalid("feedback requires the exact green-in-between-pm registry route")
        override = self.target_profiles.get(target)
        if override is not None and override != normalized:
            raise RouteInvalid("feedback static route conflicts with the registry recipient")
        return normalized


def registry_bloodbank_enabled(agent_id: str, bloodbank: Mapping[str, Any]) -> bool:
    """Return the effective activation of one registry row's Bloodbank block.

    No key means enabled: an ABSENT ``bloodbank.enabled`` activates the row.
    An explicit ``false`` quarantines it and an explicit ``true`` enables it.
    A present value that is not a YAML boolean (``"true"``, ``yes`` parsed as a
    string, ``null``, ``1``) is invalid: the row is treated as disabled and the
    gateway logs a loud error naming the field, so a typo never silently
    widens or narrows dispatch.
    """
    if "enabled" not in bloodbank:
        return True
    value = bloodbank["enabled"]
    if value is True or value is False:
        return value
    logger.error(
        "fleet registry agents.%s.bloodbank.enabled must be a strict YAML "
        "boolean (got %s); treating the agent as disabled",
        agent_id,
        type(value).__name__,
    )
    return False

def default_thread_id(lane: str, correlation_id: str, command_id: str) -> str:
    """The Hermes session a command lands in when it names no ``data.thread_id``.

    A batch command (Krebs dispatch, review and triage turns, the n8n Fleet node)
    is a self-contained turn: its prompt carries every fact it needs, and one
    ticket reuses one correlation id for its whole life. Keyed on the correlation
    id, every turn and every retry for a ticket appended to one Hermes session
    that nothing ever ends, and Hermes' gateway no longer rotates conversations
    on a timer. Sessions grew past 100K tokens, then no model route could take
    them (429 ``free_pool_context_too_small``) and the ticket stayed failed
    forever. So a batch turn without a thread gets a session of its own, keyed
    on its command id (a redelivery of the same command still resumes its own
    partial transcript). Interactive and feedback commands are conversations,
    so they keep the per-correlation thread. A producer that wants continuity
    sends ``data.thread_id``."""

    if lane == BATCH.name:
        return f"bloodbank:{correlation_id}:{command_id}"
    return f"bloodbank:{correlation_id}"


@dataclass(frozen=True)
class Invocation:
    envelope: dict[str, Any]
    profile: str
    target_agent_id: str
    prompt: str
    thread_id: str
    turn_id: str
    invocation_id: str
    lane: str = BATCH.name
    # data.model: the model route this turn alone runs on (None = the profile's).
    model: str | None = None

    @classmethod
    def from_envelope(
        cls, envelope: dict[str, Any], profile: str, lane: str = BATCH.name
    ) -> "Invocation":
        data = envelope["data"]
        if envelope["type"] == FEEDBACK.command_type:
            from core.review_feedback import invocation_data
            data = invocation_data(envelope)
        command_id = envelope["command_id"]
        correlation_id = envelope["correlationid"]
        return cls(
            envelope=envelope,
            profile=profile,
            target_agent_id=data["target_agent_id"].strip(),
            prompt=data["prompt"].strip(),
            thread_id=data.get("thread_id")
            or default_thread_id(lane, correlation_id, command_id),
            turn_id=data.get("turn_id") or command_id,
            invocation_id=command_id,
            lane=lane,
            model=data.get("model") or None,
        )

    def event_id(self, event_type: str) -> str:
        return str(uuid.uuid5(_UUID_NAMESPACE, f"{self.invocation_id}:{event_type}"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _subject_for(event_type: str) -> str:
    _, domain, entity, action = event_type.split(".")
    return f"bloodbank.evt.{domain}.{entity}.{action}"


# Facts of a run and of its turn name the project they belong to (BB-116, BB-131).
_ATTRIBUTED_DOMAINS = frozenset({"agent", "conversation"})


def _agent_attribution(agent: str | None) -> dict[str, str]:
    """Resolve the target, not the gateway service's working directory.

    The resolver is owned by Bloodbank's hook integration and shipped from the
    same checkout as the existing validator. Missing dependencies fail open to
    the honest service identity rather than blocking an invocation.
    """
    import sys

    hooks = Path(__file__).resolve().parents[2] / "agent-hooks"
    if str(hooks) not in sys.path:
        sys.path.insert(0, str(hooks))
    try:
        from core.attribution import resolve_attribution
        value, kind = resolve_attribution(agent=agent, service="bloodbank-hermes-gateway")
    except Exception:
        value, kind = "bloodbank-hermes-gateway", "service"
    return {"project": value, "project_kind": kind}


def lifecycle_event(
    invocation: Invocation,
    event_type: str,
    *,
    causation_id: str,
    data: dict[str, Any],
    occurred_at: str | None = None,
) -> dict[str, Any]:
    domain = event_type.split(".")[1]
    event_id = invocation.event_id(event_type)
    return {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:33god:service:bloodbank-hermes-gateway",
        "type": event_type,
        "subject": _subject_for(event_type),
        "time": _timestamp(occurred_at) if occurred_at is not None else _now(),
        "datacontenttype": "application/json",
        "dataschema": f"apicurio://holyfields/{event_type}/versions/1",
        "correlationid": invocation.envelope["correlationid"],
        "causationid": causation_id,
        "producer": f"hermes-agent:{invocation.profile}",
        "service": "bloodbank-hermes-gateway",
        "domain": domain,
        "schemaref": f"{event_type}.v1",
        "kind": "event",
        **(_agent_attribution(invocation.target_agent_id) if domain in _ATTRIBUTED_DOMAINS else {}),
        "actor": {
            "type": "agent_api",
            "agent_id": invocation.target_agent_id,
            "cli": "hermes",
            "provider": None,
            "model": None,
        },
        "ordering_key": f"turn:{invocation.turn_id}",
        "data": {
            **data,
            "command_id": invocation.envelope["command_id"],
            "idempotency_key": invocation.envelope["idempotency_key"],
            "target_agent_id": invocation.target_agent_id,
            "profile_name": invocation.profile,
            "lane": invocation.lane,
            **(_feedback_provenance(invocation)),
        },
    }


def _feedback_provenance(invocation: Invocation) -> dict[str, Any]:
    if invocation.envelope["type"] != FEEDBACK.command_type:
        return {}
    from .execution_state import envelope_digest
    return {
        "command_type": FEEDBACK.command_type,
        "command_digest": envelope_digest(invocation.envelope),
        "command_event_id": invocation.envelope["id"],
        "command_causationid": invocation.envelope["causationid"],
        "issuer": invocation.envelope["actor"],
    }


def _command_context(invocation: Invocation) -> dict[str, Any]:
    """Echo the command's ``data.context`` onto invocation lifecycle events.

    Downstream consumers (the n8n ticket workflows) act on a finished ticket
    turn statelessly: ``context.reason``, ``board_id``, ``ticket_id``,
    ``workspace`` and ``ticket_key`` ride on started/completed/failed instead
    of being remembered in workflow static data keyed by correlation id.
    Additive and only present when the command carried an object context.
    """
    context = invocation.envelope.get("data", {}).get("context")
    if invocation.envelope["type"] == FEEDBACK.command_type:
        from core.review_feedback import invocation_data
        context = invocation_data(invocation.envelope)["context"]
    return {"context": context} if isinstance(context, dict) else {}


def validate_fact(envelope: dict[str, Any]) -> None:
    """Use the canonical validator from the Bloodbank checkout, fail closed."""
    import sys

    hooks = Path(__file__).resolve().parents[2] / "agent-hooks"
    if str(hooks) not in sys.path:
        sys.path.insert(0, str(hooks))
    from core.validate import validate_envelope

    validate_envelope(envelope)


def final_answer_event(
    invocation: Invocation,
    *,
    role: str,
    final_answer: bool,
    text: str,
    native_session_id: str | None,
    native_turn_id: str | None,
) -> dict[str, Any]:
    if role != "assistant" or final_answer is not True:
        raise ValueError("capture requires an explicit final assistant answer")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("final answer must contain full nonempty text")
    event = lifecycle_event(
        invocation,
        MESSAGE_APPENDED,
        causation_id=invocation.envelope["id"],
        data={
            "thread_id": invocation.thread_id,
            "turn_id": invocation.turn_id,
            "message_id": str(
                uuid.uuid5(_UUID_NAMESPACE, f"{invocation.invocation_id}:final-answer")
            ),
            "role": role,
            "final_answer": final_answer,
            "text": text,
            "issuer": invocation.envelope["actor"],
            "command_event_id": invocation.envelope["id"],
            "command_causationid": invocation.envelope.get("causationid"),
            "native_session_id": native_session_id,
            "native_turn_id": native_turn_id,
            **_command_context(invocation),
        },
    )
    validate_fact(event)
    return event


def queued_event(
    invocation: Invocation,
    *,
    lane_inflight: int | None = None,
    lane_queued: int | None = None,
) -> dict[str, Any]:
    """bloodbank.agent.invocation.queued: the gateway durably claimed a command.

    Published once per accepted command, at claim and before the command waits
    for a conversation lock or an execution slot, so the bus can answer "is a
    turn pending for this ticket" whoever sent the command. Every queued fact
    closes with exactly one completed or failed fact; started is optional in
    between. Stored in the journal and replayed with the same id (derived from
    the invocation id) on redelivery. ``issuer`` is the command's ``actor`` and
    ``command_service`` the command envelope's ``service``. ``lane_inflight`` /
    ``lane_queued`` are capacity diagnostics at claim time."""

    data: dict[str, Any] = {
        "invocation_id": invocation.invocation_id,
        "thread_id": invocation.thread_id,
        "turn_id": invocation.turn_id,
        "issuer": invocation.envelope["actor"],
        "command_service": invocation.envelope.get("service"),
        **_command_context(invocation),
    }
    if lane_inflight is not None:
        data["lane_inflight"] = lane_inflight
    if lane_queued is not None:
        data["lane_queued"] = lane_queued
    event = lifecycle_event(
        invocation,
        INVOCATION_QUEUED,
        causation_id=invocation.envelope["id"],
        data=data,
    )
    validate_fact(event)
    return event


def rejected_pre_start_event(
    invocation: Invocation,
    *,
    reason: str,
    message: str,
    occurred_at: str,
    queued: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """bloodbank.agent.invocation.failed closing a ``queued`` fact whose turn
    never began (error_code ``rejected_pre_start``; ``rejection_reason`` names
    why). No conversation.turn.* fact: no turn started. Deterministic from the
    envelope, the journaled ``rejected_at`` and the attribution of the journaled
    ``queued`` fact, so a replay is byte-stable even if the agent is bound to
    another project in between, and the journal row (which forbids terminal
    events) needs no extra column."""

    event = lifecycle_event(
        invocation,
        INVOCATION_FAILED,
        causation_id=invocation.event_id(INVOCATION_QUEUED),
        occurred_at=occurred_at,
        data={
            "invocation_id": invocation.invocation_id,
            "thread_id": invocation.thread_id,
            "turn_id": invocation.turn_id,
            "error_code": REJECTED_PRE_START_CODE,
            "error_message": message,
            "rejection_reason": reason,
            **_command_context(invocation),
        },
    )
    if queued and "project_kind" in queued:
        event.update({key: queued[key] for key in ("project", "project_kind")})
    validate_fact(event)
    return event


def started_events(invocation: Invocation) -> tuple[dict[str, Any], dict[str, Any]]:
    turn = lifecycle_event(
        invocation,
        TURN_STARTED,
        causation_id=invocation.envelope["id"],
        data={
            "thread_id": invocation.thread_id,
            "turn_id": invocation.turn_id,
            **({} if invocation.envelope["type"] == FEEDBACK.command_type else {"prompt_text": invocation.prompt}),
        },
    )
    started = lifecycle_event(
        invocation,
        INVOCATION_STARTED,
        causation_id=turn["id"],
        data={
            "invocation_id": invocation.invocation_id,
            "thread_id": invocation.thread_id,
            "turn_id": invocation.turn_id,
            "parent_invocation_id": None,
            **_command_context(invocation),
        },
    )
    return turn, started


def progress_text(raw: Any) -> tuple[str | None, bool]:
    """(text, truncated) for a progress fact: trimmed, at most
    PROGRESS_TEXT_MAX_CHARS characters (an ellipsis marks a cut), None for
    anything that is not a non-blank string."""

    if not isinstance(raw, str):
        return None, False
    text = raw.strip()
    if not text:
        return None, False
    if len(text) <= PROGRESS_TEXT_MAX_CHARS:
        return text, False
    return text[: PROGRESS_TEXT_MAX_CHARS - 1].rstrip() + "…", True


def progress_event(
    invocation: Invocation,
    *,
    seq: int,
    text: str,
    truncated: bool = False,
    elapsed_seconds: float | None = None,
) -> dict[str, Any]:
    """bloodbank.agent.invocation.progressed for one interim message.

    The id is random, not derived: progress is never journaled or replayed,
    and a re-run of the same command (redelivery after a restart) must not be
    deduplicated against the first run's progress inside the stream's
    duplicate window."""

    event = lifecycle_event(
        invocation,
        INVOCATION_PROGRESSED,
        causation_id=invocation.event_id(INVOCATION_STARTED),
        data={
            "invocation_id": invocation.invocation_id,
            "thread_id": invocation.thread_id,
            "turn_id": invocation.turn_id,
            "seq": seq,
            "text": text,
            "text_truncated": truncated,
            "elapsed_seconds": (
                round(max(0.0, elapsed_seconds), 1)
                if elapsed_seconds is not None
                else None
            ),
            **_command_context(invocation),
        },
    )
    event["id"] = str(uuid.uuid4())
    return event


def detached_event(
    invocation: Invocation,
    *,
    elapsed_seconds: float,
    timeout_seconds: float,
    timeout_source: str,
    ceiling_seconds: float,
    detached_count: int,
    max_detached: int,
) -> dict[str, Any]:
    """bloodbank.agent.invocation.detached: the turn outlived its lane's wall
    clock and its slot was given back while it keeps running.

    Not terminal: the same command later closes with exactly one completed or
    failed fact (that one carries ``detached: true``); a turn still running at
    ``ceiling_seconds`` after dispatch is stopped and fails turn_timeout with
    ``timeout_source: detached_ceiling``. The id is random for the same reason
    progress ids are: a re-run of the command after a restart detaches anew."""

    event = lifecycle_event(
        invocation,
        INVOCATION_DETACHED,
        causation_id=invocation.event_id(INVOCATION_STARTED),
        data={
            "invocation_id": invocation.invocation_id,
            "thread_id": invocation.thread_id,
            "turn_id": invocation.turn_id,
            "elapsed_seconds": round(max(0.0, elapsed_seconds), 1),
            "timeout_seconds": round(timeout_seconds, 1),
            "timeout_source": timeout_source,
            "ceiling_seconds": round(ceiling_seconds, 1),
            "detached_count": detached_count,
            "max_detached": max_detached,
            **_command_context(invocation),
        },
    )
    event["id"] = str(uuid.uuid4())
    return event


def feedback_recovery_events(
    record: Any, *, code: str, message: str, occurred_at: str,
    pre_start: bool = False, reason: str | None = None,
) -> tuple[dict[str, Any], ...]:
    """Close a journaled phase using stored lineage, never reconstruct a prompt.

    This also recovers v5 feedback rows written before command-independent
    recovery existed. Their queued/started facts already bind the full command
    digest, issuer and review identity; no original command redelivery is needed.
    """
    import copy

    reference = (record.queued_events or record.started_events[-1:])[0]
    stored = reference["data"]
    common = {key: stored[key] for key in (
        "command_id", "idempotency_key", "target_agent_id", "profile_name", "lane",
        "command_type", "command_digest", "command_event_id", "command_causationid", "issuer",
    )}
    def event(event_type: str, cause: str, data: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(reference)
        domain = event_type.split(".")[1]
        result.update(type=event_type, id=event_id(event_type), domain=domain,
            subject=_subject_for(event_type), time=occurred_at, causationid=cause,
            dataschema=f"apicurio://holyfields/{event_type}/versions/1",
            schemaref=f"{event_type}.v1", data={**data, **common})
        # Rows journaled before BB-119 carry no attribution to copy, and an
        # agent event dated 2027 or later must have one. The turn gets the same.
        if domain in _ATTRIBUTED_DOMAINS and "project_kind" not in result:
            result.update(_agent_attribution(stored["target_agent_id"]))
        validate_fact(result)
        return result

    def event_id(event_type: str) -> str:
        return str(uuid.uuid5(_UUID_NAMESPACE, f"{record.command_id}:{event_type}"))

    failure = event(INVOCATION_FAILED,
        event_id(INVOCATION_QUEUED if pre_start else INVOCATION_STARTED), {
            "invocation_id": record.command_id, "thread_id": stored["thread_id"],
            "turn_id": stored["turn_id"], "error_code": code, "error_message": message,
            **({"context": stored["context"]} if "context" in stored else {}),
            **({"rejection_reason": reason} if reason is not None else {}),
        })
    if pre_start:
        return (failure,)
    turn = event(TURN_COMPLETED, failure["id"], {
        "thread_id": stored["thread_id"], "turn_id": stored["turn_id"], "outcome": "failed",
    })
    return failure, turn


def cancel_rejected_event(
    cancel: dict[str, Any],
    *,
    reason: str,
    detail: str,
    invocation_id: str | None = None,
) -> dict[str, Any]:
    """bloodbank.agent.invocation.cancel_rejected: the typed answer to a cancel
    with nothing to stop. Deterministic id (from the cancel's command_id and its
    envelope id), so a redelivery of the same cancel is deduplicated by the
    broker while a fresh retry (a new envelope) is answered afresh."""

    if reason not in CANCEL_REJECTION_REASONS:
        raise ValueError(f"unknown cancel rejection reason {reason!r}")
    data = cancel["data"]
    command_id = cancel["command_id"]
    event_type = INVOCATION_CANCEL_REJECTED
    event = {
        "specversion": "1.0",
        "id": str(
            uuid.uuid5(_UUID_NAMESPACE, f"{command_id}:{cancel['id']}:{event_type}")
        ),
        "source": "urn:33god:service:bloodbank-hermes-gateway",
        "type": event_type,
        "subject": _subject_for(event_type),
        "time": _now(),
        "datacontenttype": "application/json",
        "dataschema": f"apicurio://holyfields/{event_type}/versions/1",
        "correlationid": cancel["correlationid"],
        "causationid": cancel["id"],
        "producer": "bloodbank-hermes-gateway",
        "service": "bloodbank-hermes-gateway",
        "domain": "agent",
        "schemaref": f"{event_type}.v1",
        "kind": "event",
        # Transient rejections are not journaled, so use stable service identity
        # rather than consulting a mutable registry again on redelivery.
        **(_agent_attribution(data.get("target_agent_id"))
           if reason == "already_terminal"
           else {"project": "bloodbank-hermes-gateway", "project_kind": "service"}),
        "actor": {
            "type": "service",
            "agent_id": "bloodbank-hermes-gateway",
            "cli": "hermes",
            "provider": None,
            "model": None,
        },
        "ordering_key": f"cancel:{command_id}",
        "data": {
            "target_agent_id": str(data["target_agent_id"]).strip(),
            "invocation_id": invocation_id or data.get("invocation_id"),
            "target_correlationid": data.get("target_correlationid"),
            "cancel_command_id": command_id,
            "command_id": command_id,
            "reason": reason,
            "detail": detail,
        },
    }
    validate_fact(event)
    return event


def terminal_events(
    invocation: Invocation,
    *,
    outcome: str,
    failure_code: str | None = None,
    failure_message: str | None = None,
    failure_data: dict[str, Any] | None = None,
    occurred_at: str | None = None,
    extra_data: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build the terminal invocation fact and its closing turn fact.

    ``failure_data`` adds optional fields to a failed invocation payload (the
    turn-timeout path carries ``elapsed_seconds``/``timeout_seconds``/...);
    ``extra_data`` adds optional fields to either outcome (a turn that detached
    at its lane's wall clock carries ``detached``/``detached_after_seconds``/
    ``elapsed_seconds``). Neither can override the fields the contract owns."""

    started_id = invocation.event_id(INVOCATION_STARTED)
    if outcome == "success":
        terminal = lifecycle_event(
            invocation,
            INVOCATION_COMPLETED,
            causation_id=started_id,
            occurred_at=occurred_at,
            data={
                **(extra_data or {}),
                "invocation_id": invocation.invocation_id,
                "thread_id": invocation.thread_id,
                "turn_id": invocation.turn_id,
                **_command_context(invocation),
            },
        )
        turn_outcome = "completed"
    else:
        cancelled = outcome == "cancelled"
        terminal = lifecycle_event(
            invocation,
            INVOCATION_FAILED,
            causation_id=started_id,
            occurred_at=occurred_at,
            data={
                **(extra_data or {}),
                **(failure_data or {}),
                "invocation_id": invocation.invocation_id,
                "thread_id": invocation.thread_id,
                "turn_id": invocation.turn_id,
                # A cancelled outcome keeps processing_cancelled unless the
                # caller names the cancel (cancelled_by_operator).
                "error_code": failure_code
                or ("processing_cancelled" if cancelled else "processing_failed"),
                "error_message": failure_message
                or (
                    "Hermes processing was cancelled"
                    if cancelled
                    else "Hermes processing did not complete successfully"
                ),
                **_command_context(invocation),
            },
        )
        turn_outcome = "canceled" if cancelled else "failed"

    turn = lifecycle_event(
        invocation,
        TURN_COMPLETED,
        causation_id=terminal["id"],
        occurred_at=occurred_at,
        data={
            "thread_id": invocation.thread_id,
            "turn_id": invocation.turn_id,
            "outcome": turn_outcome,
        },
    )
    return terminal, turn
