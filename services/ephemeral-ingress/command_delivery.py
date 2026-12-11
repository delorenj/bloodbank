"""Partial JetStream delivery adapter; not an activation/subscription manager."""
from __future__ import annotations

import asyncio


async def dispatch(core, message, publish_outcome):
    """Execute off-loop; publish fixed outcome before ack, never ack a nonowner.

    The integration must provide a schema-valid reply publisher and independently
    establish exclusive durable subscription before making the core active.
    """
    if not core.ready():
        return
    result = await asyncio.to_thread(core.execute, message.subject, message.data)
    if result is None or not core.ready():
        return
    await publish_outcome(result)
    if core.ready():
        await message.ack()
