"""Shared orchestration for the canonical Bloodbank hook publisher.

This module is the single publish pipeline used by the canonical entrypoint
(``publish.py``) and the legacy per-client wrappers.  It:

1. Reads the hook payload (delegated to the client adapter).
2. Resolves the hook/event name (delegated to the adapter).
3. Looks up the event map (generated SSOT merged over adapter default).
4. Manages session state (reset, correlation/causation chain).
5. Shapes the event data (delegated to the adapter).
6. Builds the CloudEvents envelope (shared ``core.envelope``).
7. Publishes to NATS (shared ``core.nats_publish``).
8. Records the event and runs post-publish side effects (adapter).

Fail-open by default: errors are logged and the agent is never blocked unless
``BLOODBANK_HOOK_STRICT=1``.

Stdlib-only.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import time
from typing import Any

from core.attribution import native_context, resolve_attribution
from core.envelope import build_envelope, now_iso
from core.ephemeral import ephemeral_context
from core.event_map import (resolve_alert_kind_map, resolve_alert_map,
                            resolve_map)
from core.nats_publish import publish as nats_publish, publish_stored, SentUnacked
from core.opt_out import redact
from core.session import SessionState

from clients.base import MAX_DIAGNOSTIC_BYTES, ClientAdapter, bounded_scalar

DECKARD_ATTENTION_SUBJECT = "deckard.evt.attention"
DECKARD_ATTENTION_TYPE = "deckard.v1.agent.attention"
# Leave headroom beneath every supported hook runner's three-second ceiling.
DECKARD_PUBLISH_TIMEOUT = 0.75
MAX_ATTENTION_ENVELOPE_BYTES = 64 * 1024
MAX_ATTENTION_SESSION_BYTES = 1024
# How far an observed hook time may trail its publication and still be used.
# The hub's queue reached 53 s on 2026-12-05; anything older is a stale value.
MAX_OBSERVED_AGE_S = 15 * 60


def observed_time() -> str:
    """The envelope `time`: when the hub observed the hook (BB_HOOK_OBSERVED_AT).

    CloudEvents `time` is when the occurrence happened. Under the hub the
    publisher runs after a per-session lock and a publish-slot queue, so its
    own clock trailed the hook by 10-50 s at the tail (DW-55). The variable is
    consumed here so nothing this process spawns inherits another hook's time;
    an absent, malformed, future or stale value falls back to now.
    """
    from datetime import datetime, timezone

    value = os.environ.pop("BB_HOOK_OBSERVED_AT", "")
    if value:
        try:
            seen = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            seen = None
        if seen is not None and seen.tzinfo is not None and value.endswith("Z"):
            age = (datetime.now(timezone.utc) - seen).total_seconds()
            if -5 <= age <= MAX_OBSERVED_AGE_S:
                return seen.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return now_iso()


def pinned_event_id() -> str | None:
    """The envelope id hook-hub chose for this publication (BB_HOOK_EVENT_ID), or None.

    The hub derives it from the invocation id, so a publisher it replays after a restart (one that may
    already have reached the broker before the old hub stopped) publishes the SAME event id, and
    Candystore stores an id once. Consumed here like BB_HOOK_OBSERVED_AT; anything but a UUID is ignored.
    """
    import uuid

    value = os.environ.pop("BB_HOOK_EVENT_ID", "")
    try:
        return str(uuid.UUID(value)) if value and len(value) == 36 else None
    except ValueError:
        return None


def _bounded_actor(actor: Any) -> dict[str, Any]:
    if not isinstance(actor, dict):
        raise ValueError("attention actor must be an object")
    out: dict[str, Any] = {}
    for key, value in list(actor.items())[:16]:
        if not isinstance(key, str):
            continue
        bounded = bounded_scalar(value)
        if bounded is not None:
            out[key[:MAX_DIAGNOSTIC_BYTES]] = bounded
    return out


def zellij_origin() -> dict[str, Any]:
    """Which zellij pane produced this event, when there is one.

    Attribution on the agent stream was `working_directory` + `actor.cli` only,
    which cannot separate two tabs sitting in the same repo -- the normal case
    on this machine. The dedicated Deckard attention envelope already carried an
    exact pane id; every OTHER lifecycle event (session.started, tool.requested,
    ...) did not, so nothing downstream could build a per-tab state machine.

    Injected here, at the one seam between `shape_data` and `build_envelope`,
    rather than in any adapter: five clients override `shape_data`, so patching
    the base class would miss claude and codex. And deliberately NOT in
    `core/envelope.py`, which is the generic CloudEvents builder shared with
    producers that have no terminal at all.

    Absent outside zellij, and silently absent on a malformed pane id -- a
    telemetry field must never be able to fail a hook.
    """
    pane = os.environ.get("ZELLIJ_PANE_ID", "")
    session_name = os.environ.get("ZELLIJ_SESSION_NAME", "")
    if not pane or not session_name:
        return {}
    try:
        pane_number = int(pane)
    except (TypeError, ValueError):
        return {}
    if pane_number < 0 or pane_number > 0xFFFF_FFFF:
        return {}
    if len(session_name.encode("utf-8")) > MAX_ATTENTION_SESSION_BYTES:
        return {}
    return {
        "zellij_pane_id": pane_number,
        "zellij_session_name": session_name,
    }


def build_attention_envelope(
    adapter: ClientAdapter, hook_name: str, payload: Any, *, event_id: str | None = None
) -> dict[str, Any]:
    pane = os.environ.get("ZELLIJ_PANE_ID", "")
    session = os.environ.get("ZELLIJ_SESSION_NAME", "")
    pane_number = int(pane)
    if (
        not session
        or len(session.encode("utf-8")) > MAX_ATTENTION_SESSION_BYTES
        or pane_number < 0
        or pane_number > 0xFFFF_FFFF
    ):
        raise ValueError("missing/oversized session or pane outside u32")
    envelope = {
        "specversion": "1.0",
        "id": event_id or adapter.attention_event_id(payload),
        "source": adapter.source,
        "type": DECKARD_ATTENTION_TYPE,
        "subject": DECKARD_ATTENTION_SUBJECT,
        "time": observed_time(),
        "datacontenttype": "application/json",
        "actor": _bounded_actor(adapter.get_actor(payload)),
        "data": adapter.shape_attention_alert(hook_name, payload),
    }
    return envelope


def serialize_attention_envelope(envelope: dict[str, Any]) -> bytes:
    body = json.dumps(
        envelope,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(body) > MAX_ATTENTION_ENVELOPE_BYTES:
        raise ValueError(
            f"attention envelope exceeds {MAX_ATTENTION_ENVELOPE_BYTES} bytes"
        )
    return body


def _asm_observe(adapter: ClientAdapter, hook_name: str, payload: Any) -> None:
    """Fold this hook into the Agent State Machine (core/asm.py).

    Placed at ONE call site, and deliberately BEFORE the `alert_kind` branch in
    run(): `_fanout_alert` returns early, so anything wired downstream of it
    would never observe Notification / PermissionRequest / TeammateIdle -- and
    `awaiting_human`, the single most valuable state in the machine, would
    silently never fire. Here we still have the RAW payload, which is richer
    than the shaped `data` and is how a failure is detected at all.

    Fail-open twice over: the import is guarded (a partial checkout must not
    break every hook on the box) and asm.record swallows everything itself.
    """
    try:
        from core import asm
    except Exception:
        return
    try:
        alert_kind = resolve_alert_map(adapter.agent_dir).get(hook_name)
        ce_type = None
        attention_kind = None
        if alert_kind is None:
            mapping = resolve_map(adapter.agent_dir, adapter.default_map).get(hook_name)
            if mapping:
                ce_type = mapping[0]
        else:
            # Bell or gate, from the generated SSOT projection. Read from a
            # SIBLING table rather than the alert value itself: resolve_alert_map
            # silently drops any non-string value, so folding the kind in there
            # would empty the alert map and take BOTH the Deckard bell and
            # awaiting_human with it, without an error anywhere.
            attention_kind = resolve_alert_kind_map(adapter.agent_dir).get(hook_name)
        asm.record(adapter.name, ce_type, alert_kind, payload, log=adapter.log,
                   attention_kind=attention_kind)
    except Exception:
        return


def _report(report: dict | None, status: str, reason: str | None = None,
            envelope: dict | None = None, *, publish_status: str | None = None,
            ack: dict | None = None) -> None:
    """Transport evidence for the hub; contains no user input or credentials."""
    if report is None:
        return
    report.clear()
    report.update(status=status, reason=reason,
                  publish_status=publish_status or ("sent" if status == "succeeded" else status),
                  event_id=envelope.get("id") if envelope else None,
                  event_type=envelope.get("type") if envelope else None)
    if ack is not None:
        report.update(stream=ack["stream"], seq=ack["seq"])


def _legacy_hold_path(session: SessionState, event_id: str) -> Path:
    return session.path.parent / "publication-holds" / f"{event_id}.json"


def _retain_legacy_hold(session: SessionState, event_id: str, ce_type: str) -> Path:
    """Retain the original session bytes once, before later hooks can replace the ledger."""
    path = _legacy_hold_path(session, event_id)
    if path.exists():
        existing = json.loads(path.read_text())
        if existing.get("event_id") != event_id or not existing.get("session_state_base64"):
            raise ValueError("existing hold is invalid")
        return path
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = os.open(session.path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    raw = session.path.read_bytes()
    record = {"version": 1, "reason": "legacy_envelope_unknown", "event_id": event_id,
              "event_type": ce_type, "session_state_base64": base64.b64encode(raw).decode("ascii")}
    fd, name = tempfile.mkstemp(prefix=".hold-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(record, out, separators=(",", ":"))
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(name, path)  # never replace the first retained evidence
        except FileExistsError:
            existing = json.loads(path.read_text())
            if existing.get("event_id") != event_id or not existing.get("session_state_base64"):
                raise ValueError("existing hold is invalid")
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)
    return path


def run(adapter: ClientAdapter, argv: list[str], *, report: dict | None = None) -> int:
    """Execute the full publish pipeline for *adapter* with *argv*.

    Returns 0 on success or fail-open skip, 1 in strict mode on error,
    2 on usage error (no hook name).
    """
    pinned = pinned_event_id()
    forwarded = _forward_legacy_hook(adapter, argv)
    if forwarded is not None:
        return forwarded
    payload = adapter.read_payload(argv)
    hook_name = adapter.resolve_hook_name(argv, payload)
    if not hook_name:
        _report(report, "failed", "missing_hook_name")
        print(
            f"usage: publish.py [--client <name>] <hook-or-event> [payload-json|end-reason]",
            file=sys.stderr,
        )
        return 2

    _asm_observe(adapter, hook_name, payload)

    alert_kind = resolve_alert_map(adapter.agent_dir).get(hook_name)
    if alert_kind is not None:
        return _fanout_alert(adapter, hook_name, alert_kind, payload, report=report, pinned=pinned)

    event_map = resolve_map(adapter.agent_dir, adapter.default_map)
    mapping = event_map.get(hook_name)
    if mapping is None:
        _report(report, "skipped", "unsupported_hook")
        adapter.log(f"unsupported hook name (ignored): {hook_name}")
        return 1 if os.environ.get("BLOODBANK_HOOK_STRICT") == "1" else 0

    ce_type, bucket_prefix = mapping
    native_id = adapter.native_session_id(payload)
    session = SessionState(path=adapter.get_session_path(payload), native_id=native_id,
                           archive_dir=adapter.sessions_dir)

    # Inspect the incoming ledger before reset, turn bookkeeping or shaping can
    # overwrite it. A started legacy attempt without its prepared fact may
    # already have been sent; no reconstruction can prove the original bytes.
    # Test for the stable adapter-chosen ID as well as the hub pin. Some
    # adapters self-root and can choose an ID different from the hub pin.
    possible_id = adapter.get_event_id(session, ce_type, adapter.get_correlation_id(session, payload)) or pinned
    done = session.replay_steps(pinned)
    incomplete_id = session.incomplete_publication_id()
    try:
        # Retain even a different pending legacy ID before this new invocation
        # can overwrite the session's single-slot ledger.
        if incomplete_id:
            _retain_legacy_hold(session, incomplete_id, ce_type if incomplete_id == pinned else "unknown")
            if incomplete_id == pinned and possible_id and possible_id != pinned:
                _retain_legacy_hold(session, possible_id, ce_type)
        held_id = next((key for key in (pinned, possible_id)
                        if pinned and key and _legacy_hold_path(session, key).exists()), None)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        adapter.log(f"publication hold persistence failed id={incomplete_id or pinned} error={type(exc).__name__}")
        _report(report, "failed", "legacy_hold_persist_failed", {"id": pinned, "type": ce_type}, publish_status="unknown")
        return 1 if os.environ.get("BLOODBANK_HOOK_STRICT") == "1" else 0
    if held_id:
        _report(report, "failed", "legacy_envelope_unknown", {"id": pinned, "type": ce_type}, publish_status="unknown")
        adapter.log(f"publication held id={pinned} reason=legacy_envelope_unknown; reconcile original envelope")
        return 1 if os.environ.get("BLOODBANK_HOOK_STRICT") == "1" else 0

    resume = isinstance(payload, dict) and payload.get("source") == "resume"
    if adapter.should_reset_session(ce_type, hook_name) and not (resume and native_id == session.session_id):
        session.reset(native_id)
    # Empty for a first run and for a publisher run outside the hub.
    done = session.replay_steps(pinned)
    if ce_type == "bloodbank.conversation.turn.started" and "turn" not in done:
        session.begin_turn(adapter.native_turn_id(payload), event_id=pinned)
    unprompted = (ce_type == "bloodbank.conversation.turn.completed"
                  and session.end_turn(adapter.native_turn_id(payload), event_id=pinned))

    correlation_id = adapter.get_correlation_id(session, payload)
    causation_id = adapter.get_causation_id(
        session, ce_type, hook_name, correlation_id
    )
    # An adapter's own id (session.started self-roots) wins; else the hub's pinned one; else a fresh UUID.
    event_id = adapter.get_event_id(session, ce_type, correlation_id) or pinned
    actor = adapter.get_actor(payload)

    try:
        data = adapter.shape_data(session, ce_type, hook_name, payload, argv)
        # Protected client work (`.no-operator-memory`): keep the lifecycle, drop the words.
        data = redact(data, session.working_directory,
                      payload.get("cwd") if isinstance(payload, dict) else None, os.getcwd())
        # Stamp the originating pane so consumers can attribute per TAB, not
        # merely per working directory. Never overwrites what an adapter set.
        if isinstance(data, dict):
            for key, value in zellij_origin().items():
                data.setdefault(key, value)
            if unprompted:
                data["unprompted"] = True
        envelope = session.publication_envelope(pinned)
        if envelope is None:
            native_cwd, named_agent = native_context(payload, cli=adapter.name)
            envelope = build_envelope(
                ce_type=ce_type,
                kind="event",
                source=adapter.source,
                producer=adapter.producer,
                service=adapter.service,
                actor=actor,
                data=data,
                correlation_id=correlation_id,
                causation_id=causation_id,
                ordering_key=f"{bucket_prefix}:{correlation_id}",
                event_id=event_id,
                occurred_at=observed_time(),
                attribution=resolve_attribution(cwd=native_cwd, agent=named_agent,
                                                service=adapter.service)
                            if ce_type.startswith("bloodbank.agent.") else None,
                ephemeral=ephemeral_context(
                    cwd=session.working_directory,
                    harness=adapter.name,
                    turn_number=session.turn_number,
                    payload=payload,
                ),
            )
            session.prepare_publication(pinned, envelope)
    except Exception as exc:
        _report(report, "failed", "envelope_invalid")
        adapter.log(f"handler failed hook={hook_name} type={ce_type} err={exc!r}")
        return 1 if os.environ.get("BLOODBANK_HOOK_STRICT") == "1" else 0

    if "before" not in done:
        adapter.before_publish(session, ce_type, payload, argv)
        session.mark_step(pinned, "before")

    if os.environ.get("BLOODBANK_ENABLED", "true") != "true":
        _report(report, "skipped", "publisher_disabled", envelope)
        adapter.after_publish_attempt(session, ce_type, payload, argv, published=False)
        return 0

    subject = envelope["subject"]
    body = json.dumps(envelope).encode("utf-8")
    try:
        ack = None
        if "published" in done:
            adapter.log(f"replay: {subject} id={envelope['id']} already published, not sent again")
        else:
            ack = publish_stored(subject, body, client_name=adapter.nats_client_name,
                                 msg_id=envelope["id"] if pinned else None)
    except SentUnacked as exc:
        _report(report, "failed", "ack_timeout", envelope, publish_status="sent_unacked")
        adapter.log(f"publish acknowledgement unknown ({subject}): {exc}")
        adapter.after_publish_attempt(session, ce_type, payload, argv, published=False)
        return 1 if os.environ.get("BLOODBANK_HOOK_STRICT") == "1" else 0
    except (OSError, RuntimeError, ValueError) as exc:
        _report(report, "failed", "transport_failed", envelope)
        adapter.log(f"publish failed ({subject}): {exc}")
        adapter.after_publish_attempt(session, ce_type, payload, argv, published=False)
        return 1 if os.environ.get("BLOODBANK_HOOK_STRICT") == "1" else 0

    # The transport result is already known even if a local post-publish
    # projection subsequently fails. Never misreport a sent event as unsent.
    _report(report, "succeeded", envelope=envelope,
            publish_status="stored" if ack else "unknown", ack=ack)
    session.mark_step(pinned, "published")
    session.record_event(envelope["id"])
    if "post" not in done:
        adapter.post_publish(session, ce_type, payload, argv)
        session.mark_step(pinned, "post")
    adapter.after_publish_attempt(session, ce_type, payload, argv, published=True)
    adapter.log(f"published {subject}")
    return 0


def _forward_legacy_hook(adapter: ClientAdapter, argv: list[str]) -> int | None:
    """Cached native commands converge on the hub after their CLI's cutover."""
    if os.environ.get("BB_HOOK_HUB") == "off":
        return None
    manifest = Path(os.environ.get("BB_HOOK_OWNERSHIP", Path.home() / ".config/33god/hook-hub/ownership.json"))
    owned = False
    try:
        ownership = json.loads(manifest.read_text())
        if ownership.get("version") != 1 or adapter.name not in ownership.get("clis", []):
            return None
        owned = True
        service_dir = Path(__file__).resolve().parents[1]
        client = service_dir.parent / "hook-hub/client/bb-hook"
        if not client.is_file():
            return 0
        master = json.loads((service_dir / "hooks.master.json").read_text())
        payload = adapter.read_payload(argv)
        hook = adapter.resolve_hook_name(argv, payload)
        binding = next((b for b in master["agents"][adapter.name]["bindings"]
                        if hook in (b.get("native"), b.get("arg"))), None)
        if binding is None:
            return 0
        deadline = "15" if binding.get("role") in {"prompt_submit", "session_start"} else "3"
        env = {**os.environ, "BB_HOOK_CALLER_PID": str(os.getppid())}
        proc = subprocess.run([sys.executable, str(client), "--cli", adapter.name,
                               "--native", binding["native"], "--deadline", deadline],
                              input=json.dumps(payload).encode(), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=float(deadline) + .5)
        if proc.stdout:
            sys.stdout.write(proc.stdout.decode("utf-8", "replace"))
        if proc.returncode == 2 and proc.stderr:
            sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
        return 2 if proc.returncode == 2 else 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return 0 if owned else None


ALERT_MARKER_TTL_S = 24 * 3600


def _alert_marker(adapter: ClientAdapter, payload: Any, pinned: str | None) -> Path | None:
    """The file whose existence means "the alert of this pinned id went out"; None when not applicable."""
    if not pinned:
        return None
    try:
        return adapter.get_session_path(payload).parent / "alert-sent" / pinned
    except Exception:
        return None


def _alert_sent(marker: Path | None) -> None:
    """Record a sent alert and drop markers older than a day. Fail-open: a marker is an optimization of a replay."""
    if marker is None:
        return
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        cutoff = time.time() - ALERT_MARKER_TTL_S
        for old in marker.parent.iterdir():
            if old != marker and old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
    except OSError:
        pass


def _fanout_alert(
    adapter: ClientAdapter, hook_name: str, alert_kind: str, payload: Any,
    *, report: dict | None = None, pinned: str | None = None,
) -> int:
    """Publish one normalized Deckard alert, always bounded and fail-open.

    With the hub's pinned id the alert carries it (a replay then sends the SAME id, which JetStream and any
    id-keyed consumer drop) and a marker file beside the sessions records that it was sent, so a replay of an
    alert that already went out does not ring twice."""
    if alert_kind != "attention":
        _report(report, "skipped", "unsupported_alert")
        adapter.log(f"unsupported alert kind (ignored): {alert_kind}")
        return 0
    if os.environ.get("BLOODBANK_ENABLED", "true") != "true":
        _report(report, "skipped", "publisher_disabled")
        return 0

    if not os.environ.get("ZELLIJ_PANE_ID") or not os.environ.get("ZELLIJ_SESSION_NAME"):
        _report(report, "skipped", "missing_pane_context")
        return 0

    envelope = None
    try:
        envelope = build_attention_envelope(adapter, hook_name, payload, event_id=pinned)
        body = serialize_attention_envelope(envelope)
        marker = _alert_marker(adapter, payload, pinned)
        if marker is not None and marker.exists():
            adapter.log(f"replay: attention alert id={pinned} already sent, not sent again")
        else:
            extra = {"msg_id": envelope["id"]} if pinned else {}
            nats_publish(
                DECKARD_ATTENTION_SUBJECT,
                body,
                client_name=f"{adapter.nats_client_name}-deckard",
                timeout=DECKARD_PUBLISH_TIMEOUT,
                **extra,
            )
            _alert_sent(marker)
    except Exception as exc:  # Hooks must never block or fail the agent.
        _report(report, "failed", "transport_failed" if envelope else "envelope_invalid", envelope)
        adapter.log(f"attention alert refused/failed hook={hook_name}: {exc}")
        return 0

    adapter.log(f"published {DECKARD_ATTENTION_SUBJECT}")
    _report(report, "succeeded", envelope=envelope)
    return 0
