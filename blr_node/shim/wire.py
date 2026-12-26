"""PW wire format as BLR.exe v1.40 speaks it: "<<" + XXTEA('<' pad type '>' + XXTEA(body)) + ">>".

Self-contained copy of what the Main Server's `blr/protocol` does (the node package must not import it). Bodies that
start with "ZX" + int32 length are zlib compressed; ticket bodies already are, so they are passed through as-is.
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

KEY = (0xFE9823DF, 0xDFAB9823, 0x433ABC66, 0x68732FFD)
PASSES = 12
DELTA = 0x9E3779B9
MASK = 0xFFFFFFFF
OPEN, CLOSE = 0x3C, 0x3E
HEADER, FOOTER = b"<<", b">>"


class MessageType:
    """The few message ids a game server uses (PWAPICommon v0.982, see the Main Server's protocol/types.py)."""
    Hello = 0
    Login = 1
    QueryInventory = 6
    Heartbeat = 43
    QueryBasicProfile = 96
    ConsumeItem = 141


def _mx(y: int, z: int, s: int, p: int, e: int) -> int:
    return ((((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ ((s ^ y) + (KEY[(p & 3) ^ e] ^ z))) & MASK


def _words(data: bytes) -> list[int]:
    padded = data + b"\0" * (-len(data) % 4)
    return list(struct.unpack(f"<{len(padded) // 4}I", padded))


def _crypt(v: list[int], encrypt: bool) -> None:
    n = len(v)
    if n <= 1:
        return
    rounds = 6 + 52 // n
    if encrypt:
        s, z = 0, v[n - 1]
        for _ in range(rounds):
            s = (s + DELTA) & MASK
            e = (s >> 2) & 3
            for p in range(n - 1):
                v[p] = (v[p] + _mx(v[p + 1], z, s, p, e)) & MASK
                z = v[p]
            v[n - 1] = (v[n - 1] + _mx(v[0], z, s, n - 1, e)) & MASK
            z = v[n - 1]
    else:
        s, y = (rounds * DELTA) & MASK, v[0]
        while s != 0:
            e = (s >> 2) & 3
            for p in range(n - 1, 0, -1):
                v[p] = (v[p] - _mx(y, v[p - 1], s, p, e)) & MASK
                y = v[p]
            v[0] = (v[0] - _mx(y, v[n - 1], s, 0, e)) & MASK
            y = v[0]
            s = (s - DELTA) & MASK


def _xxtea(data: bytes, encrypt: bool) -> bytes:
    v = _words(data)
    for _ in range(PASSES):
        _crypt(v, encrypt)
    return struct.pack(f"<{len(v)}I", *v)


@dataclass(frozen=True)
class Message:
    type: int
    body: bytes

    @property
    def raw(self) -> bytes:
        return decompress(self.body)

    @property
    def fields(self) -> list[str]:
        return self.raw.decode("utf-8", "replace").split(":")


def encode(msg_type: int, body: bytes | str) -> bytes:
    if isinstance(body, str):
        body = body.encode("utf-8")
    if not body:
        body = b"\x01"
    inner = _xxtea(body, True)
    padding = len(inner) - len(body)
    return HEADER + _xxtea(bytes((OPEN, padding, int(msg_type) & 0xFF, CLOSE)) + inner, True) + FOOTER


def _frame(data: bytes) -> Message | None:
    if len(data) == 4 and data[0] == OPEN and data[3] == CLOSE and data[2] != 0xFF:
        return Message(data[2], b"")
    if len(data) < 8 or len(data) % 4:
        return None
    head = _xxtea(data, False)
    if head[0] != OPEN or head[3] != CLOSE or head[1] > 4 or head[2] == 0xFF:
        return None
    body = _xxtea(head[4:], False)
    if head[1] > len(body):
        return None
    return Message(head[2], body[: len(body) - head[1]])


def decode_all(buffer: bytearray) -> list[Message]:
    """Removes every complete message from buffer (a ">>" inside encrypted data is skipped by trying the next one)."""
    messages: list[Message] = []
    while True:
        start = buffer.find(HEADER)
        if start < 0:
            del buffer[: max(0, len(buffer) - 1)]
            return messages
        del buffer[:start]
        footer = buffer.find(FOOTER, 2)
        while footer >= 0:
            message = _frame(bytes(buffer[2:footer]))
            if message is not None:
                messages.append(message)
                del buffer[: footer + 2]
                break
            footer = buffer.find(FOOTER, footer + 1)
        else:
            if len(buffer) > 1 << 20:
                buffer.clear()
            return messages


def decompress(body: bytes) -> bytes:
    if len(body) <= 6 or body[:2] != b"ZX":
        return body
    size = struct.unpack_from("<i", body, 2)[0]
    try:
        return zlib.decompress(body[6:])[:size]
    except zlib.error:
        return body
