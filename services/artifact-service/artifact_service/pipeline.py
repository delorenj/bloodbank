"""The pure artifact.create and artifact.delete pipeline (AD-10), over injected ports.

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
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, Protocol

from . import contract
from .contract import (
    DEFAULT_PUBLIC_BASE,
    DEFAULT_VIDEO_BASE,
    VIDEO_HOST,
    CommandView,
    ContractViolation,
    DeleteView,
    EnvelopeInvalid,
    Recovered,
    SchemaUnavailable,
)
from .ledger import Ledger
from .video import (
    GALLERY_MANIFEST,
    PAGE_CACHE,
    Encoded,
    MediaRejected,
    NoSpace,
    VideoEncoder,
    Workspace,
    hash_file,
)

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
    "Purger",
    "Refusal",
    "StagedBlobMissing",
    "Staging",
    "Store",
    "TransientError",
    "Verifier",
    "VideoCheck",
    "VideoSink",
    "nak_delay",
]

log = logging.getLogger("artifact_service")

MAX_DELIVER = 20
MAX_NAK_DELAY = 300
LOCK_POLL_S = 10.0  # a worker waiting for a lock sends +WPI at least this often
FAST_LANE_MAX_BYTES = 1 << 30  # DW-17: the fast lane holds every file in memory; mirrored in skillex bus.py
DISK_MESSAGE = "not enough free disk on the encoder to take this source; free space and resend"
# DW-22: a retryable `failed` row nobody has resent for this long is `abandoned`. Longer than everything that
# can still rescue it: the staging ILM is 10 days, the command stream keeps a message 1 day, and the client's
# resend backoff tops out at 1 day. A resend that still arrives re-runs the pipeline regardless.
ABANDON_AFTER = timedelta(days=14)
HEARTBEAT_S = 10.0  # +WPI cadence while a blocking port call (a staging download, a sink upload) runs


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
    """Reads an object back the way a consumer would: anonymous https for a public host, an
    authenticated read for ``minio-private`` (no consumer reads it anonymously)."""

    def sha256(self, host: str, key: str) -> str | None: ...


class Bus(Protocol):
    """``subject`` is the envelope's own subject (create and delete answer on different ones); a bus
    asked without one falls back to the create subjects."""

    def publish_reply(self, payload: bytes, msg_id: str, subject: str | None = None) -> None: ...
    def publish_fact(self, payload: bytes, msg_id: str, subject: str | None = None) -> None: ...


class Policy(Protocol):
    """Content policy (AD-14). Returns a ``Refusal`` to reject the command, or None."""

    def check(
        self, view: CommandView, items: "list[Material]", progress: Callable[[], None] | None = None
    ) -> Refusal | None:
        """``progress`` keeps the delivery alive across a long scan (``re`` holds the GIL, so no heartbeat can)."""
        ...


class Hubs(Protocol):
    """Rewrites the day and project index pages. Returns
    ``{"date_index_url": ..., "project_index_url": ...}`` or None."""

    def rewrite(self, view: "CommandView | DeleteView") -> dict | None: ...


class Staging(Protocol):
    def fetch(self, sha256: str) -> bytes: ...

    # Optional: stream a blob to ``dest`` (multi-GB video sources never sit in memory). A staging
    # port without it is read through ``fetch`` and written out.
    # def fetch_to(self, sha256: str, dest: Path) -> None: ...


class VideoSink(Protocol):
    """Where a video's encoded objects go; keys are ``<token>/<path>``. A local directory
    (``video.LocalVideoSink``) or R2 (``adapters.r2_store.R2VideoSink``, story 3.3). ``put_file``
    stores ``sha256`` with the object and ``sha256(key)`` answers from it (R2: ``head_object``
    metadata), so a duplicate check or a verify never reads video bytes back."""

    def put_file(self, key: str, path: Path, content_type: str, cache_control: str, sha256: str) -> None: ...
    def list_keys(self, prefix: str) -> list[str]: ...
    def delete(self, key: str) -> None: ...
    def sha256(self, key: str) -> str | None: ...
    def find_token(self, name: str) -> str | None:
        """The token of the page ``<token>/<name>`` (the newest when several), else None."""
        ...

    def find_tokens(self, name: str) -> list[str]:
        """Every token whose ``<token>/<name>`` page exists (a delete takes all of them down)."""
        ...


class Purger(Protocol):
    """Evicts URLs from the CDN edge (Cloudflare in 3.3). Raises when the purge failed."""

    def purge(self, urls: list[str]) -> None: ...


class VideoCheck(Protocol):
    """The anonymous public read of a published video object (AD-10). Raises when the bytes served
    are not the bytes written: ``full`` hashes the whole body, otherwise a HEAD checks the length."""

    def check(self, url: str, sha256: str, size: int, full: bool) -> None: ...


@contextmanager
def _heartbeat(delivery: Delivery):
    """``+WPI`` every ``HEARTBEAT_S`` while a blocking port call runs (a multi-GB download or upload
    would otherwise outlive ``ack_wait``)."""
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(HEARTBEAT_S):
            try:
                delivery.progress()
            except Exception:  # a failed progress ack never fails the command
                pass

    thread = threading.Thread(target=beat, name="artifact-heartbeat", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1.0)


def _safe_tick(delivery: Delivery) -> Callable[[], None]:
    """A progress callback that cannot fail the encode: a dead delivery's error is logged, not raised."""

    def tick() -> None:
        try:
            delivery.progress()
        except Exception as exc:
            log.warning("progress callback failed (%s)", type(exc).__name__)

    return tick


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _subject_of(envelope_json: str) -> str | None:
    """The ``subject`` an envelope names for itself, else None (the bus then uses its default)."""
    try:
        subject = json.loads(envelope_json).get("subject")
    except (ValueError, AttributeError, RecursionError):
        return None
    return subject if isinstance(subject, str) and subject else None


@dataclass
class Ports:
    store: Store
    verifier: Verifier
    bus: Bus
    policy: Policy
    hubs: Hubs | None = None
    staging: Staging | None = None
    clock: Callable[[], datetime] = _utcnow
    # Kinds ``video`` and ``gallery`` are served only when BOTH are set (stories 3.2, 3.4).
    video: VideoSink | None = None
    encoder: VideoEncoder | None = None
    # Optional (story 3.3): without a purger nothing is evicted and the prune is not gated on it;
    # without a check the public read is skipped. The live unit wires both with R2.
    purger: Purger | None = None
    video_check: VideoCheck | None = None


@dataclass(frozen=True)
class Material:
    """One file's verified bytes (never persisted, never logged)."""

    file: contract.FileSpec
    data: bytes = field(repr=False)


class _RunBox:
    """What ``_dispatch`` learned that ``_run`` needs after the answer (the video work dir)."""

    workspace: Workspace | None = None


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
        self,
        ledger: Ledger,
        ports: Ports,
        public_base: str = DEFAULT_PUBLIC_BASE,
        video_base: str = DEFAULT_VIDEO_BASE,
    ) -> None:
        self.ledger = ledger
        self.ports = ports
        self.public_base = public_base.rstrip("/")
        self.video_base = video_base.rstrip("/")
        self._mutex = threading.Lock()
        self._inflight: set[str] = set()
        self._location_locks: dict[str, list] = {}  # location -> [Lock, refcount]
        self._project_locks: dict[str, threading.Lock] = {}
        self._drain_lock = threading.Lock()
        if ports.encoder is not None:
            try:
                ports.encoder.recover()  # crash leftovers and stale finished encodes
            except Exception as exc:
                log.warning("work dir recovery failed (%s)", type(exc).__name__)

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
                    self.ports.bus.publish_fact(
                        envelope_json.encode("utf-8"), event_id, subject=_subject_of(envelope_json)
                    )
                except Exception as exc:
                    log.warning("fact %s stays in the outbox (%s)", event_id, type(exc).__name__)
                    break
                self.ledger.mark_published(event_id, contract.iso(self.ports.clock()))
                published += 1
        return published

    def sweep_orphans(self) -> list[str]:
        """DW-22: mark retryable ``failed`` rows older than ``ABANDON_AFTER`` as ``abandoned`` (final, so
        they stop counting as non-final in parity). Returns the command ids; ids only are logged."""
        found = self.ledger.abandon_stale(contract.iso(self.ports.clock() - ABANDON_AFTER))
        for command_id in found:
            log.info("command %s abandoned: failed and not resent for %d days", command_id, ABANDON_AFTER.days)
        return found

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
        box = _RunBox()
        outcome = self._dispatch(delivery, envelope, rec, box)
        if box.workspace is not None:
            # After the answer, never before: a nak keeps a finished encode for the resume, every
            # other answer (published, duplicate, rejected, failed, exhausted) leaves nothing behind.
            # A crash (BaseException) skips this on purpose: recover() sweeps it at restart.
            try:
                if outcome.disposition == "nak":
                    box.workspace.discard_partial()
                else:
                    box.workspace.remove()
            except Exception as exc:
                log.warning("work dir cleanup failed (%s)", type(exc).__name__)
        return outcome

    def _serves(self, view: CommandView) -> bool:
        """Is this command's kind served by this process? video and gallery only with a sink and an
        encoder (so a fact never names a v.delo.sh URL whose bytes were not written)."""
        if view.host != VIDEO_HOST:
            return True
        return (
            view.kind in ("video", "gallery")
            and self.ports.video is not None
            and self.ports.encoder is not None
        )

    def _dispatch(self, delivery: Delivery, envelope: dict, rec: Recovered, box: "_RunBox") -> Outcome:
        if rec.type == contract.DELETE_TYPE:
            return self._dispatch_delete(delivery, envelope, rec)
        view: CommandView | None = None
        try:
            delivery.progress()
            try:
                view = contract.validate_command(envelope, self.public_base, self.video_base)
                if not self._serves(view):
                    # Valid, but nothing here serves the kind: a retry cannot help, so answer once,
                    # store nothing, and never let it reach the page/file/folder write path.
                    return self._answer_error(
                        delivery, rec, view, "rejected", "kind_not_served",
                        f"kind {view.kind!r} is not served yet", retryable=False,
                    )
                self._prebuild(view)
            except SchemaUnavailable:
                raise  # a missing or unreadable registered schema is the checker's fault: transient (nak), never contract_violation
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
                if view.host == VIDEO_HOST:
                    box.workspace = self.ports.encoder.workspace(view.idempotency_key)  # type: ignore[union-attr]
                    return self._process_video(delivery, view, box.workspace)
                return self._process(delivery, view, rec)
            except Refusal as refusal:
                return self._answer_error(
                    delivery, rec, view, "rejected", refusal.code, refusal.message, retryable=False
                )
            except MediaRejected as media:  # deterministic: the same file fails the same way again
                return self._answer_error(
                    delivery, rec, view, "rejected", media.code, media.message, retryable=False
                )
            except NoSpace:  # the disk filled mid-encode: the pre-encode check's answer, retryable
                return self._answer_error(
                    delivery, rec, view, "failed", "insufficient_disk", DISK_MESSAGE, retryable=True, final=False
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
        bytes are already public (AD-10). A video's fact needs its outputs, so only its reply is
        built here."""
        now = self.ports.clock()
        if view.host == VIDEO_HOST:
            contract.build_reply(
                **self._reply_ids(view),
                state="accepted",
                now=now,
                view=view,
                public_base=self.public_base,
                video_base=self.video_base,
            )
            return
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
            view = self._claimed(view, head)
            now = ports.clock()

            if (
                head is not None
                and head["head_key"] == view.dedupe_key
                and head["head_meta_sha256"] == view.meta_sha256
                and not head["deleted"]
                and self._head_is_served(delivery, view)
            ):
                fact_id = contract.fact_event_id(view, self.public_base)
                reply = contract.build_reply(
                    **self._reply_ids(view),
                    state="duplicate",
                    now=now,
                    view=view,
                    public_base=self.public_base,
                    event_ids=[fact_id],
                )
                # A duplicate is still the newest request: it moves the watermark and the head
                # sequence, so an older late resend cannot overwrite the head afterwards.
                return self._commit_and_answer(
                    delivery,
                    view,
                    reply,
                    final=True,
                    now=now,
                    location=self._location_row(delivery, view, head, fact_id=fact_id),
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
            refusal = ports.policy.check(view, items, progress=_safe_tick(delivery))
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
            location = self._location_row(delivery, view, head, fact_id=fact["id"])
            outbox = {"event_id": fact["id"], "envelope_json": contract.dumps(fact)}
            return self._commit_and_answer(
                delivery, view, reply, final=True, now=now, outbox=outbox, location=location
            )

    # ------------------------------------------------------------------ delete (story 5.3)

    def _dispatch_delete(self, delivery: Delivery, envelope: dict, rec: Recovered) -> Outcome:
        """``artifact.delete``: validate, build the answer once (so a command that cannot be answered is
        refused before anything is deleted), then the delete itself. Errors map as create's do."""
        view: DeleteView | None = None
        try:
            delivery.progress()
            try:
                view = contract.validate_delete(envelope)
                now = self.ports.clock()
                fact = contract.build_deleted_fact(view, now=now, objects_deleted=0)
                contract.build_delete_reply(
                    **self._reply_ids(view), state="deleted", now=now, view=view, event_ids=[fact["id"]]
                )
            except SchemaUnavailable:
                raise  # a missing or unreadable registered schema is the checker's fault: transient (nak), never contract_violation
            except (ContractViolation, EnvelopeInvalid) as exc:
                message = str(exc)
                if isinstance(exc, EnvelopeInvalid):
                    message = message.split(": ", 1)[0]  # jsonschema's tail can echo the instance
                return self._answer_error(
                    delivery, rec, None, "rejected", "contract_violation", message, retryable=False
                )
            try:
                return self._process_delete(delivery, view, rec)
            except Refusal as refusal:
                return self._answer_error(
                    delivery, rec, view, "rejected", refusal.code, refusal.message, retryable=False
                )
        except Exception as exc:  # port failures and anything unforeseen are transient
            return self._transient(delivery, rec, view, exc)

    def _delete_reply(
        self, view: DeleteView, state: str, now: datetime, objects_deleted: int, event_ids: list[str] | None = None
    ) -> dict:
        return contract.build_delete_reply(
            **self._reply_ids(view),
            state=state,
            now=now,
            view=view,
            objects_deleted=objects_deleted,
            event_ids=event_ids,
        )

    def _process_delete(self, delivery: Delivery, view: DeleteView, rec: Recovered) -> Outcome:
        """Order: final-row replay, host check, location lock, head (superseded), collect keys, queue the
        edge purge (r2-video), delete the keys, purge the queue (r2-video), hubs, ONE commit (ledger row,
        the ``deleted`` fact, the tombstone), reply, ack."""
        ports = self.ports
        delivery.progress()

        stored = self.ledger.final_reply(view.command_id)
        if stored is not None:
            return self._replay(delivery, stored)
        video = view.host == VIDEO_HOST
        if video and ports.video is None:
            return self._answer_error(
                delivery, rec, view, "rejected", "host_not_served",
                "r2-video is not served by this service", retryable=False,
            )

        with self._location(view.location, delivery):
            delivery.progress()
            head = self.ledger.head(view.location)
            view = self._retiring(view, head)
            now = ports.clock()

            # The same watermark and sequence rules as create: an older intent that arrives late
            # (a Bb-Resend, or a sequence below the one applied) deletes nothing.
            if head is not None and (
                self._is_late_resend(delivery, view, head) or self._is_out_of_order(delivery, view, head)
            ):
                reply = self._delete_reply(view, "superseded", now, 0)
                return self._commit_and_answer(delivery, view, reply, final=True, now=now)

            keys = self._delete_keys_of(delivery, view)
            if video:
                # Queued BEFORE the first object goes: a purge that fails after the objects are gone
                # must still happen on the redelivery, which will find nothing left to list.
                self.ledger.queue_purge(
                    view.command_id, [self._video_url(key) for key in keys], contract.iso(now)
                )
            # r2-video: each token's page goes LAST, so a redelivery after a partial delete still finds an
            # unbound token through its page (find_tokens) and takes the rest of its media.
            self._delete_objects(delivery, view, list(reversed(keys)) if video else keys)
            if video:
                objects_deleted = len(self.ledger.queued_purges(view.command_id))
                self._purge_queued(delivery, view)
                self.ledger.release_video_name(view.name)
            else:
                objects_deleted = len(keys)
            existed = head is not None and not head["deleted"]
            state = "deleted" if objects_deleted > 0 or existed else "absent"
            if view.host == "minio-projects" and state == "deleted":
                # Whenever the page is gone (also a redelivery after a crash that already removed the
                # objects, or a live head whose objects were already gone): never on `absent`.
                self._rewrite_hubs(delivery, view)  # best effort: the objects are already gone
            now = ports.clock()
            location = self._delete_location_row(delivery, view, head)
            if state == "deleted":
                fact = contract.build_deleted_fact(view, now=now, objects_deleted=objects_deleted)
                reply = self._delete_reply(view, "deleted", now, objects_deleted, event_ids=[fact["id"]])
                outbox = {"event_id": fact["id"], "envelope_json": contract.dumps(fact)}
            else:
                reply = self._delete_reply(view, "absent", now, 0)
                outbox = None
            outcome = self._commit_and_answer(
                delivery, view, reply, final=True, now=now, outbox=outbox, location=location
            )
            if video:
                # Cleared only once the answer is committed: a crash between the purge and the commit
                # redelivers with the queue intact, so the count (and the `deleted` state) survive.
                self.ledger.clear_purges(view.command_id)
            return outcome

    def _delete_keys_of(self, delivery: Delivery, view: DeleteView) -> list[str]:
        """Every key this delete takes down, only ever under the artifact's own prefix (a sibling name
        is never touched). r2-video: the name's ledger binding plus every token that holds the name,
        each whole ``<token>/`` prefix, the page first."""
        delivery.progress()
        if view.host != VIDEO_HOST:
            prefix = view.prefix or ""
            with _heartbeat(delivery):
                return sorted(k for k in self.ports.store.list_keys(view.host, prefix) if k.startswith(prefix))
        sink = self.ports.video
        tokens: list[str] = []
        bound = self.ledger.video_token(view.name)
        if bound:
            tokens.append(bound)
        with _heartbeat(delivery):
            for token in sink.find_tokens(view.name):  # type: ignore[union-attr]
                if token not in tokens:
                    tokens.append(token)
            keys: list[str] = []
            for token in tokens:
                delivery.progress()
                prefix = f"{token}/"
                found = sorted(k for k in sink.list_keys(prefix) if k.startswith(prefix))  # type: ignore[union-attr]
                keys += sorted(found, key=lambda k: k != f"{token}/{view.name}")  # the page first
        return keys

    def _delete_objects(self, delivery: Delivery, view: DeleteView, keys: list[str]) -> None:
        for key in keys:
            delivery.progress()
            if view.host == VIDEO_HOST:
                with _heartbeat(delivery):
                    self.ports.video.delete(key)  # type: ignore[union-attr]
            else:
                with _heartbeat(delivery):
                    self.ports.store.delete(view.host, key)

    def _purge_queued(self, delivery: Delivery, view: DeleteView) -> None:
        """Purge this command's queued edge URLs (pages first, as queued). A failure is transient: the
        URLs stay queued and the redelivery purges them. The queue is cleared after the commit."""
        queued = self.ledger.queued_purges(view.command_id)
        if queued and self.ports.purger is not None:
            delivery.progress()
            with _heartbeat(delivery):
                try:
                    self.ports.purger.purge(queued)
                except Exception as exc:
                    raise TransientError(f"the edge purge failed ({type(exc).__name__})") from None

    def _delete_location_row(self, delivery: Delivery, view: DeleteView, head: dict | None) -> dict:
        """The tombstone: ``deleted = 1`` with the watermark and head sequence only ever moving forward.
        The head's artifact id, key and metadata digest stay, so a republish of the same bytes is applied
        (the deleted flag, not the key, decides)."""
        watermark = view.requested_at
        head_seq = self._stream_seq(delivery)
        if head is not None:
            watermark = max(watermark, contract.parse_time(head["watermark"]))
            if head.get("head_seq") is not None:
                head_seq = max(head_seq or 0, int(head["head_seq"]))
        return {
            "location": view.location,
            "artifact_id": head["artifact_id"] if head is not None else view.artifact_id,
            "head_key": head["head_key"] if head is not None else view.idempotency_key,
            "head_meta_sha256": head["head_meta_sha256"] if head is not None else "",
            "watermark": contract.iso(watermark),
            "deleted": 1,
            "share_token_sha256": view.share_token_sha256,
            "head_seq": head_seq,
            "head_fact_id": None,
            # The identity the row already had (this view carries it when it was known); an unrecovered
            # legacy row stays unrecovered rather than being given a slug its artifact_id was not made of.
            "slug": view.slug if head is None else head.get("slug"),
            "project_name": view.project_name if head is None else head.get("project_name"),
        }

    # ------------------------------------------------------------------ video

    def _process_video(self, delivery: Delivery, view: CommandView, ws: Workspace) -> Outcome:
        """The heavy-lane path for ``kind: video`` (stories 3.2, 3.3). Order: final-row replay, token
        resolution (read-only), accepted, location lock, stale-binding release, token binding, head
        (duplicate / superseded), resume-or-(disk, materialize, policy, encode), build the fact, sink
        put (media, then the page), verify, purge, public check, prune, ONE commit, reply, ack."""
        ports = self.ports
        delivery.progress()

        stored = self.ledger.final_reply(view.command_id)
        if stored is not None:
            return self._replay(delivery, stored)  # no accepted, no encode, no put
        sent = view.video["token"]  # type: ignore[index]
        token, basis = self._resolve_token(delivery, view)
        view = self._with_token(view, token)
        # The interim reply names the identity the location already has (a read; the terminal reply is
        # built from the head read again under the lock).
        self._announce(delivery, self._claimed(view, self.ledger.head(view.location)), url_changed=token != sent)

        with self._location(view.location, delivery):
            delivery.progress()
            # The binding is the atomic decision for one name: the first to bind wins, whatever
            # the pre-lock resolution saw (a concurrent first publish of one name from two machines).
            now = ports.clock()
            self._release_if_stale(delivery, view, keep=token)
            bound, _ = self.ledger.bind_video_token(view.name, token, basis, view.command_id, contract.iso(now))
            if bound != token:
                view = self._with_token(view, bound)
            changed = bound != sent
            if changed:
                self._record_override(view, sent, bound, now)
            head = self.ledger.head(view.location)
            view = self._claimed(view, head)
            now = ports.clock()

            fact_id = self._video_duplicate(delivery, view, head)
            if fact_id is not None:
                reply = self._video_reply(view, "duplicate", now, url_changed=changed, event_ids=[fact_id])
                return self._commit_and_answer(
                    delivery, view, reply, final=True, now=now,
                    location=self._location_row(delivery, view, head, fact_id=fact_id),
                )

            if head is not None and (
                self._is_late_resend(delivery, view, head) or self._is_out_of_order(delivery, view, head)
            ):
                reply = self._video_reply(view, "superseded", now)
                return self._commit_and_answer(delivery, view, reply, final=True, now=now)

            try:
                self._check_token(delivery, view)
            except Refusal:
                # Refused before anything was written: the name must not stay tied to a token whose
                # prefix holds another video or gallery (it would be refused on every later publish).
                self.ledger.release_video_token(view.name, view.command_id)
                raise
            encoded = ws.finished()  # a finished encode is reused: no second ffmpeg run
            if encoded is not None and encoded.details.get("token") != view.video["token"]:  # type: ignore[index]
                # Finished under another token (the binding moved between deliveries): its page names
                # that token's URL, so it is built again for this one.
                encoded = None
            if encoded is None:
                encoded = self._encode(delivery, view, ws)

            now = ports.clock()
            outputs = [o.entry() for o in encoded.outputs]
            fact = contract.build_fact(
                view, now=now, public_base=self.public_base, video_base=self.video_base, outputs=outputs
            )
            reply = self._video_reply(view, "published", now, url_changed=changed, event_ids=[fact["id"]])
            self._video_publish(delivery, view, encoded)

            location = self._location_row(delivery, view, head, fact_id=fact["id"])
            outbox = {"event_id": fact["id"], "envelope_json": contract.dumps(fact)}
            return self._commit_and_answer(
                delivery, view, reply, final=True, now=now, outbox=outbox, location=location
            )

    # -- token authority (story 3.3)

    def _resolve_token(self, delivery: Delivery, view: CommandView) -> tuple[str, str]:
        """The token this name is published under, read-only: the ledger binding while its token
        still holds something, else the newest R2 page for the name (a video published before the
        service existed), else the token the client sent. Returns ``(token, basis)``.

        A binding whose token holds nothing (the name was deleted outside the service, e.g. legacy
        ``video.py --delete``, or its first publish was refused after it bound) is not followed: the
        deleted URL must not come back, and the client's new token (``--new``, a fresh mint) wins."""
        bound = self.ledger.video_token(view.name)
        if bound is not None and self._token_holds(delivery, bound, view.name):
            return bound, "ledger"
        delivery.progress()
        with _heartbeat(delivery):
            found = self.ports.video.find_token(view.name)  # type: ignore[union-attr]
        if found is not None:
            return found, "sink"
        return view.video["token"], "sent"  # type: ignore[index]

    def _token_holds(self, delivery: Delivery, token: str, name: str) -> bool:
        """Does the sink still hold anything under ``token``? The page answers first (one HEAD); only
        a missing page lists the prefix (a first publish that put its media and died keeps its token)."""
        delivery.progress()
        with _heartbeat(delivery):
            if self.ports.video.sha256(f"{token}/{name}") is not None:  # type: ignore[union-attr]
                return True
            return bool(self.ports.video.list_keys(f"{token}/"))  # type: ignore[union-attr]

    def _release_if_stale(self, delivery: Delivery, view: CommandView, keep: str) -> None:
        """Inside the location lock (one name, one lock): drop the name's binding when its token
        holds nothing and differs from the token this command resolved, so the bind below records
        the new one. A binding is only ever dropped by the token it holds."""
        held = self.ledger.video_token(view.name)
        if held is None or held == keep or self._token_holds(delivery, held, view.name):
            return
        if self.ledger.release_stale_video_token(view.name, held):
            log.info(
                "video token binding for %s released: its token holds nothing (command %s)",
                view.name, view.command_id,
            )

    @staticmethod
    def _with_token(view: CommandView, token: str) -> CommandView:
        """``view`` addressed under ``token``: its sink prefix and the ``video.token`` the page, the
        fact and every reply are built from. The ids (artifact_id, idempotency_key) are untouched."""
        if view.video is not None and view.video.get("token") == token:
            return view
        return replace(view, prefix=f"{token}/", video={**(view.video or {}), "token": token})

    def _record_override(self, view: CommandView, sent: str, kept: str, now: datetime) -> None:
        self.ledger.record_token_override(view.command_id, view.name, sent, kept, contract.iso(now))
        log.info("video token kept for %s: the service replaced the sent token (command %s)", view.name, view.command_id)

    def _video_reply(self, view: CommandView, state: str, now: datetime, **extra) -> dict:
        return contract.build_reply(
            **self._reply_ids(view),
            state=state,
            now=now,
            view=view,
            public_base=self.public_base,
            video_base=self.video_base,
            **extra,
        )

    def _announce(self, delivery: Delivery, view: CommandView, url_changed: bool = False) -> None:
        """The interim ``accepted`` reply: not ledgered, best effort (the client keeps waiting for
        the terminal reply either way)."""
        try:
            reply = self._video_reply(view, "accepted", self.ports.clock(), url_changed=url_changed)
            self.ports.bus.publish_reply(
                contract.dumps(reply).encode("utf-8"), reply["id"], subject=reply.get("subject")
            )
        except Exception as exc:
            log.warning("accepted reply for %s was not sent (%s)", view.command_id, type(exc).__name__)

    def _video_duplicate(self, delivery: Delivery, view: CommandView, head: dict | None) -> str | None:
        """The id of the fact a duplicate answers with, or None when the command must be built.
        A duplicate is the same content (``dedupe_key``: the token left out) and meta at the head, not
        deleted, whose fact the head names, and whose every output the sink still serves under the
        bound token (a lost object, or a binding that moved to a new token, makes the answer false)."""
        if (
            head is None
            or head["head_key"] != view.dedupe_key
            or head["head_meta_sha256"] != view.meta_sha256
            or head["deleted"]
        ):
            return None
        # The head names its fact: two keys can yield one fact id (the outbox keeps the first
        # command's row), so the fact is never looked up through the command that wrote the head.
        fact_id = head.get("head_fact_id")
        stored = self.ledger.outbox_envelope(fact_id) if fact_id else self.ledger.fact_by_key(view.idempotency_key)
        if stored is None:
            return None
        try:
            fact = json.loads(stored)
            files = fact["data"]["artifact"]["files"]
            fact_id = fact["id"]
            wanted = [(f["path"], f["sha256"]) for f in files]
        except (ValueError, KeyError, TypeError):
            return None
        for path, digest in wanted:
            delivery.progress()
            with _heartbeat(delivery):
                if self.ports.video.sha256(view.prefix + path) != digest:  # type: ignore[union-attr]
                    return None
        return fact_id

    def _check_token(self, delivery: Delivery, view: CommandView) -> None:
        """One token is one video or one gallery: another name's page under this prefix would be deleted
        by the prune, so refuse before anything is written. A video's objects and a gallery's of the
        same name are both this name's, so republishing as the other kind prunes instead of conflicting."""
        delivery.progress()
        with _heartbeat(delivery):
            held = self.ports.video.list_keys(view.prefix)  # type: ignore[union-attr]
        for key in held:
            rest = key[len(view.prefix):] if key.startswith(view.prefix) else ""
            if rest not in (view.name, GALLERY_MANIFEST) and not re.fullmatch(
                re.escape(view.name) + r"(-[a-z])?-[0-9a-f]{10}\.(mp4|jpg|vtt)", rest
            ):
                raise Refusal(
                    "token_conflict", "this token already holds another video or gallery; use its name, or a new token"
                )

    def _encode(self, delivery: Delivery, view: CommandView, ws: Workspace) -> Encoded:
        """disk check -> materialize + re-hash -> policy -> encode. A failure leaves nothing finished."""
        ports = self.ports
        encoder = ports.encoder
        if ports.staging is None:
            raise _Failed("staging_unavailable", "the claim-check staging bucket is not available")
        ws.remove()  # a leftover without done.json is never resumed
        if not encoder.has_space(view.bytes_total):  # type: ignore[union-attr]
            raise _Failed("insufficient_disk", DISK_MESSAGE)
        ws.prepare()
        items = self._materialize_video(delivery, view, ws)
        refusal = ports.policy.check(view, items, progress=_safe_tick(delivery))
        if refusal is not None:
            raise refusal
        delivery.progress()
        build = encoder.build_gallery if view.kind == "gallery" else encoder.build  # type: ignore[union-attr]
        return build(view, ws, _safe_tick(delivery), self.video_base)

    def _materialize_video(self, delivery: Delivery, view: CommandView, ws: Workspace) -> list[Material]:
        """Stream every staged ref to its file under ``ws.src`` and re-hash the file (sha256 and
        length). Bytes are passed to the policy only below its key-scan limit; a larger file is
        passed with empty data (the key scan never applied to it)."""
        from .policy import KEY_SCAN_LIMIT  # late: policy imports this module

        staging = self.ports.staging
        fetch_to = getattr(staging, "fetch_to", None)
        items: list[Material] = []
        for index, spec in enumerate(view.files):
            delivery.progress()
            dest = ws.source_path(index, spec.path)
            with _heartbeat(delivery):
                if fetch_to is not None:
                    fetch_to(spec.sha256, dest)
                else:
                    dest.write_bytes(staging.fetch(spec.sha256))  # type: ignore[union-attr]
                digest, length = hash_file(dest)
            if length != spec.bytes or digest != spec.sha256:
                raise Refusal(
                    "digest_mismatch",
                    f"files[{index}] does not match its declared sha256 and byte length",
                )
            data = b"" if spec.bytes >= KEY_SCAN_LIMIT else dest.read_bytes()
            items.append(Material(spec, data))
        return items

    def _video_url(self, key: str) -> str:
        return contract.video_object_url(self.video_base, key)

    def _video_publish(self, delivery: Delivery, view: CommandView, encoded: Encoded) -> None:
        """Immutable media first, then the other mutable outputs (a gallery's ``gallery.json``), the
        page last (a key the sink already holds with the same sha256 is not put again, so a
        redelivery after a partial upload uploads nothing twice), then verify every object from the
        sink's stored sha256, purge every mutable output (the page first), check them over https,
        prune the rest of the token (only after the purge: no cached page may point at deleted media)
        and purge what was pruned. Puts, verify, purge, check and prune run under the heartbeat.
        Mutable is decided by ``cache_control``, not by name."""
        ports = self.ports
        sink = ports.video
        # stable: immutable media, then the other mutable outputs, the page last
        ordered = sorted(encoded.outputs, key=lambda o: (o.cache_control == PAGE_CACHE, o.path == view.name))
        # re-sorted: ``ordered`` puts the page LAST (the put order), but the purge and checks list it FIRST
        mutable = [o for o in sorted(ordered, key=lambda o: o.path != view.name) if o.cache_control == PAGE_CACHE]
        for output in ordered:
            key = view.prefix + output.path
            delivery.progress()
            with _heartbeat(delivery):
                if sink.sha256(key) == output.sha256:  # type: ignore[union-attr]
                    continue
                sink.put_file(  # type: ignore[union-attr]
                    key, encoded.path_of(output), output.content_type, output.cache_control, output.sha256
                )
        for output in ordered:
            delivery.progress()
            with _heartbeat(delivery):
                got = sink.sha256(view.prefix + output.path)  # type: ignore[union-attr]
            if got != output.sha256:
                raise TransientError("an object did not verify after write")

        page_purged = True
        if ports.purger is not None:
            delivery.progress()
            with _heartbeat(delivery):
                try:
                    ports.purger.purge([self._video_url(view.prefix + o.path) for o in mutable])
                except Exception as exc:  # best effort: the 60 s page cache expires on its own
                    page_purged = False
                    log.warning("page cache purge failed for %s (%s)", view.command_id, type(exc).__name__)
        if ports.video_check is not None:
            for output in ordered:
                delivery.progress()
                with _heartbeat(delivery):
                    ports.video_check.check(
                        self._video_url(view.prefix + output.path),
                        output.sha256,
                        output.bytes,
                        output.cache_control == PAGE_CACHE,
                    )
        if not page_purged:
            return  # the old media stays until the next publish of the name

        delivery.progress()
        keep = {view.prefix + o.path for o in encoded.outputs}
        pruned: list[str] = []
        with _heartbeat(delivery):
            for key in sink.list_keys(view.prefix):  # type: ignore[union-attr]
                if key.startswith(view.prefix) and key not in keep:
                    sink.delete(key)  # type: ignore[union-attr]
                    pruned.append(key)
            if pruned and ports.purger is not None:
                try:
                    ports.purger.purge([self._video_url(key) for key in pruned])
                except Exception as exc:
                    log.warning("pruned-object cache purge failed for %s (%s)", view.command_id, type(exc).__name__)

    # ------------------------------------------------------------------ steps

    @staticmethod
    def _reply_ids(view: "CommandView | DeleteView") -> dict:
        return {
            "command_id": view.command_id,
            "idempotency_key": view.idempotency_key,
            "slug": view.slug,
            "correlation_id": view.correlation_id,
            "actor": view.actor,
        }

    @staticmethod
    def _claimed(view: CommandView, head: dict | None) -> CommandView:
        """DW-21/40: a create applied to a location that is live in the ledger carries THAT location's
        identity (artifact id, project slug and name), whatever project sent it. A share URL is token + name
        and an r2-video URL is token + name too, so a second project's command is the same artifact: the
        fact, the reply and the duplicate check all name what the ledger already holds. A deleted location
        is free again (the sender claims it), a location with no recoverable identity keeps the sender's,
        and a host whose location holds the slug (minio-projects, minio-private) is never rebound."""
        if head is None or head["deleted"]:
            return view
        known = contract.head_identity(head)
        if known is None or known[0] == view.slug:
            return view
        return view.with_identity(*known)

    @staticmethod
    def _retiring(view: DeleteView, head: dict | None) -> DeleteView:
        """DW-40/41: a delete retires the artifact the ledger holds at its location, so its fact and reply
        carry that artifact's id and slug (also for a tombstoned head: the id of what was retired)."""
        known = contract.head_identity(head)
        if known is None or known[0] == view.slug:
            return view
        return view.with_identity(*known)

    def _location_row(
        self, delivery: Delivery, view: CommandView, head: dict | None, fact_id: str | None = None
    ) -> dict:
        """The location head after ``view`` is applied (or answered ``duplicate``): the watermark
        never moves backwards and ``head_seq`` is the highest stream sequence seen for it. The head
        keys on ``view.dedupe_key`` and names the fact the location now answers with."""
        watermark = view.requested_at
        head_seq = self._stream_seq(delivery)
        if head is not None:
            watermark = max(watermark, contract.parse_time(head["watermark"]))
            if head.get("head_seq") is not None:
                head_seq = max(head_seq or 0, int(head["head_seq"]))
        return {
            "location": view.location,
            "artifact_id": view.artifact_id,
            "head_key": view.dedupe_key,
            "head_meta_sha256": view.meta_sha256,
            "watermark": contract.iso(watermark),
            "deleted": 0,
            "share_token_sha256": view.share_token_sha256,
            "head_seq": head_seq,
            "head_fact_id": fact_id,
            "slug": view.slug,
            "project_name": view.project_name,
        }

    @staticmethod
    def _stream_seq(delivery: Delivery) -> int | None:
        seq = getattr(delivery, "stream_seq", None)
        return seq if isinstance(seq, int) and not isinstance(seq, bool) and seq > 0 else None

    def _is_out_of_order(self, delivery: Delivery, view: "CommandView | DeleteView", head: dict) -> bool:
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
            with _heartbeat(delivery):
                served = self.ports.verifier.sha256(view.host, view.prefix + spec.path)
            if served != spec.sha256:
                return False
        return True

    @staticmethod
    def _is_late_resend(delivery: Delivery, view: "CommandView | DeleteView", head: dict) -> bool:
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
        if view.bytes_total > FAST_LANE_MAX_BYTES:  # before any fetch: the declared sizes are enough
            raise Refusal(
                "too_large",
                f"this artifact is {view.bytes_total} bytes, over the {FAST_LANE_MAX_BYTES} byte limit: "
                "publish larger media as a video or split the artifact",
            )
        if any(f.ref for f in view.files) and self.ports.staging is None:
            raise _Failed("staging_unavailable", "the claim-check staging bucket is not available")
        items: list[Material] = []
        for index, spec in enumerate(view.files):
            delivery.progress()
            if spec.ref is not None:
                with _heartbeat(delivery):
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

    # The page path's per-object calls (put, verify, list, delete) each block on one S3/https request;
    # one heartbeat per loop keeps +WPI flowing while any single call stalls (DW-16), on top of the
    # progress sent before each object.

    def _write(self, delivery: Delivery, view: CommandView, items: list[Material]) -> None:
        with _heartbeat(delivery):
            for item in items:
                delivery.progress()
                self.ports.store.put(
                    view.host,
                    view.prefix + item.file.path,
                    item.data,
                    contract.content_type_for(item.file.media_type),
                )

    def _verify(self, delivery: Delivery, view: CommandView) -> None:
        with _heartbeat(delivery):
            for spec in view.files:
                delivery.progress()
                got = self.ports.verifier.sha256(view.host, view.prefix + spec.path)
                if got != spec.sha256:
                    raise TransientError("an object did not verify after write")

    def _prune(self, delivery: Delivery, view: CommandView) -> None:
        delivery.progress()
        keep = {view.prefix + f.path for f in view.files}
        with _heartbeat(delivery):
            for key in self.ports.store.list_keys(view.host, view.prefix):
                # Only this location's own prefix (trailing "/"): a sibling name is never touched.
                if key.startswith(view.prefix) and key not in keep:
                    delivery.progress()
                    self.ports.store.delete(view.host, key)

    def _rewrite_hubs(self, delivery: Delivery, view: "CommandView | DeleteView") -> dict | None:
        hubs = self.ports.hubs
        if hubs is None or view.host != "minio-projects" or not getattr(view, "index", True):
            return None
        delivery.progress()
        lock = self._project_lock(view.slug)
        self._acquire(lock, delivery)
        try:
            try:
                with _heartbeat(delivery):  # two lists and two puts inside one call (DW-16)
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
        view: "CommandView | DeleteView | None",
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
        self.ports.bus.publish_reply(reply_json.encode("utf-8"), reply["id"], subject=reply.get("subject"))
        delivery.ack()
        return Outcome(
            "acked",
            state=data["state"],
            command_id=data["command_id"],
            kind=getattr(view, "kind", None),  # a delete has none: the metric reads it as unknown
            host=view.host if view else None,
        )

    def _replay(self, delivery: Delivery, stored: str) -> Outcome:
        """A final row exists: resend its reply byte-identical, no new write, no new fact."""
        reply = json.loads(stored)
        self.ports.bus.publish_reply(stored.encode("utf-8"), reply["id"], subject=reply.get("subject"))
        delivery.ack()
        return Outcome(
            "acked", state=reply["data"]["state"], command_id=reply["data"]["command_id"], replayed=True
        )

    def _answer_error(
        self,
        delivery: Delivery,
        rec: Recovered,
        view: "CommandView | DeleteView | None",
        state: str,
        code: str,
        message: str,
        *,
        retryable: bool,
        final: bool = True,
    ) -> Outcome:
        now = self.ports.clock()
        reply = self._build_error_reply(
            rec, now, state, {"code": code, "message": message, "retryable": retryable}
        )
        outcome = self._commit_and_answer(delivery, view, reply, final=final, now=now)
        return replace(outcome, code=code)

    @staticmethod
    def _build_error_reply(rec: Recovered, now: datetime, state: str, error: dict) -> dict:
        """A rejected or failed reply in the shape of the command it answers (create or delete)."""
        build = contract.build_delete_reply if rec.type == contract.DELETE_TYPE else contract.build_reply
        return build(
            command_id=rec.command_id,
            idempotency_key=rec.idempotency_key,
            slug=rec.slug,
            correlation_id=rec.correlation_id,
            actor=rec.actor,
            state=state,
            now=now,
            error=error,
            secrets=rec.secrets,
        )

    # ------------------------------------------------------------------ failure

    def _transient(
        self, delivery: Delivery, rec: Recovered, view: "CommandView | DeleteView | None", exc: Exception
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
                kind=getattr(view, "kind", None),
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
        self, delivery: Delivery, rec: Recovered, view: "CommandView | DeleteView | None", exc: Exception, n: int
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
        reply = self._build_error_reply(
            rec,
            now,
            "failed",
            {
                "code": "retries_exhausted",
                "message": f"retries exhausted after {n} deliveries ({type(exc).__name__})",
                "retryable": True,
            },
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
