"""The pure artifact.create pipeline (AD-10), over injected ports.

Order: validate -> ledger -> location head -> materialize + re-hash -> policy -> write ->
verify -> prune -> hubs (best effort, serial per project) -> ONE sqlite transaction (ledger
row + outbox fact + location head) -> reply -> ack -> outbox fact (``Nats-Msg-Id`` = event id).

Nothing here knows NATS, S3 or https: the bus, the store, the verifier, the policy, the hubs and
the staging bucket are ports (protocols below), so crash, replay, duplicate, supersede and
dead-letter behavior is proven against fakes before any adapter exists (stories 1.3, 1.4, 1.5).
A new adapter plugs into a port; the pipeline never changes.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable, Mapping, Protocol

from . import contract
from .contract import (
    DEFAULT_PUBLIC_BASE,
    VIDEO_HOST,
    CommandView,
    ContractViolation,
    EnvelopeInvalid,
    Recovered,
)
from .ledger import Ledger

__all__ = [
    "MAX_DELIVER",
    "Bus",
    "Delivery",
    "Hubs",
    "Material",
    "Outcome",
    "Pipeline",
    "Policy",
    "Ports",
    "Refusal",
    "StagedBlobMissing",
    "Staging",
    "Store",
    "TransientError",
    "Verifier",
    "nak_delay",
]

log = logging.getLogger("artifact_service")

MAX_DELIVER = 20
MAX_NAK_DELAY = 300
LOCK_POLL_S = 10.0  # a worker waiting for a lock sends +WPI at least this often


def nak_delay(n: int) -> float:
    """Exponential backoff for delivery ``n`` (1-based): 1, 2, 4 ... capped at 300 seconds."""
    return float(min(2 ** (max(int(n), 1) - 1), MAX_NAK_DELAY))


# --------------------------------------------------------------------------- errors


class Refusal(Exception):
    """A permanent refusal (policy, digest): the command is answered ``rejected``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class TransientError(Exception):
    """A retryable port failure (storage, verify, bus). Any port exception other than
    ``Refusal`` is treated the same way."""


class StagedBlobMissing(Exception):
    """The staging port has no object for a ``ref`` (expired or never uploaded): the command
    is answered ``failed`` (retryable); the client re-stages and resends."""


class _Failed(Exception):
    """A retryable ``failed`` answer that is not a delivery error: ledgered, acked, not final."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- ports


class Delivery(Protocol):
    """One delivered command message (JetStream in 1.3, a fake in tests)."""

    payload: bytes
    num_delivered: int
    headers: Mapping[str, str]
    # The JetStream stream sequence of the message (AD-12 order). Optional: a delivery without
    # one (a fake, a replay tool) is never ordered by sequence.
    stream_seq: int | None

    def ack(self) -> None: ...
    def nak(self, delay: float) -> None: ...
    def progress(self) -> None: ...


class Store(Protocol):
    """Writes artifact objects. ``host`` selects the bucket; ``key`` is ``prefix + path``."""

    def put(self, host: str, key: str, data: bytes, content_type: str) -> None: ...
    def list_keys(self, host: str, prefix: str) -> list[str]: ...
    def delete(self, host: str, key: str) -> None: ...


class Verifier(Protocol):
    """Reads an object back the way a consumer would (anonymous https in 1.4)."""

    def sha256(self, host: str, key: str) -> str | None: ...


class Bus(Protocol):
    def publish_reply(self, payload: bytes, msg_id: str) -> None: ...
    def publish_fact(self, payload: bytes, msg_id: str) -> None: ...


class Policy(Protocol):
    """Content policy (AD-14). Returns a ``Refusal`` to reject the command, or None."""

    def check(self, view: CommandView, items: "list[Material]") -> Refusal | None: ...


class Hubs(Protocol):
    """Rewrites the day and project index pages. Returns
    ``{"date_index_url": ..., "project_index_url": ...}`` or None."""

    def rewrite(self, view: CommandView) -> dict | None: ...


class Staging(Protocol):
    def fetch(self, sha256: str) -> bytes: ...


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Ports:
    store: Store
    verifier: Verifier
    bus: Bus
    policy: Policy
    hubs: Hubs | None = None
    staging: Staging | None = None
    clock: Callable[[], datetime] = _utcnow


@dataclass(frozen=True)
class Material:
    """One file's verified bytes (never persisted, never logged)."""

    file: contract.FileSpec
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class Outcome:
    disposition: str  # "acked" | "nak" | "dropped"
    state: str | None = None
    command_id: str | None = None
    replayed: bool = False
    delay: float | None = None
    code: str | None = None
    kind: str | None = None  # the validated command's kind and host, when a view exists (metrics)
    host: str | None = None


# --------------------------------------------------------------------------- pipeline


class Pipeline:
    def __init__(
        self, ledger: Ledger, ports: Ports, public_base: str = DEFAULT_PUBLIC_BASE
    ) -> None:
        self.ledger = ledger
        self.ports = ports
        self.public_base = public_base.rstrip("/")
        self._mutex = threading.Lock()
        self._inflight: set[str] = set()
        self._location_locks: dict[str, list] = {}  # location -> [Lock, refcount]
        self._project_locks: dict[str, threading.Lock] = {}
        self._drain_lock = threading.Lock()

    # ------------------------------------------------------------------ entry point

    def handle(self, delivery: Delivery) -> Outcome:
        """Process one delivery to a disposition (ack, nak or drop). Never raises for a port
        failure; a ``BaseException`` (process death) propagates and the restart replays it."""
        try:
            envelope = json.loads(delivery.payload)
        except (ValueError, TypeError, RecursionError):
            envelope = None
        rec = contract.recover_ids(envelope)
        if rec is None:
            # Nothing to answer: no command_id, slug or key. Ack so it is not redelivered 20 times.
            delivery.ack()
            return Outcome("acked", code="unrecoverable")

        if not self._begin(rec.command_id):
            delivery.ack()  # in flight in this process: the running copy answers (AD-12)
            return Outcome("dropped", command_id=rec.command_id)
        try:
            outcome = self._run(delivery, envelope, rec)
        finally:
            self._end(rec.command_id)
        if outcome.disposition == "acked":
            self._drain_quietly()
        return outcome

    def drain_outbox(self) -> int:
        """Publish pending facts (``Nats-Msg-Id`` = event id) and mark them. Stops at the first
        bus failure and leaves the rest pending. Returns the number published."""
        published = 0
        with self._drain_lock:
            for event_id, _command_id, envelope_json in self.ledger.pending_outbox():
                try:
                    self.ports.bus.publish_fact(envelope_json.encode("utf-8"), event_id)
                except Exception as exc:
                    log.warning("fact %s stays in the outbox (%s)", event_id, type(exc).__name__)
                    break
                self.ledger.mark_published(event_id, contract.iso(self.ports.clock()))
                published += 1
        return published

    # ------------------------------------------------------------------ bookkeeping

    def _begin(self, command_id: str) -> bool:
        with self._mutex:
            if command_id in self._inflight:
                return False
            self._inflight.add(command_id)
            return True

    def _end(self, command_id: str) -> None:
        with self._mutex:
            self._inflight.discard(command_id)

    @staticmethod
    def _acquire(lock: threading.Lock, delivery: Delivery | None) -> None:
        """Take ``lock``, sending ``+WPI`` while waiting: a worker queued behind a long folder
        publish must not let ``ack_wait`` redeliver its command (the in-flight guard would ack
        the redelivery away and a later nak of the original would be lost)."""
        if delivery is None:
            lock.acquire()
            return
        while not lock.acquire(timeout=LOCK_POLL_S):
            delivery.progress()

    @contextmanager
    def _location(self, key: str, delivery: Delivery | None = None):
        """Per-location serial lock, refcounted so the registry does not grow."""
        with self._mutex:
            entry = self._location_locks.get(key)
            if entry is None:
                entry = self._location_locks[key] = [threading.Lock(), 0]
            entry[1] += 1
        try:
            self._acquire(entry[0], delivery)
            try:
                yield
            finally:
                entry[0].release()
        finally:
            with self._mutex:
                entry[1] -= 1
                if entry[1] == 0:
                    self._location_locks.pop(key, None)

    def _project_lock(self, slug: str) -> threading.Lock:
        with self._mutex:
            return self._project_locks.setdefault(slug, threading.Lock())

    def _drain_quietly(self) -> None:
        try:
            self.drain_outbox()
        except Exception as exc:  # the facts stay pending; a later drain publishes them
            log.warning("outbox drain failed (%s)", type(exc).__name__)

    # ------------------------------------------------------------------ run

    def _run(self, delivery: Delivery, envelope: dict, rec: Recovered) -> Outcome:
        view: CommandView | None = None
        try:
            delivery.progress()
            try:
                view = contract.validate_command(envelope)
                if view.host == VIDEO_HOST:
                    # The contract accepts video/gallery (story 3.1) but nothing serves them until
                    # story 3.2: a retry cannot help, so answer once, store nothing, and never let
                    # the command reach the page/file/folder write path.
                    return self._answer_error(
                        delivery, rec, view, "rejected", "kind_not_served",
                        f"kind {view.kind!r} is not served yet", retryable=False,
                    )
                self._prebuild(view)
            except (ContractViolation, EnvelopeInvalid) as exc:
                message = str(exc)
                if isinstance(exc, EnvelopeInvalid):
                    # jsonschema's trailing message can echo the offending instance (inline
                    # bytes): keep only "...validation against <schema> at <loc>".
                    message = message.split(": ", 1)[0]
                return self._answer_error(
                    delivery, rec, None, "rejected", "contract_violation", message, retryable=False
                )
            try:
                return self._process(delivery, view, rec)
            except Refusal as refusal:
                return self._answer_error(
                    delivery, rec, view, "rejected", refusal.code, refusal.message, retryable=False
                )
            except (_Failed, StagedBlobMissing) as failure:
                code = getattr(failure, "code", "staged_blob_missing")
                message = getattr(failure, "message", "a staged blob is missing; re-stage and resend")
                return self._answer_error(
                    delivery, rec, view, "failed", code, message, retryable=True, final=False
                )
        except Exception as exc:  # port failures and anything unforeseen are transient
            return self._transient(delivery, rec, view, exc)

    def _prebuild(self, view: CommandView) -> None:
        """Build the published fact and reply (both pure) before anything is written. They check
        limits the command schema does not have (an entry URL over 2048 characters, a title), and a
        command that cannot be answered must be rejected with nothing stored, not retried after its
        bytes are already public (AD-10)."""
        now = self.ports.clock()
        fact = contract.build_fact(view, now=now, public_base=self.public_base)
        contract.build_reply(
            **self._reply_ids(view),
            state="published",
            now=now,
            view=view,
            public_base=self.public_base,
            event_ids=[fact["id"]],
        )

    def _process(self, delivery: Delivery, view: CommandView, rec: Recovered) -> Outcome:
        ports = self.ports
        delivery.progress()

        stored = self.ledger.final_reply(view.command_id)
        if stored is not None:
            return self._replay(delivery, stored)

        with self._location(view.location, delivery):
            delivery.progress()
            head = self.ledger.head(view.location)
            now = ports.clock()

            if (
                head is not None
                and head["head_key"] == view.idempotency_key
                and head["head_meta_sha256"] == view.meta_sha256
                and not head["deleted"]
                and self._head_is_served(delivery, view)
            ):
                reply = contract.build_reply(
                    **self._reply_ids(view),
                    state="duplicate",
                    now=now,
                    view=view,
                    public_base=self.public_base,
                    event_ids=[contract.fact_event_id(view, self.public_base)],
                )
                # A duplicate is still the newest request: it moves the watermark and the head
                # sequence, so an older late resend cannot overwrite the head afterwards.
                return self._commit_and_answer(
                    delivery,
                    view,
                    reply,
                    final=True,
                    now=now,
                    location=self._location_row(delivery, view, head),
                )

            if head is not None and (
                self._is_late_resend(delivery, view, head) or self._is_out_of_order(delivery, view, head)
            ):
                reply = contract.build_reply(
                    **self._reply_ids(view),
                    state="superseded",
                    now=now,
                    view=view,
                    public_base=self.public_base,
                )
                return self._commit_and_answer(delivery, view, reply, final=True, now=now)

            items = self._materialize(delivery, view)
            refusal = ports.policy.check(view, items)
            if refusal is not None:
                raise refusal
            delivery.progress()
            self._write(delivery, view, items)
            self._verify(delivery, view)
            self._prune(delivery, view)
            indexes = self._rewrite_hubs(delivery, view)

            now = ports.clock()
            fact = contract.build_fact(view, now=now, public_base=self.public_base)
            reply = contract.build_reply(
                **self._reply_ids(view),
                state="published",
                now=now,
                view=view,
                public_base=self.public_base,
                event_ids=[fact["id"]],
                indexes=indexes,
            )
            location = self._location_row(delivery, view, head)
            outbox = {"event_id": fact["id"], "envelope_json": contract.dumps(fact)}
            return self._commit_and_answer(
                delivery, view, reply, final=True, now=now, outbox=outbox, location=location
            )

    # ------------------------------------------------------------------ steps

    @staticmethod
    def _reply_ids(view: CommandView) -> dict:
        return {
            "command_id": view.command_id,
            "idempotency_key": view.idempotency_key,
            "slug": view.slug,
            "correlation_id": view.correlation_id,
            "actor": view.actor,
        }

    def _location_row(self, delivery: Delivery, view: CommandView, head: dict | None) -> dict:
        """The location head after ``view`` is applied (or answered ``duplicate``): the watermark
        never moves backwards and ``head_seq`` is the highest stream sequence seen for it."""
        watermark = view.requested_at
        head_seq = self._stream_seq(delivery)
        if head is not None:
            watermark = max(watermark, contract.parse_time(head["watermark"]))
            if head.get("head_seq") is not None:
                head_seq = max(head_seq or 0, int(head["head_seq"]))
        return {
            "location": view.location,
            "artifact_id": view.artifact_id,
            "head_key": view.idempotency_key,
            "head_meta_sha256": view.meta_sha256,
            "watermark": contract.iso(watermark),
            "deleted": 0,
            "share_token_sha256": view.share_token_sha256,
            "head_seq": head_seq,
        }

    @staticmethod
    def _stream_seq(delivery: Delivery) -> int | None:
        seq = getattr(delivery, "stream_seq", None)
        return seq if isinstance(seq, int) and not isinstance(seq, bool) and seq > 0 else None

    def _is_out_of_order(self, delivery: Delivery, view: CommandView, head: dict) -> bool:
        """AD-12: commands for one location apply in stream-sequence order. A delivery whose
        sequence is below the one already applied (an old redelivery, or a worker that lost the
        race for the location lock) must not overwrite newer bytes.

        "Newer" is the producer's intent, not the sequence alone: a delivery that is later than the
        location's watermark (``requested_at`` strictly newer) is never overwritten by something
        older, so it applies even when a late ``Bb-Resend`` (a high sequence, an old intent) was
        answered first and moved ``head_seq`` past it. A tie on the clock falls back to the sequence."""
        seq = self._stream_seq(delivery)
        applied = head.get("head_seq")
        if seq is None or applied is None or seq >= int(applied):
            return False
        return view.requested_at <= contract.parse_time(head["watermark"])

    def _head_is_served(self, delivery: Delivery, view: CommandView) -> bool:
        """The ledger says the head matches; confirm the storage still serves those bytes before
        answering ``duplicate``. A direct write by the legacy ``publish.py`` path (it does not
        touch the ledger) or a lost object makes the answer false, so the write path runs."""
        for spec in view.files:
            delivery.progress()
            if self.ports.verifier.sha256(view.host, view.prefix + spec.path) != spec.sha256:
                return False
        return True

    @staticmethod
    def _is_late_resend(delivery: Delivery, view: CommandView, head: dict) -> bool:
        """AD-12: only a command the client marked ``Bb-Resend`` can be superseded, and only
        when it is older than the location's watermark. A first attempt never is."""
        headers = {str(k).lower(): v for k, v in dict(delivery.headers or {}).items()}
        raw = headers.get("bb-resend")
        try:
            resend = raw is not None and int(str(raw).strip()) >= 1
        except ValueError:
            resend = False
        if not resend:
            return False
        return view.requested_at < contract.parse_time(head["watermark"])

    def _materialize(self, delivery: Delivery, view: CommandView) -> list[Material]:
        if any(f.ref for f in view.files) and self.ports.staging is None:
            raise _Failed("staging_unavailable", "the claim-check staging bucket is not available")
        items: list[Material] = []
        for index, spec in enumerate(view.files):
            delivery.progress()
            if spec.ref is not None:
                data = self.ports.staging.fetch(spec.sha256)  # type: ignore[union-attr]
            else:
                data = self._decode_inline(spec, index)
            if len(data) != spec.bytes or hashlib.sha256(data).hexdigest() != spec.sha256:
                raise Refusal(
                    "digest_mismatch",
                    f"files[{index}] does not match its declared sha256 and byte length",
                )
            items.append(Material(spec, data))
        return items

    @staticmethod
    def _decode_inline(spec: contract.FileSpec, index: int) -> bytes:
        try:
            if spec.encoding == "base64":
                return base64.b64decode(spec.data or "", validate=True)
            return (spec.data or "").encode("utf-8")
        except (binascii.Error, ValueError):
            raise Refusal("digest_mismatch", f"files[{index}] inline data cannot be decoded") from None

    def _write(self, delivery: Delivery, view: CommandView, items: list[Material]) -> None:
        for item in items:
            delivery.progress()
            self.ports.store.put(
                view.host,
                view.prefix + item.file.path,
                item.data,
                contract.content_type_for(item.file.media_type),
            )

    def _verify(self, delivery: Delivery, view: CommandView) -> None:
        for spec in view.files:
            delivery.progress()
            got = self.ports.verifier.sha256(view.host, view.prefix + spec.path)
            if got != spec.sha256:
                raise TransientError("an object did not verify after write")

    def _prune(self, delivery: Delivery, view: CommandView) -> None:
        delivery.progress()
        keep = {view.prefix + f.path for f in view.files}
        for key in self.ports.store.list_keys(view.host, view.prefix):
            # Only this location's own prefix (trailing "/"): a sibling name is never touched.
            if key.startswith(view.prefix) and key not in keep:
                delivery.progress()
                self.ports.store.delete(view.host, key)

    def _rewrite_hubs(self, delivery: Delivery, view: CommandView) -> dict | None:
        hubs = self.ports.hubs
        if hubs is None or view.host != "minio-projects" or not view.index:
            return None
        delivery.progress()
        lock = self._project_lock(view.slug)
        self._acquire(lock, delivery)
        try:
            try:
                result = hubs.rewrite(view)
            except Exception as exc:  # best effort: the artifact is already stored and verified
                log.warning("hub rewrite failed for %s (%s)", view.command_id, type(exc).__name__)
                return None
        finally:
            lock.release()
        if (
            isinstance(result, dict)
            and isinstance(result.get("date_index_url"), str)
            and isinstance(result.get("project_index_url"), str)
        ):
            return {"date_index_url": result["date_index_url"], "project_index_url": result["project_index_url"]}
        return None

    # ------------------------------------------------------------------ answering

    def _commit_and_answer(
        self,
        delivery: Delivery,
        view: CommandView | None,
        reply: dict,
        *,
        final: bool,
        now: datetime,
        outbox: dict | None = None,
        location: dict | None = None,
        dead_letter: dict | None = None,
    ) -> Outcome:
        """The one commit, then reply, then ack."""
        reply_json = contract.dumps(reply)
        data = reply["data"]
        committed = self.ledger.commit(
            command_id=data["command_id"],
            idempotency_key=data["idempotency_key"],
            artifact_id=view.artifact_id if view else None,
            state=data["state"],
            final=final,
            reply_json=reply_json,
            now=contract.iso(now),
            outbox=outbox,
            location=location,
            dead_letter=dead_letter,
        )
        if not committed:  # a final row appeared first: answer from it
            stored = self.ledger.final_reply(data["command_id"])
            if stored is not None:
                return self._replay(delivery, stored)
        self.ports.bus.publish_reply(reply_json.encode("utf-8"), reply["id"])
        delivery.ack()
        return Outcome(
            "acked",
            state=data["state"],
            command_id=data["command_id"],
            kind=view.kind if view else None,
            host=view.host if view else None,
        )

    def _replay(self, delivery: Delivery, stored: str) -> Outcome:
        """A final row exists: resend its reply byte-identical, no new write, no new fact."""
        reply = json.loads(stored)
        self.ports.bus.publish_reply(stored.encode("utf-8"), reply["id"])
        delivery.ack()
        return Outcome(
            "acked", state=reply["data"]["state"], command_id=reply["data"]["command_id"], replayed=True
        )

    def _answer_error(
        self,
        delivery: Delivery,
        rec: Recovered,
        view: CommandView | None,
        state: str,
        code: str,
        message: str,
        *,
        retryable: bool,
        final: bool = True,
    ) -> Outcome:
        now = self.ports.clock()
        reply = contract.build_reply(
            command_id=rec.command_id,
            idempotency_key=rec.idempotency_key,
            slug=rec.slug,
            correlation_id=rec.correlation_id,
            actor=rec.actor,
            state=state,
            now=now,
            error={"code": code, "message": message, "retryable": retryable},
            secrets=rec.secrets,
        )
        outcome = self._commit_and_answer(delivery, view, reply, final=final, now=now)
        return replace(outcome, code=code)

    # ------------------------------------------------------------------ failure

    def _transient(
        self, delivery: Delivery, rec: Recovered, view: CommandView | None, exc: Exception
    ) -> Outcome:
        n = int(delivery.num_delivered)
        log.warning("command %s transient failure on delivery %d (%s)", rec.command_id, n, type(exc).__name__)
        if n < MAX_DELIVER:
            delay = nak_delay(n)
            delivery.nak(delay)
            return Outcome(
                "nak",
                command_id=rec.command_id,
                delay=delay,
                kind=view.kind if view else None,
                host=view.host if view else None,
            )
        try:
            return self._exhausted(delivery, rec, view, exc, n)
        except Exception as inner:  # even the dead-letter path failed: last resort
            log.error("command %s could not be dead-lettered (%s)", rec.command_id, type(inner).__name__)
            try:
                delivery.nak(nak_delay(n))
            except Exception:
                pass
            return Outcome("nak", command_id=rec.command_id, delay=nak_delay(n), code="retries_exhausted")

    def _exhausted(
        self, delivery: Delivery, rec: Recovered, view: CommandView | None, exc: Exception, n: int
    ) -> Outcome:
        """Delivery 20 failed: reply ``failed`` and dead-letter (ids and error only)."""
        stored = self.ledger.final_reply(rec.command_id)
        if stored is not None:  # already answered; only the resend of that answer failed
            try:
                self._replay(delivery, stored)
            except Exception:
                delivery.ack()
            return Outcome("acked", command_id=rec.command_id, code="retries_exhausted")
        now = self.ports.clock()
        text = contract._scrub(f"{type(exc).__name__}: {exc}", rec.secrets)
        reply = contract.build_reply(
            command_id=rec.command_id,
            idempotency_key=rec.idempotency_key,
            slug=rec.slug,
            correlation_id=rec.correlation_id,
            actor=rec.actor,
            state="failed",
            now=now,
            error={
                "code": "retries_exhausted",
                "message": f"retries exhausted after {n} deliveries ({type(exc).__name__})",
                "retryable": True,
            },
            secrets=rec.secrets,
        )
        dead_letter = {
            "command_id": rec.command_id,
            "idempotency_key": rec.idempotency_key,
            "artifact_id": view.artifact_id if view else None,
            "error_code": "retries_exhausted",
            "error": text[:500],
            "deliveries": n,
        }
        outcome = self._commit_and_answer(
            delivery, view, reply, final=False, now=now, dead_letter=dead_letter
        )
        return replace(outcome, code="retries_exhausted")
