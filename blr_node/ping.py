"""UDP answer for the in-game server browser.

The client pings each listed server's public host on the region ping port (8999). The login
screen sends QueryServerAvailability (type 8). The 1.40 server browser sends type 0 with a
4-byte nonce, and the Main Server answers that with "T". Either miss draws 2000 ms. The game
port speaks UE3 and does not answer these frames, so the reply comes from the node, on the
address the server list advertises. One socket covers every server on this host.
"""
from __future__ import annotations

import asyncio

from . import log
from .shim.wire import decode_all, encode

logger = log.get("Ping")

PING_PORT = 8999
AVAILABILITY = 8  # MessageType.QueryServerAvailability, Main Server protocol/types.py
REPLY = "T:3:0:0"
# The 1.40 browser pings with type 0 and a 4-byte nonce; the Main Server answers type 0 "T".
BROWSER_PING = 0
BROWSER_REPLY = "T"


def reply_for(data: bytes) -> bytes | None:
    """The datagram to send back, or None when this is not a browser ping."""
    messages = decode_all(bytearray(data))
    if any(message.type == AVAILABILITY for message in messages):
        return encode(AVAILABILITY, REPLY)
    if any(message.type == BROWSER_PING for message in messages):
        return encode(BROWSER_PING, BROWSER_REPLY)
    return None


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self._seen: set[str] = set()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        reply = reply_for(data)
        if reply is None or self.transport is None:
            return
        self.transport.sendto(reply, addr)
        if addr[0] not in self._seen:
            self._seen.add(addr[0])
            logger.info(f"answered {addr[0]}")

    def error_received(self, exc: Exception) -> None:
        logger.debug(f"udp error ignored: {exc}")


async def serve(host: str = "0.0.0.0", port: int = PING_PORT):
    """Binds the browser-ping socket. A failure is logged and returns None; the node keeps running."""
    loop = asyncio.get_running_loop()
    try:
        transport, _ = await loop.create_datagram_endpoint(lambda: _Protocol(), local_addr=(host, port))
    except OSError as exc:
        logger.warning(f"server-browser ping not started on udp {port}: {exc}")
        return None
    bound = transport.get_extra_info("sockname")
    logger.info(f"server-browser ping listening on udp {bound[0]}:{bound[1]}")
    return transport
