"""Local stand-in for the Main Server's auth / item / super servers, for the node's own game servers.

Each game-server BLR.exe logs in to the Main Server as a client (hosts `*.blwest1.perfectworld.com`, ports
9000-9003) and then asks for the profile and inventory of every player who joins. Measured against the real Main
Server (11 Nov), that is all it sends:

    Auth :9000   Hello, Heartbeat, Login (reply T:type:status:userId:online:name)
    Item :9001   Hello, Heartbeat, Login, QueryBasicProfile <userId>, QueryInventory <userId>:T, ConsumeItem <userId>:T|F:...
    Super:9002   Hello, Heartbeat, Login

With `data_source = "shim"` the node answers those on 127.0.0.1 itself. Logins are accepted locally (the node is the
only peer); the two player queries are served from a join ticket the Main Server builds and sends over the
WebSocket link once (`ticket_request` -> `join_ticket`).
"""
from __future__ import annotations

import asyncio
import base64
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from .. import log
from .wire import Message, MessageType, decode_all, encode

logger = log.get("Shim")

ROLES = {"auth": 9000, "item": 9001, "super": 9002, "social": 9003}
HANDSHAKE = b"B7r!"


@dataclass
class Ticket:
    profile: bytes    # reply body of QueryBasicProfile
    inventory: bytes  # reply body of QueryInventory
    expires: float


# Asks the Main Server for a ticket; returns the join_ticket message or None.
Request = Callable[[int], Awaitable[dict | None]]


class Tickets:
    """Join tickets by user id. A miss asks the Main Server (one request per user at a time)."""

    def __init__(self, request: Request, ttl: float):
        self._request = request
        self.ttl = ttl
        self._tickets: dict[int, Ticket] = {}
        self._inflight: dict[int, asyncio.Future] = {}
        # Players currently on a game server: their ticket does not expire, so a map change or a second query during a
        # Main Server outage still works. One holder per game server the player is on (the same account may be on
        # two servers, or rejoin one before the old leave is seen): the ticket is dropped only when the last holder
        # releases it.
        self._holders: dict[int, set[str]] = {}

    def hold(self, user_id: int, holder: str = "") -> None:
        self._holders.setdefault(user_id, set()).add(holder)

    def release(self, user_id: int, holder: str = "") -> None:
        """One game server no longer has this player; the ticket goes once nobody else does."""
        holders = self._holders.get(user_id)
        if holders is not None:
            holders.discard(holder)
            if not holders:
                del self._holders[user_id]
        if user_id not in self._holders:
            self._tickets.pop(user_id, None)

    def release_holder(self, holder: str) -> None:
        """A game server stopped or crashed: everything it held is released."""
        for user_id in [u for u, h in self._holders.items() if holder in h]:
            self.release(user_id, holder)

    def put(self, message: dict) -> Ticket | None:
        """A join_ticket from the Main Server (reply to a request, or pushed on its own)."""
        if not message.get("ok"):
            return None
        ticket = Ticket(base64.b64decode(message.get("profile", "")), base64.b64decode(message.get("inventory", "")),
                        time.time() + self.ttl)
        self._tickets[int(message["user_id"])] = ticket
        return ticket

    def evict(self, user_id: int, holder: str = "") -> None:
        """Forget a player who left, so a rejoin reads fresh data (they may have bought something in between)."""
        self.release(user_id, holder)

    def _purge(self) -> None:
        now = time.time()
        for user_id in [u for u, t in self._tickets.items() if t.expires < now and u not in self._holders]:
            del self._tickets[user_id]

    async def get(self, user_id: int) -> Ticket | None:
        self._purge()
        ticket = self._tickets.get(user_id)
        if ticket is not None:
            return ticket
        pending = self._inflight.get(user_id)
        if pending is None:
            pending = self._inflight[user_id] = asyncio.ensure_future(self._fetch(user_id))
        return await asyncio.shield(pending)

    async def _fetch(self, user_id: int) -> Ticket | None:
        try:
            message = await self._request(user_id)
            return self.put(message) if message else None
        finally:
            self._inflight.pop(user_id, None)


class Shim:
    def __init__(self, tickets: Tickets, host: str = "127.0.0.1", ports: dict[str, int] | None = None,
                 server_user_id: int = 1004):
        self.tickets = tickets
        self.host = host
        self.ports = ports or ROLES
        self.server_user_id = server_user_id
        self._servers: list[asyncio.base_events.Server] = []

    async def start(self) -> None:
        for role, port in self.ports.items():
            try:
                server = await asyncio.start_server(lambda r, w, role=role: self._client(role, r, w), self.host, port)
            except OSError as ex:
                await self.stop()
                raise SystemExit(f"shim: cannot listen on {self.host}:{port} ({role}): {ex}. Is the Main Server (or "
                                 f"another node) on this machine using it? Use data_source = \"main\" there.") from ex
            self._servers.append(server)
        logger.info(f"answering game-server logins on {self.host}:{'/'.join(str(p) for p in self.ports.values())}")

    async def stop(self) -> None:
        for server in self._servers:
            server.close()
        self._servers.clear()

    async def _client(self, role: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        buffer, handshaken, queued = bytearray(), False, []
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buffer += chunk
                for message in decode_all(buffer):
                    if message.type == MessageType.Hello:
                        handshaken = True
                        writer.write(encode(MessageType.Hello, "T"))
                        for m in queued:
                            await self._dispatch(role, m, writer)
                        queued.clear()
                    elif not handshaken:
                        queued.append(message)
                    else:
                        await self._dispatch(role, message, writer)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception:
            logger.exception(f"{role} connection failed")
        finally:
            writer.close()

    async def _dispatch(self, role: str, message: Message, writer: asyncio.StreamWriter) -> None:
        kind = message.type
        if kind == MessageType.Heartbeat:
            return
        if kind == MessageType.Login:
            if role == "auth":  # T : user type : status (1 connected) : user id : players online : name
                writer.write(encode(kind, f"T:0:1:{self.server_user_id}:1:"))
            else:
                writer.write(encode(kind, "T"))
            return
        if role == "item" and kind in (MessageType.QueryBasicProfile, MessageType.QueryInventory):
            fields = message.fields
            user_id = int(fields[0]) if fields and fields[0].isdigit() else 0
            ticket = await self.tickets.get(user_id) if user_id > 0 else None
            if ticket is None:
                logger.warning(f"no join ticket for user {user_id}, refusing")
                writer.write(encode(kind, f"F:{user_id}"))
            elif kind == MessageType.QueryBasicProfile:
                writer.write(encode(kind, ticket.profile))
            else:
                writer.write(encode(kind, ticket.inventory))
            return
        if role == "item" and kind == MessageType.ConsumeItem:
            fields = message.fields
            user_id = int(fields[0]) if fields and fields[0].isdigit() else 0
            if user_id > 0:
                logger.info(f"item: ConsumeItem user {user_id} ({max(0, len(fields) - 2)} item(s)) -> T:{user_id}")
                writer.write(encode(kind, f"T:{user_id}"))
            else:
                logger.warning(f"item: ConsumeItem with invalid user id ({len(message.body)} bytes), refusing")
                writer.write(encode(kind, f"F:{user_id}"))
            return
        logger.warning(f"{role}: unhandled message {kind} ({len(message.body)} bytes), ignored")
