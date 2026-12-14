"""Subscription lifecycle; deployment attestations must be independently trusted.

This module cannot prove broker permissions, topology, single-host placement, or
previous process fencing. A deployment must supply those checks from trusted
configuration; never populate them from an ingress request or command.
"""
from __future__ import annotations

import asyncio

import command_delivery
import memory
import nats_ingress


class RuntimeUnavailable(RuntimeError):
    pass


class Runtime:
    def __init__(self, core, client, executor_subscribe, publish_outcome, activation_checks):
        if not callable(executor_subscribe) or not callable(publish_outcome):
            raise RuntimeUnavailable("executor integration unavailable")
        if not activation_checks or not all(callable(check) for check in activation_checks):
            raise RuntimeUnavailable("activation checks unavailable")
        self.core, self.client = core, client
        self.executor_subscribe, self.publish_outcome = executor_subscribe, publish_outcome
        self.activation_checks = tuple(activation_checks)
        self.executor = None
        self.ingress = []
        self.tasks = set()
        self.ingress_tasks = set()

    async def _submit(self, message):
        task = asyncio.current_task()
        self.ingress_tasks.add(task)
        try:
            if self.core.ready():
                await nats_ingress.handle_submit(self.core, message)
        finally:
            self.ingress_tasks.discard(task)

    async def _command(self, message):
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            await command_delivery.dispatch(self.core, message, self.publish_outcome)
        finally:
            self.tasks.discard(task)

    async def start(self):
        if self.executor is not None or not self.core.owner.valid():
            raise RuntimeUnavailable("owner unavailable")
        try:
            memory.protect()
            if not memory.protected():
                raise RuntimeUnavailable("memory protection unavailable")
            if not all(check() is True for check in self.activation_checks):
                raise RuntimeUnavailable("activation checks failed")
            self.executor = await self.executor_subscribe(self._command)
            if self.executor is None or not self.core.owner.valid():
                raise RuntimeUnavailable("executor unavailable")
            await self.client.flush()
            if not self.core.owner.valid():
                raise RuntimeUnavailable("owner unavailable")
            self.core.active = True
            for route in self.core.routes:
                self.ingress.append(await self.client.subscribe(route, cb=self._submit))
            await self.client.flush()
            if not self.core.ready():
                raise RuntimeUnavailable("owner unavailable")
        except BaseException:
            await self.stop()
            raise RuntimeUnavailable("activation failed") from None

    async def stop(self):
        try:
            for subscription in self.ingress:
                try:
                    await subscription.unsubscribe()
                except Exception:
                    pass
            self.ingress.clear()
            while self.ingress_tasks:
                await asyncio.gather(*tuple(self.ingress_tasks), return_exceptions=True)
            if self.executor is not None:
                try:
                    await self.executor.unsubscribe()
                except Exception:
                    pass
                self.executor = None
            while self.tasks:
                await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
        finally:
            self.core.active = False
            close = getattr(self.core, "close", None)
            if callable(close):
                close()
