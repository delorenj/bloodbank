"""JetStream delivery adapter: execute, publish the outcome, then acknowledge."""
from __future__ import annotations

import asyncio

import core as ingress
from ownership import OwnershipLost
import wire


def correlation(payload):
    """The command id to answer to, and its correlation; safe to repeat, but not proof of a caller."""
    try:
        envelope = wire.parse_wire(payload)
    except wire.WireError:
        return None, None
    return tuple(value if ingress.uuid_ok(value) else None for value in (envelope.get("command_id"), envelope.get("correlationid")))


async def dispatch(core, message, publish_outcome):
    """``publish_outcome(command_id, correlation_id, outcome)`` maps to the registered reply.

    A nonowner never publishes or acknowledges. The lease spans all three steps,
    so the lock cannot be released between the outcome and its acknowledgement.
    """
    try:
        with core.owner.lease() as lease:
            outcome = await asyncio.to_thread(core.execute, message.subject, message.data)
            if outcome is None:
                return
            core.require(lease)
            await publish_outcome(*correlation(message.data), outcome)
            core.require(lease)
            await message.ack()
    except OwnershipLost:
        pass
