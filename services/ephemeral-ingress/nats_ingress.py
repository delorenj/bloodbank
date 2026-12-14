"""NATS submit callback adapter; owning service must enforce all activation gates.

Not a standalone service: this callback does not start a subscription, establish
TLS/ACLs, fence an owner, or implement durable command delivery.
"""
import wire
from store import wipe


async def handle_submit(core, message):
    payload = bytearray(message.data)
    message.data = b""
    try:
        response = core.submit(message.subject, message.reply, payload)
        if response is not None and core.ready():
            await message.respond(wire.canonical(response))
    finally:
        wipe(payload)
