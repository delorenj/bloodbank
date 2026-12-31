"""Ingress and executor for one consumer, sharing one in-memory store.

Every step runs under an ownership lease (see ``ownership``). This module does
not establish NATS identity or broker exclusivity; the deployment must.
"""
from __future__ import annotations

import datetime as dt
import threading
import time
import uuid

import containment
import contract
import memory
import wire
from ownership import OwnerLock, OwnershipLost
from store import Store, wipe

# Producers on other hosts may run slightly ahead of this clock.
CLOCK_SKEW_SECONDS = 5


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
    def __init__(self, consumer, instance, host, routes, keys, journal, operations, *, owner, fence, max_age_seconds, ttl=300):
        if not all(wire.token(v) for v in (consumer, instance, host)):
            raise ValueError("invalid identity")
        if type(owner) is not OwnerLock or owner.consumer != consumer or journal.consumer != consumer:
            raise ValueError("this consumer's owner lock and journal required")
        if type(operations) is not contract.Contract:
            raise ValueError("registered operation contract required")
        if type(fence) is not containment.Fence or not fence.covers(consumer):
            raise ValueError("proof that earlier owners are gone required")
        if type(max_age_seconds) is not int or not 1 <= max_age_seconds <= 1209600:
            raise ValueError("invalid staleness bound")
        self.owner, self.max_age_seconds = owner, max_age_seconds
        self.consumer, self.instance, self.host = consumer, instance, host
        self.routes, self.keys, self.journal, self.operations = dict(routes), dict(keys), journal, operations
        self.store = Store(ttl)
        self.active = False
        self.admitting = False
        self._inflight = set()
        self._inflight_lock = threading.Lock()

    def activate(self):
        """Become the journal's current owner; call once, with the lock held."""
        with self.owner.lease():
            self.journal.activate(self.instance)
            self.active = self.admitting = True

    def ready(self):
        return self.active and memory.protected() and self.owner.valid()

    def require(self, lease):
        lease.check()
        if not self.active or not memory.protected():
            raise OwnershipLost("not active")

    def fresh(self, value):
        if type(value) is not str:
            return False
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return False
            return -CLOCK_SKEW_SECONDS <= time.time() - parsed.timestamp() <= self.max_age_seconds
        except (ValueError, OverflowError):
            return False

    def _error(self, command_id, code):
        return {"version": wire.VERSION, "status": "error", "code": code, "retryable": code == "ingress_unavailable", "command_id": command_id}

    def submit(self, subject: str, reply: str, payload: bytearray):
        """Return a response object, or None when nothing may be sent."""
        secret = command_id = None
        try:
            route = self.routes.get(subject)
            if route is None or not reply or not route[1](reply):
                return None
            with self.owner.lease() as lease:
                self.require(lease)
                caller = route[0]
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
                if not 1 <= len(secret) <= 1024 or not self.operations.valid_scope(request["scope"]) or not self.operations.authorize(caller, request["scope"]):
                    raise wire.WireError()
                self.require(lease)
                if not self.admitting:
                    return self._error(command_id, "ingress_unavailable")
                wall = time.time()
                handle, _deadline = self.store.put(secret, (caller, command_id, self.consumer, self.instance, self.host, scope))
                secret = None
                expiry = dt.datetime.fromtimestamp(wall + self.store.ttl, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                return {"version": wire.VERSION, "status": "ok", "command_id": command_id, "instance": self.instance, "secret_handle": handle, "expires_at": expiry}
        except OwnershipLost:
            return None
        except wire.WireError:
            return self._error(command_id, "ingress_rejected")
        except Exception:
            return self._error(command_id, "ingress_unavailable")
        finally:
            if secret is not None:
                wipe(secret)
            wipe(payload)

    def execute(self, actual_subject, payload):
        """Return a fixed outcome, or None to leave the delivery unacknowledged.

        None covers a nonowner, a duplicate of a command still running, and an
        internal failure such as an unavailable journal.
        """
        claimed = None
        try:
            with self.owner.lease() as lease:
                self.require(lease)
                try:
                    envelope = wire.parse_wire(payload)
                    if not uuid_ok(envelope.get("command_id")):
                        return "secret_unavailable"
                    with self._inflight_lock:
                        if envelope["command_id"] in self._inflight:
                            return None
                        claimed = envelope["command_id"]
                        self._inflight.add(claimed)
                    return self._execute(lease, actual_subject, envelope)
                except wire.WireError:
                    return "secret_unavailable"
        except Exception:
            return None
        finally:
            if claimed is not None:
                with self._inflight_lock:
                    self._inflight.discard(claimed)

    def _verified(self, actual_subject, envelope):
        """The caller of a genuine, well-formed command for this consumer."""
        proof = envelope.get("ephemeralproof")
        key_id = proof.get("key_id") if type(proof) is dict else None
        found = self.keys.get(key_id) if type(key_id) is str else None
        if found is None or not wire.verify_command(envelope, found[1]) or not self.operations.valid_command(envelope, actual_subject):
            return None
        ref = envelope["data"]["secret_ref"]
        if envelope["id"] != envelope["command_id"] or (ref["consumer"], ref["host"]) != (self.consumer, self.host):
            return None
        return found[0]

    def _execute(self, lease, actual_subject, envelope):
        caller = self._verified(actual_subject, envelope)
        if caller is None:
            return "secret_unavailable"
        command_id, scope, ref = envelope["command_id"], envelope["data"]["scope"], envelope["data"]["secret_ref"]
        # Before freshness and authorization: both can lapse after the command ran,
        # and "unavailable" would then invite a second run.
        recorded = self.journal.recorded(command_id, envelope["idempotency_key"], caller, envelope)
        self.require(lease)
        if recorded is not None:
            return recorded
        if not self.fresh(envelope["time"]) or not self.operations.authorize(caller, scope):
            return "secret_unavailable"
        binding = (caller, command_id, self.consumer, ref["instance"], self.host, scope_bytes(scope))
        current = ref["instance"] == self.instance

        def may_claim():
            self.require(lease)
            # A wrong binding must not burn the command that owns the handle.
            return not current or self.store.matches(ref["secret_handle"], binding) is not False

        claim = self.journal.claim(command_id, envelope["idempotency_key"], caller, envelope, may_claim=may_claim)
        self.require(lease)
        if claim != "claimed":
            return claim
        secret = self.store.redeem(ref["secret_handle"], binding) if current else None
        outcome = "secret_unavailable"
        if secret is not None:
            try:
                if self.fresh(envelope["time"]) and self.operations.authorize(caller, scope):
                    self.require(lease)
                    outcome = "execution_uncertain"
                    self.operations.perform(scope, secret)
                    outcome = "success"
            except OwnershipLost:
                raise
            except Exception:
                pass
            finally:
                wipe(secret)
        # Lost during the action: the claim stays open, so it can only ever be
        # answered as uncertain.
        self.require(lease)
        self.journal.finish(command_id, outcome)
        self.require(lease)
        return outcome

    def close(self):
        self.admitting = self.active = False
        self.store.close()
