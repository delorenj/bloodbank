"""Bus-runtime logic that needs no NATS client (story 1.3).

Everything the live runtime decides lives here, stdlib-only, so it is proven without nats-py:
the durable's canonical config, the filter-overlap preflight over ``/jsz``, the consumer plan
(create, update or bind), lane classification, the progress throttle and the lane pools. The
nats-py wiring that executes these decisions is ``adapters/nats_bus.py``.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import ledger as ledger_mod
from .contract import (
    COMMAND_SUBJECT,
    COMMAND_TYPE,
    DEFAULT_PUBLIC_BASE,
    DEFAULT_VIDEO_BASE,
    DELETE_SUBJECT,
    DELETE_TYPE,
    REPLY_SUBJECT,
)
from .metrics import default_textfile_path
from .pipeline import MAX_DELIVER

__all__ = [
    "ACK_WAIT_S",
    "DURABLE",
    "FILTER_SUBJECTS",
    "HEAVY_KINDS",
    "LANE_SIZES",
    "STOP_GRACE_S",
    "STREAM",
    "ConsumerPlan",
    "Lanes",
    "OverlapError",
    "ProgressThrottle",
    "RuntimeRefused",
    "Settings",
    "consumer_config",
    "fetch_jsz",
    "lane_for",
    "overlapping_consumers",
    "plan_consumer",
    "subjects_overlap",
]

log = logging.getLogger("artifact_service")

STREAM = "BLOODBANK_COMMANDS"
DURABLE = "bloodbank-artifact-service"
# One durable, two command subjects (story 5.3): create and delete share the lanes, the ledger and
# the per-location lock, so a delete orders against a create of the same URL.
FILTER_SUBJECTS = (COMMAND_SUBJECT, DELETE_SUBJECT)
FACT_SUBJECT = "bloodbank.evt.project.artifact.published"
ACK_WAIT_S = 120
# How long a stop waits for running commands before it kills the encoder's children (an ffmpeg
# under ``heavy`` lives outside the unit's cgroup). Below the unit's TimeoutStopSec=120, leaving
# room for the nak, the outbox drain and the close.
STOP_GRACE_S = 90.0
PROGRESS_INTERVAL_S = 15.0
LANE_SIZES = {"fast": 4, "heavy": 1}
HEAVY_KINDS = frozenset({"video", "gallery"})

# The subjects above are derived from the two command types.
assert COMMAND_TYPE == "bloodbank.project.artifact.create"
assert DELETE_TYPE == "bloodbank.project.artifact.delete"
assert FILTER_SUBJECTS == (
    "bloodbank.cmd.project.artifact.create",
    "bloodbank.cmd.project.artifact.delete",
)


# --------------------------------------------------------------------------- settings


class RuntimeRefused(Exception):
    """The runtime refuses to start (overlap, no jsz for a missing durable, update failure)."""


class OverlapError(RuntimeRefused):
    """Another durable on the stream has a filter that overlaps ours."""

    def __init__(self, overlaps: list[tuple[str, str]]) -> None:
        names = ", ".join(f"{name} (filter {flt})" for name, flt in overlaps)
        super().__init__(
            f"refusing to start: {names} overlap(s) {' or '.join(FILTER_SUBJECTS)} on {STREAM}; "
            "a workqueue stream rejects overlapping filters. Resolve it, then restart."
        )
        self.overlaps = overlaps


@dataclass(frozen=True)
class Settings:
    nats_url: str = "nats://127.0.0.1:4222"
    monitor_url: str = "http://127.0.0.1:8222"
    state_path: Path | None = None
    fake_storage: bool = False
    textfile: Path | None = None
    public_base: str = DEFAULT_PUBLIC_BASE
    s3_endpoint: str = "https://s3.delo.sh"  # credentials are never settings: they stay in the env
    video_base: str = DEFAULT_VIDEO_BASE  # where r2-video pages are served (the entry URL)
    video_work_root: Path | None = None  # encode scratch space; default <state dir>/video-work

    @classmethod
    def from_env(
        cls,
        env: dict[str, str] | None = None,
        *,
        fake_storage: bool | None = None,
        state: str | os.PathLike | None = None,
    ) -> "Settings":
        env = os.environ if env is None else env
        fake = fake_storage or env.get("ARTIFACT_SERVICE_FAKE_STORAGE", "").strip().lower() in {
            "1", "true", "yes", "on",
        }
        raw_state = state or env.get("ARTIFACT_SERVICE_STATE") or None
        return cls(
            nats_url=env.get("ARTIFACT_SERVICE_NATS_URL") or cls.nats_url,
            monitor_url=env.get("ARTIFACT_SERVICE_NATS_MONITOR_URL") or cls.monitor_url,
            state_path=Path(raw_state).expanduser() if raw_state else None,
            fake_storage=bool(fake),
            textfile=default_textfile_path(env),
            public_base=env.get("ARTIFACT_SERVICE_PUBLIC_BASE") or DEFAULT_PUBLIC_BASE,
            s3_endpoint=env.get("ARTIFACT_SERVICE_S3_ENDPOINT") or cls.s3_endpoint,
            video_base=env.get("ARTIFACT_SERVICE_VIDEO_BASE") or DEFAULT_VIDEO_BASE,
            video_work_root=(
                Path(env["ARTIFACT_SERVICE_VIDEO_WORK"]).expanduser()
                if env.get("ARTIFACT_SERVICE_VIDEO_WORK")
                else None
            ),
        )

    def resolved_state_path(self) -> Path:
        """An explicit path wins; fake storage gets its own sqlite; else the real ledger."""
        if self.state_path is not None:
            return self.state_path
        return ledger_mod.fake_storage_path() if self.fake_storage else ledger_mod.default_path()

    def resolved_video_work_root(self) -> Path:
        """An explicit path wins; else ``video-work`` beside the ledger."""
        if self.video_work_root is not None:
            return self.video_work_root
        return self.resolved_state_path().parent / "video-work"


# --------------------------------------------------------------------------- consumer


def consumer_config() -> dict[str, Any]:
    """The canonical durable config, in NATS API field names (durations in nanoseconds).

    Deliver policy is ``all``: a workqueue stream refuses ``new``. The filters are the two command
    subjects only (``filter_subjects``, never the plain ``filter_subject``): a workqueue stream
    rejects overlapping filters across consumers.
    """
    return {
        "durable_name": DURABLE,
        "description": "artifact-service: bloodbank.project.artifact.create and .delete commands",
        "filter_subjects": list(FILTER_SUBJECTS),
        "ack_policy": "explicit",
        "deliver_policy": "all",
        "replay_policy": "instant",
        "ack_wait": ACK_WAIT_S * 1_000_000_000,
        "max_deliver": MAX_DELIVER,
    }


_COMPARED = ("ack_policy", "deliver_policy", "replay_policy", "ack_wait", "max_deliver")


def subjects_overlap(a: str, b: str) -> bool:
    """True when some concrete subject matches both patterns (NATS ``*`` and ``>`` rules)."""
    ta, tb = a.split("."), b.split(".")
    for i in range(max(len(ta), len(tb))):
        if i >= len(ta) or i >= len(tb):
            return False  # one pattern ran out of tokens and the other still needs one
        x, y = ta[i], tb[i]
        if x == ">" or y == ">":
            return True
        if x == "*" or y == "*" or x == y:
            continue
        return False
    return True


def _consumer_filters(config: dict) -> list[str]:
    filters = [config["filter_subject"]] if config.get("filter_subject") else []
    filters += [f for f in (config.get("filter_subjects") or []) if f]
    return filters or [">"]  # no filter means the whole stream


def _stream_detail(jsz: dict, stream: str) -> dict:
    found = [
        s
        for account in jsz.get("account_details") or []
        for s in account.get("stream_detail") or []
        if s.get("name") == stream
    ]
    if len(found) != 1:
        raise RuntimeRefused(f"/jsz does not list exactly one stream {stream}")
    return found[0]


def overlapping_consumers(jsz: dict, stream: str, durable: str, filter_subject: str) -> list[tuple[str, str]]:
    """``(durable, filter)`` of every OTHER durable on ``stream`` whose filter overlaps
    ``filter_subject``, judged from a ``/jsz?streams=1&consumers=1&config=1`` document."""
    detail = _stream_detail(jsz, stream)
    consumers = detail.get("consumer_detail") or []
    expected = (detail.get("state") or {}).get("consumer_count")
    if expected is not None and len(consumers) != expected:
        raise RuntimeRefused("/jsz consumer inventory is incomplete (was it called with consumers=1&config=1?)")
    found: list[tuple[str, str]] = []
    for consumer in consumers:
        if consumer.get("name") == durable:
            continue
        for flt in _consumer_filters(consumer.get("config") or {}):
            if subjects_overlap(flt, filter_subject):
                found.append((consumer.get("name", "?"), flt))
                break
    return found


def fetch_jsz(monitor_url: str, timeout: float = 10.0) -> dict:
    url = monitor_url.rstrip("/") + "/jsz?streams=true&consumers=true&config=true"
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - operator-set http URL
        return json.load(response)


@dataclass(frozen=True)
class ConsumerPlan:
    action: str  # "create" | "update" | "bind"
    drift: tuple[str, ...] = ()


def plan_consumer(live: dict | None, jsz: dict | None, jsz_error: str | None = None) -> ConsumerPlan:
    """Decide what to do with the durable before the runtime binds it.

    ``live`` is the existing durable's config in API form (None: it does not exist); ``jsz`` is
    the monitor document (None with ``jsz_error`` when it could not be read).

    * an overlapping durable refuses the start, whether ours exists or not;
    * no ``/jsz`` refuses to create a missing durable and binds an existing one;
    * drifted config is updated to the canonical one.
    """
    if jsz is not None:
        overlaps: list[tuple[str, str]] = []
        for subject in FILTER_SUBJECTS:
            overlaps += [o for o in overlapping_consumers(jsz, STREAM, DURABLE, subject) if o not in overlaps]
        if overlaps:
            raise OverlapError(overlaps)
    elif live is None:
        raise RuntimeRefused(
            f"refusing to create {DURABLE}: /jsz is unreachable ({jsz_error or 'unknown error'}), "
            "so a filter overlap cannot be ruled out"
        )
    else:
        log.warning("/jsz unreachable (%s): binding the existing durable without an overlap check", jsz_error)
    if live is None:
        return ConsumerPlan("create")
    want = consumer_config()
    drift = [key for key in _COMPARED if live.get(key) != want[key]]
    if live.get("filter_subject"):  # the plain single filter is drift: the durable serves two subjects
        drift.append("filter_subject")
    if sorted(live.get("filter_subjects") or []) != sorted(want["filter_subjects"]):
        drift.append("filter_subjects")
    if drift:
        return ConsumerPlan("update", tuple(drift))
    return ConsumerPlan("bind")


# --------------------------------------------------------------------------- lanes


def lane_for(payload: bytes | str) -> str:
    """``heavy`` for video/gallery, else ``fast``. Unparseable payloads go to the fast lane,
    where the contract check rejects them quickly."""
    try:
        doc = json.loads(payload)
        kind = doc["data"]["artifact"]["kind"]
    except (ValueError, TypeError, KeyError, RecursionError):
        return "fast"
    return "heavy" if isinstance(kind, str) and kind in HEAVY_KINDS else "fast"


class ProgressThrottle:
    """Lets one action through at most once per ``interval`` seconds (injected clock)."""

    def __init__(self, interval: float = PROGRESS_INTERVAL_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.interval = interval
        self._clock = clock
        self._last: float | None = None
        self._lock = threading.Lock()

    def ready(self) -> bool:
        with self._lock:
            now = self._clock()
            if self._last is None or now - self._last >= self.interval:
                self._last = now
                return True
            return False


class Lanes:
    """One bounded thread pool per lane. A delivery is queued until a worker picks it up, and
    queued deliveries get ``progress()`` on every ``tick()``. The run loop ticks between its other
    steps, so a long outbox drain, metrics write or shutdown wait can delay a tick; a queued
    delivery that outlives ``ack_wait`` redelivers and is answered from the ledger."""

    def __init__(
        self,
        handler: Callable[[Any], Any],
        sizes: dict[str, int] | None = None,
        *,
        classify: Callable[[bytes], str] = lane_for,
        stop_grace: float | None = None,
        on_grace: Callable[[], Any] | None = None,
    ) -> None:
        self.sizes = dict(sizes or LANE_SIZES)
        self._handler = handler
        self._classify = classify
        # Shutdown waits ``stop_grace`` seconds for running work, then calls ``on_grace`` (the
        # runtime kills the encoder's children) and waits for the work to end. None: wait forever.
        self._stop_grace = stop_grace
        self._on_grace = on_grace
        self._pools = {
            lane: ThreadPoolExecutor(max_workers=size, thread_name_prefix=f"lane-{lane}")
            for lane, size in self.sizes.items()
        }
        self._lock = threading.Lock()
        self._queued: dict[int, tuple[str, Any]] = {}
        self._running: dict[int, str] = {}
        self._unstarted: list[Any] = []
        self._closing = False
        self._seq = 0

    # ------------------------------------------------------------------ state

    def free_slots(self) -> int:
        """How many more deliveries may be fetched: total lane capacity less everything queued
        or running. Bounded in total, so a slow lane cannot let unbounded work pile up."""
        with self._lock:
            return max(0, sum(self.sizes.values()) - len(self._queued) - len(self._running))

    def counts(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {
                lane: {
                    "running": sum(1 for v in self._running.values() if v == lane),
                    "queued": sum(1 for v in (l for l, _ in self._queued.values()) if v == lane),
                }
                for lane in self.sizes
            }

    def idle(self) -> bool:
        with self._lock:
            return not self._queued and not self._running

    # ------------------------------------------------------------------ work

    def submit(self, delivery: Any) -> str:
        lane = self._classify(delivery.payload)
        if lane not in self._pools:
            lane = "fast"
        with self._lock:
            self._seq += 1
            token = self._seq
            self._queued[token] = (lane, delivery)
        try:
            self._pools[lane].submit(self._work, token, lane, delivery)
        except RuntimeError:  # pool already shut down
            with self._lock:
                self._queued.pop(token, None)
                self._unstarted.append(delivery)
        return lane

    def _work(self, token: int, lane: str, delivery: Any) -> None:
        with self._lock:
            self._queued.pop(token, None)
            if self._closing:
                self._unstarted.append(delivery)
                return
            self._running[token] = lane
        try:
            self._handler(delivery)
        except Exception as exc:  # the pipeline never raises for port errors; stay alive anyway
            log.error("lane %s handler failed (%s)", lane, type(exc).__name__)
        finally:
            with self._lock:
                self._running.pop(token, None)

    def tick(self) -> int:
        """Send progress to every delivery still waiting for a worker. Returns how many."""
        with self._lock:
            waiting = [d for _, d in self._queued.values()]
        for delivery in waiting:
            try:
                delivery.progress()
            except Exception as exc:
                log.debug("progress for a queued delivery failed (%s)", type(exc).__name__)
        return len(waiting)

    def shutdown(self) -> list[Any]:
        """Stop taking work, let running deliveries finish, and return the deliveries that never
        started (the caller naks them so they are redelivered at once). Running work that outlives
        the stop grace gets ``on_grace`` once (its children are killed, it ends transient)."""
        with self._lock:
            self._closing = True
        if self._stop_grace is not None and self._on_grace is not None:
            deadline = time.monotonic() + self._stop_grace
            while time.monotonic() < deadline:
                with self._lock:
                    if not self._running:
                        break
                time.sleep(0.05)
            with self._lock:
                late = len(self._running)
            if late:
                try:
                    killed = self._on_grace()
                    log.warning(
                        "stop grace of %.0f s over with %d command(s) running: killed %s child process(es); "
                        "the command is redelivered after the restart",
                        self._stop_grace, late, killed,
                    )
                except Exception as exc:
                    log.warning("stop grace over; killing the running children failed (%s)", type(exc).__name__)
        for pool in self._pools.values():
            pool.shutdown(wait=True)
        with self._lock:
            leftover, self._unstarted = self._unstarted, []
        return leftover
