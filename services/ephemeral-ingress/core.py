"""Ingress/consumer core. Transport and operation policy are injected adapters.

This module does not itself establish NATS identity, exclusivity, or memory
protections. It must not be activated until all BB-84 deployment gates hold.
"""
from __future__ import annotations

import datetime as dt
import threading
import time
import uuid

import memory
import wire
from store import Store, wipe


def uuid_ok(value):
    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def scope_bytes(scope):
    if type(scope) is not dict or set(scope) != {"operation", "resource", "parameters"}:
        raise wire.WireError()
    resource = scope["resource"]
    if not wire.token(scope["operation"]) or type(resource) is not dict or set(resource) != {"kind", "id"} or not wire.token(resource["kind"]):
        raise wire.WireError()
    identity = resource["id"]
    if type(identity) is not str or not 1 <= len(identity) <= 128 or not all(33 <= ord(c) <= 126 for c in identity) or type(scope["parameters"]) is not dict:
        raise wire.WireError()
    data = wire.canonical(scope)
    if len(data) > 4096:
        raise wire.WireError()
    return data


class Core:
    def __init__(self, consumer, instance, host, routes, keys, journal, policy, *, owner, max_age_seconds, ttl=300):
        if not all(wire.token(v) for v in (consumer, instance, host)):
            raise ValueError("invalid identity")
        if owner is None or not callable(getattr(owner, "valid", None)) or not callable(getattr(policy, "validate_command", None)):
            raise ValueError("ownership and schema validator required")
        if type(max_age_seconds) is not int or not 1 <= max_age_seconds <= 1209600:
            raise ValueError("invalid staleness bound")
        self.owner, self.max_age_seconds = owner, max_age_seconds
        self.consumer, self.instance, self.host = consumer, instance, host
        self.routes, self.keys, self.journal, self.policy = dict(routes), dict(keys), journal, policy
        self.store = Store(ttl)
        self.active = False
        self._inflight = set()
        self._inflight_lock = threading.Lock()

    def ready(self):
        return self.active and memory.protected() and self.owner.valid()

    def fresh(self, value):
        if type(value) is not str:
            return False
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return False
            age = time.time() - parsed.timestamp()
            return 0 <= age <= self.max_age_seconds
        except (ValueError, OverflowError):
            return False

    def submit(self, subject: str, reply: str, payload: bytearray):
        """Return response object, or None for untrusted reply routes."""
        if not self.ready():
            wipe(payload)
            return None
        route = self.routes.get(subject)
        if route is None or not reply or not route[1](reply):
            wipe(payload)
            return None
        caller = route[0]
        command_id = None
        secret = None
        try:
            request = wire.parse_wire(payload)
            possible_id = request.get("command_id")
            if uuid_ok(possible_id):
                command_id = possible_id
            if set(request) != {"version", "command_id", "consumer", "instance", "host", "scope", "secret_b64"} or request["version"] != wire.VERSION or command_id is None:
                raise wire.WireError()
            if (request["consumer"], request["instance"], request["host"]) != (self.consumer, self.instance, self.host):
                raise wire.WireError()
            scope = scope_bytes(request["scope"])
            secret = bytearray(wire.b64decode(request.pop("secret_b64")))
            if not 1 <= len(secret) <= 1024 or not self.policy.authorize(caller, request["scope"]):
                raise wire.WireError()
            if not self.ready():
                return None
            wall = time.time()
            handle, _deadline = self.store.put(secret, (caller, command_id, self.consumer, self.instance, self.host, scope))
            secret = None
            expiry = dt.datetime.fromtimestamp(wall + self.store.ttl, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return {"version": wire.VERSION, "status": "ok", "command_id": command_id, "instance": self.instance, "secret_handle": handle, "expires_at": expiry}
        except (wire.WireError, KeyError, TypeError, ValueError):
            return {"version": wire.VERSION, "status": "error", "code": "ingress_rejected", "retryable": False, "command_id": command_id}
        except Exception:
            return {"version": wire.VERSION, "status": "error", "code": "ingress_unavailable", "retryable": True, "command_id": command_id}
        finally:
            if secret is not None:
                wipe(secret)
            wipe(payload)

    def execute(self, actual_subject, payload):
        """Keep concurrent deliveries unacknowledged until the first finishes."""
        try:
            cid = wire.parse_wire(payload).get("command_id")
            if not uuid_ok(cid):
                return self._execute(actual_subject, payload)
        except Exception:
            return self._execute(actual_subject, payload)
        with self._inflight_lock:
            if cid in self._inflight:
                return None
            self._inflight.add(cid)
        try:
            return self._execute(actual_subject, payload)
        finally:
            with self._inflight_lock:
                self._inflight.discard(cid)

    def _execute(self, actual_subject, payload):
        """Return a fixed semantic outcome, or None if not owner; never ack here."""
        if not self.ready():
            return None
        try:
            envelope = wire.parse_wire(payload)
            proof = envelope["ephemeralproof"]
            key_id = proof["key_id"]
            caller, key = self.keys[key_id]
            if not wire.verify_command(envelope, key):
                return "secret_unavailable"
            if not self.policy.validate_command(envelope, actual_subject) or envelope["subject"] != actual_subject or not uuid_ok(envelope["id"]) or envelope["id"] != envelope["command_id"] or not self.fresh(envelope.get("time")):
                return "secret_unavailable"
            data = envelope["data"]
            if type(data) is not dict or set(data) != {"secret_ref", "scope"}:
                return "secret_unavailable"
            ref = data["secret_ref"]
            if type(ref) is not dict or set(ref) != {"version", "consumer", "instance", "host", "secret_handle"} or ref["version"] != wire.VERSION:
                return "secret_unavailable"
            wire.b64decode(ref["secret_handle"], length=32)
            if ref["consumer"] != self.consumer or ref["host"] != self.host or not wire.token(ref["instance"]):
                return "secret_unavailable"
            scope = scope_bytes(data["scope"])
            if not self.policy.authorize(caller, data["scope"]):
                return "secret_unavailable"
            old_instance = ref["instance"] != self.instance
            if old_instance and (not callable(getattr(self.owner, "previous_fenced", None)) or not self.owner.previous_fenced()):
                return None
            binding = (caller, envelope["command_id"], self.consumer, ref["instance"], self.host, scope)
            if not self.ready():
                return None
            claim = self.journal.claim(envelope["command_id"], envelope["idempotency_key"], caller, envelope, may_claim=lambda: self.ready() and (old_instance or self.store.matches(ref["secret_handle"], binding) is not False))
            if claim != "claimed":
                return claim if self.ready() else None
            if not self.ready():
                return None
            if old_instance:
                self.journal.finish(envelope["command_id"], "secret_unavailable")
                return "secret_unavailable" if self.ready() else None
            binding = (caller, envelope["command_id"], self.consumer, self.instance, self.host, scope)
            secret = self.store.redeem(ref["secret_handle"], binding)
            if secret is None:
                self.journal.finish(envelope["command_id"], "secret_unavailable")
                return "secret_unavailable"
            try:
                if not self.ready() or not self.fresh(envelope.get("time")) or not self.policy.still_fresh(envelope) or not self.policy.authorize(caller, data["scope"]):
                    outcome = "secret_unavailable"
                else:
                    self.policy.perform(data["scope"], secret)
                    outcome = "success"
            except Exception:
                outcome = "execution_uncertain"
            finally:
                wipe(secret)
            if not self.ready():
                return None
            self.journal.finish(envelope["command_id"], outcome)
            return outcome if self.ready() else None
        except Exception:
            # Internal failures (including journal unavailability) cannot be
            # acknowledged as a terminal result; leave delivery for recovery.
            return None

    def close(self):
        self.active = False
        self.store.close()
