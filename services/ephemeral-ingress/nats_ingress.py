"""Core NATS submit adapter: one request, one response, all under one lease."""
from ownership import OwnershipLost
from store import wipe
import wire


async def handle_submit(core, message):
    payload = bytearray(message.data)
    message.data = b""
    try:
        with core.owner.lease() as lease:
            response = core.submit(message.subject, message.reply, payload)
            if response is not None:
                core.require(lease)
                await message.respond(wire.canonical(response))
    except OwnershipLost:
        pass
    finally:
        wipe(payload)
