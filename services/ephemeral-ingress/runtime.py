"""Subscription lifecycle: activate in order, and drain before letting go.

Broker permissions, topology and account isolation cannot be proven from here. A
deployment supplies those as ``activation_checks`` from trusted configuration,
never from a request or a command.
"""
from __future__ import annotations

import asyncio
import logging
import signal

import command_delivery
import memory
import nats_ingress

log = logging.getLogger("bloodbank.ephemeral")


class RuntimeUnavailable(RuntimeError):
    pass


class Runtime:
    def __init__(self, core, client, executor_subscribe, publish_outcome, activation_checks, *, max_commands=8):
        if not callable(executor_subscribe) or not callable(publish_outcome):
            raise RuntimeUnavailable("executor integration unavailable")
        if not activation_checks or not all(callable(check) for check in activation_checks):
            raise RuntimeUnavailable("activation checks unavailable")
        self.core, self.client = core, client
        self.executor_subscribe, self.publish_outcome = executor_subscribe, publish_outcome
        self.activation_checks = tuple(activation_checks)
        self.executor = None
        self.ingress = []
        self.commands = set()
        self.submissions = set()
        self.slots = asyncio.Semaphore(max_commands)
        self.decided = asyncio.Event()  # activation succeeded, or stopping began
        self.started = False
        self.stopping = None

    def _track(self, group, work):
        # A task of its own: unsubscribing cancels the subscription's callback
        # task, which must never cancel work already accepted.
        task = asyncio.create_task(work)
        group.add(task)
        task.add_done_callback(group.discard)
        return task

    async def _submit(self, message):
        if self.stopping is not None:
            message.data = b""
            return
        await asyncio.shield(self._track(self.submissions, self._quietly(nats_ingress.handle_submit(self.core, message))))

    async def _command(self, message):
        await self.decided.wait()
        await self.slots.acquire()
        if self.stopping is not None:
            self.slots.release()  # not accepted: stays unacknowledged for the next owner
            return
        self._track(self.commands, self._quietly(command_delivery.dispatch(self.core, message, self.publish_outcome))).add_done_callback(
            lambda _task: self.slots.release())

    async def _quietly(self, work):
        try:
            await work
        except Exception:
            # Fixed text: the exception may quote a payload.
            log.warning("ephemeral message not completed; left for redelivery or timeout")

    async def start(self):
        if self.started or self.stopping is not None:
            raise RuntimeUnavailable("already started")
        self.started = True
        try:
            if not self.core.owner.valid():
                raise RuntimeUnavailable("owner unavailable")
            memory.protect()
            if not memory.protected():
                raise RuntimeUnavailable("memory protection unavailable")
            if not all(check() is True for check in self.activation_checks):
                raise RuntimeUnavailable("activation checks failed")
            self.executor = await self.executor_subscribe(self._command)
            if self.executor is None:
                raise RuntimeUnavailable("executor unavailable")
            await self.client.flush()
            self.core.activate()
            for route in self.core.routes:
                self.ingress.append(await self.client.subscribe(route, cb=self._submit))
            await self.client.flush()
            if not self.core.ready():
                raise RuntimeUnavailable("owner unavailable")
            self.decided.set()
        except BaseException as error:
            await self.stop()
            if isinstance(error, Exception):
                raise RuntimeUnavailable("activation failed") from None
            raise

    async def serve(self, healthy=lambda: True):
        """Run until SIGTERM, SIGINT, lost ownership or ``healthy()`` is false, then drain.

        True if it was asked to stop, False if it had to.
        """
        loop, asked = asyncio.get_running_loop(), asyncio.Event()
        for number in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(number, asked.set)
        await self.start()
        try:
            while not asked.is_set() and self.core.ready() and healthy():
                try:
                    await asyncio.wait_for(asked.wait(), 1)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self.stop()
        return asked.is_set()

    async def stop(self):
        """Idempotent. Returns when the store is wiped and the lock is dropped."""
        if self.stopping is None:
            self.stopping = asyncio.create_task(self._stop())
        await asyncio.shield(self.stopping)

    async def _stop(self):
        self.core.admitting = False
        self.decided.set()
        try:
            for subscription in self.ingress:
                await self._unsubscribe(subscription)
            await self._drain(self.submissions)
            # Still the owner, still active: accepted commands finish, publish
            # their outcome and acknowledge it. A command that never ends is
            # bounded by the service's stop timeout and stays uncertain.
            if self.executor is not None:
                await self._unsubscribe(self.executor)
            await self._drain(self.commands)
        finally:
            self.core.close()
            await asyncio.to_thread(self.core.owner.release)

    async def _unsubscribe(self, subscription):
        try:
            await subscription.unsubscribe()
        except Exception:
            log.warning("ephemeral unsubscribe failed; draining anyway")

    async def _drain(self, group):
        while group:
            await asyncio.wait(tuple(group))
            await asyncio.sleep(0)
