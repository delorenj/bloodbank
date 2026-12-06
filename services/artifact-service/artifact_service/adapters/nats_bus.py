"""The live NATS runtime (story 1.3). The only module that imports nats-py.

The pipeline is synchronous and thread-safe; the lanes run it on worker threads, and the asyncio
loop owns the NATS connection. Every call a worker makes into the connection crosses with
``run_coroutine_threadsafe(...).result(timeout)``. A failing publish raises into the pipeline,
which treats it as transient and naks. A failing ack escapes ``handle()`` and is only logged by the
lane; the message then redelivers after ``ack_wait``. Either way the redelivery is answered from
the ledger. A command body is never logged.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import signal
import time
from typing import Any

import nats
import nats.errors

from .. import contract, metrics
from ..ledger import Ledger
from ..pipeline import Pipeline, Ports
from ..runtime import (
    DURABLE,
    FACT_SUBJECT,
    FILTER_SUBJECTS,
    REPLY_SUBJECT,
    STOP_GRACE_S,
    STREAM,
    Lanes,
    ProgressThrottle,
    RuntimeRefused,
    Settings,
    consumer_config,
    fetch_jsz,
    plan_consumer,
)

__all__ = ["JsBus", "JsDelivery", "Runtime", "ensure_consumer"]

log = logging.getLogger("artifact_service")

BRIDGE_TIMEOUT_S = 10.0
FETCH_MAX = 8
OUTBOX_EVERY_S = 5.0
METRICS_EVERY_S = 30.0
SWEEP_EVERY_S = 3600.0  # DW-22: the orphan sweep
FETCH_RETRY_S = 2.0
MAX_FETCH_FAILURES = 15


def _bridge(loop: asyncio.AbstractEventLoop, coro: Any) -> Any:
    """Run ``coro`` on the connection's loop from a worker thread and wait for it."""
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return future.result(timeout=BRIDGE_TIMEOUT_S)
    except concurrent.futures.TimeoutError:
        future.cancel()  # do not leave the coroutine running after the caller gave up
        raise


class JsDelivery:
    """One JetStream message as the pipeline's ``Delivery`` port. Worker-thread only."""

    def __init__(
        self, msg: Any, loop: asyncio.AbstractEventLoop, throttle: ProgressThrottle | None = None
    ) -> None:
        self._msg = msg
        self._loop = loop
        self._throttle = throttle or ProgressThrottle()
        self.payload: bytes = msg.data
        self.num_delivered: int = msg.metadata.num_delivered
        self.headers: dict[str, str] = dict(msg.headers or {})
        try:  # the AD-12 ordering key; a message without metadata is simply unordered
            self.stream_seq: int | None = int(msg.metadata.sequence.stream)
        except (AttributeError, TypeError, ValueError):
            self.stream_seq = None

    def ack(self) -> None:
        _bridge(self._loop, self._msg.ack())

    def nak(self, delay: float) -> None:
        _bridge(self._loop, self._msg.nak(delay=delay))

    def progress(self) -> None:
        """``+WPI`` at most once per interval; a failed progress ack never fails the command."""
        if not self._throttle.ready():
            return
        try:
            _bridge(self._loop, self._msg.in_progress())
        except Exception as exc:
            log.debug("progress ack failed (%s)", type(exc).__name__)


class JsBus:
    """The pipeline's ``Bus`` port: replies and facts through ``js.publish`` with ``Nats-Msg-Id``."""

    def __init__(self, js: Any, loop: asyncio.AbstractEventLoop) -> None:
        self._js = js
        self._loop = loop

    def _publish(self, subject: str, payload: bytes, msg_id: str) -> None:
        _bridge(
            self._loop,
            self._js.publish(subject, payload, timeout=5, headers={"Nats-Msg-Id": msg_id}),
        )

    def publish_reply(self, payload: bytes, msg_id: str, subject: str | None = None) -> None:
        self._publish(subject or REPLY_SUBJECT, payload, msg_id)

    def publish_fact(self, payload: bytes, msg_id: str, subject: str | None = None) -> None:
        self._publish(subject or FACT_SUBJECT, payload, msg_id)


# --------------------------------------------------------------------------- durable


async def _api(nc: Any, subject: str, payload: dict | None = None) -> dict:
    reply = await nc.request(subject, json.dumps(payload).encode() if payload is not None else b"", timeout=5)
    return json.loads(reply.data)


async def ensure_consumer(nc: Any, settings: Settings) -> str:
    """Overlap preflight, then create, update or bind the durable. Returns the action taken."""
    info = await _api(nc, f"$JS.API.CONSUMER.INFO.{STREAM}.{DURABLE}")
    live: dict | None
    if "error" in info:
        if info["error"].get("code") != 404:
            raise RuntimeRefused(f"consumer info failed: {info['error'].get('description', 'unknown')}")
        live = None
    else:
        live = info.get("config") or {}

    jsz: dict | None = None
    jsz_error: str | None = None
    try:
        jsz = await asyncio.to_thread(fetch_jsz, settings.monitor_url)
    except Exception as exc:
        jsz_error = type(exc).__name__
    plan = plan_consumer(live, jsz, jsz_error)

    if plan.action in ("create", "update"):
        reply = await _api(
            nc,
            f"$JS.API.CONSUMER.DURABLE.CREATE.{STREAM}.{DURABLE}",
            {"stream_name": STREAM, "config": consumer_config(), "action": plan.action},
        )
        if "error" in reply:
            raise RuntimeRefused(
                f"consumer {plan.action} failed: {reply['error'].get('description', 'unknown')}"
            )
    if plan.action == "update":
        log.warning("durable %s drifted (%s): updated to the canonical config", DURABLE, ", ".join(plan.drift))
    else:
        log.info("durable %s: %s", DURABLE, plan.action)
    return plan.action


# --------------------------------------------------------------------------- runtime


class Runtime:
    def __init__(
        self,
        settings: Settings,
        ledger: Ledger,
        store: Any,
        verifier: Any,
        policy: Any,
        hubs: Any = None,
        staging: Any = None,
        video: Any = None,
        encoder: Any = None,
        purger: Any = None,
        video_check: Any = None,
    ) -> None:
        self.settings = settings
        self.ledger = ledger
        self._store, self._verifier, self._policy, self._hubs = store, verifier, policy, hubs
        self._staging = staging
        # Kind video is served only with all four (story 3.3); with none the unit answers kind_not_served.
        self._video, self._encoder, self._purger, self._video_check = video, encoder, purger, video_check
        self.stats = metrics.CommandStats()
        self._stop = asyncio.Event()
        self.pipeline: Pipeline | None = None

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._stop.set)

        nc = await nats.connect(
            self.settings.nats_url,
            name=f"bloodbank-{DURABLE}",
            connect_timeout=5,
            max_reconnect_attempts=-1,
            reconnect_time_wait=2,
        )
        try:
            js = nc.jetstream()
            await ensure_consumer(nc, self.settings)
            # The durable (filter_subjects) is made by ensure_consumer; bind to it, never re-derive
            # a filter from a subject (a pull_subscribe with one subject would drift it back).
            sub = await js.pull_subscribe_bind(DURABLE, stream=STREAM)

            ports = Ports(
                store=self._store,
                verifier=self._verifier,
                bus=JsBus(js, loop),
                policy=self._policy,
                hubs=self._hubs,
                staging=self._staging,
                video=self._video,
                encoder=self._encoder,
                purger=self._purger,
                video_check=self._video_check,
            )
            self.pipeline = Pipeline(
                self.ledger,
                ports,
                public_base=self.settings.public_base,
                video_base=self.settings.video_base,
            )
            lanes = Lanes(self._handle, stop_grace=STOP_GRACE_S, on_grace=self._kill_children)
            log.info("artifact-service running (fake_storage=%s)", self.settings.fake_storage)

            await asyncio.to_thread(self.pipeline.drain_outbox)
            await self._seed_last_success()
            await self._write_metrics(js)
            await asyncio.to_thread(self._sweep_orphans)
            last_drain = last_metrics = last_sweep = time.monotonic()
            fetch_failures = 0

            while not self._stop.is_set():
                now = time.monotonic()
                if now - last_drain >= OUTBOX_EVERY_S:
                    await asyncio.to_thread(self.pipeline.drain_outbox)
                    last_drain = time.monotonic()
                if now - last_metrics >= METRICS_EVERY_S:
                    await self._write_metrics(js)
                    last_metrics = time.monotonic()
                if now - last_sweep >= SWEEP_EVERY_S:
                    await asyncio.to_thread(self._sweep_orphans)
                    last_sweep = time.monotonic()
                await asyncio.to_thread(lanes.tick)

                free = lanes.free_slots()
                if free <= 0:
                    await asyncio.sleep(0.5)
                    continue
                try:
                    msgs = await sub.fetch(min(free, FETCH_MAX), timeout=2)
                except (nats.errors.TimeoutError, asyncio.TimeoutError):
                    # nats-py's batch fetch can raise the bare asyncio error when the server's 408
                    # for the lingering probe lands just before its own deadline: still an empty batch.
                    fetch_failures = 0  # an empty batch is a healthy fetch
                    continue
                except Exception as exc:
                    if self._stop.is_set():
                        break
                    fetch_failures += 1
                    log.warning(
                        "fetch failed (%s), %d in a row", type(exc).__name__, fetch_failures
                    )
                    if fetch_failures >= MAX_FETCH_FAILURES:
                        log.error("fetch failed %d times in a row: exiting so the unit restarts", fetch_failures)
                        # Let running commands finish before the connection closes. Unstarted ones
                        # are not naked (the server is unreachable); they redeliver after ack_wait.
                        await asyncio.to_thread(lanes.shutdown)
                        raise RuntimeRefused(
                            f"fetch failed {fetch_failures} times in a row (last: {type(exc).__name__}); "
                            "the durable or the server is gone"
                        ) from exc
                    await asyncio.sleep(FETCH_RETRY_S)
                    continue
                fetch_failures = 0
                for msg in msgs:
                    lanes.submit(JsDelivery(msg, loop))

            log.info("stopping: letting running commands finish")
            leftover = await asyncio.to_thread(lanes.shutdown)
            for delivery in leftover:
                try:
                    await asyncio.to_thread(delivery.nak, 0)
                except Exception as exc:
                    log.warning("could not nak an unstarted delivery (%s)", type(exc).__name__)
            await asyncio.to_thread(self.pipeline.drain_outbox)
            # A clean stop removes the textfile: node-exporter would otherwise report the last
            # values as live forever.
            await asyncio.to_thread(metrics.remove_textfile, self.settings.textfile)
            return 0
        finally:
            # No push subscription is left to drain (draining a pull subscription stalls until
            # the drain timeout): flush what was published, then close.
            try:
                await nc.flush(timeout=3)
            except Exception:
                pass
            await nc.close()

    def _kill_children(self) -> int:
        """End the encoder's running children (the stop grace is over): an ffmpeg under ``heavy`` is
        outside the unit's cgroup, so systemd's SIGKILL would not reach it."""
        kill = getattr(getattr(self._encoder, "runner", None), "kill_running", None)
        return kill() if kill is not None else 0

    def _handle(self, delivery: JsDelivery) -> None:
        assert self.pipeline is not None
        started = time.monotonic()
        outcome = self.pipeline.handle(delivery)
        if outcome.disposition == "acked" and outcome.state and not outcome.replayed:
            # Only answered, non-replayed commands count (a replay re-sends an old answer).
            self.stats.record(outcome.state, outcome.kind, outcome.host, time.monotonic() - started, time.time())
        log.info(
            "command %s: %s%s",
            outcome.command_id,
            outcome.state or outcome.disposition,
            f" ({outcome.code})" if outcome.code else "",
        )

    async def _seed_last_success(self) -> None:
        try:
            newest = await asyncio.to_thread(self.ledger.last_success_time)
            if newest:
                self.stats.seed_last_success(contract.parse_time(newest).timestamp())
        except Exception as exc:
            log.warning("last success time unavailable (%s)", type(exc).__name__)

    def _sweep_orphans(self) -> None:
        """Hourly, and once at start: never fatal (a sweep that fails is tried again next hour)."""
        try:
            self.pipeline.sweep_orphans()
        except Exception as exc:
            log.warning("orphan sweep failed (%s)", type(exc).__name__)

    async def _write_metrics(self, js: Any) -> None:
        snapshot: dict[str, Any] = {"fake_storage": self.settings.fake_storage, "timestamp": time.time()}
        snapshot.update(self.stats.snapshot())
        try:
            state = (await js.stream_info(STREAM)).state
            snapshot["stream_bytes"] = state.bytes
            snapshot["stream_messages"] = state.messages
        except Exception as exc:
            log.warning("stream info unavailable (%s)", type(exc).__name__)
        try:
            counts = await asyncio.to_thread(self.ledger.counts)
            snapshot["outbox_pending"] = counts["outbox_pending"]
            snapshot["dead_letters"] = counts["dead_letters"]
        except Exception as exc:
            log.warning("ledger counts unavailable (%s)", type(exc).__name__)
        try:
            await asyncio.to_thread(metrics.write_textfile, self.settings.textfile, metrics.render(snapshot))
        except OSError as exc:
            log.warning("textfile write failed (%s)", type(exc).__name__)
