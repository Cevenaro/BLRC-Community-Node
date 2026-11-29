"""Control message 18, the two ticket chunks a client sends when it joins a game server.

The captured layout (Agents/python-server/notes.md) is message id 0x12 already stripped, then 2 bytes
and an FString (i32 length including NUL, then bytes; a negative length is UTF-16). Two of these travel
per join, about 2,900 bits together. This Main Server never issues that blob at login, so a parsed chunk
is not proof that a player is who the node claims. IP matching stays the check until a chunk verifies
as something this server handed out.
"""
from __future__ import annotations

import struct


def parse_chunk(payload: bytes) -> tuple[int, str] | None:
    """(prefix, text) or None when the bytes are not one chunk."""
    if len(payload) < 6:
        return None
    prefix = struct.unpack_from("<H", payload, 0)[0]
    length = struct.unpack_from("<i", payload, 2)[0]
    if length == 0:
        return prefix, ""
    if length < 0:
        chars = (-length) * 2
        if 6 + chars > len(payload):
            return None
        raw = payload[6:6 + chars]
        return prefix, raw[:-2].decode("utf-16-le", "replace")
    if 6 + length > len(payload):
        return None
    raw = payload[6:6 + length]
    return prefix, raw[:-1].decode("latin-1") if length else ""


def is_login_ticket(text: str) -> bool:
    """True only for a ticket this Main Server created. It creates none of this shape."""
    return False
