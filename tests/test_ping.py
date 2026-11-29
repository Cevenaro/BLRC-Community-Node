"""The server browser's UDP 8999 ping: the clear 8-byte frame and the reply the client times."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node.ping import AVAILABILITY, BROWSER_PING, BROWSER_REPLY, REPLY, reply_for, serve  # noqa: E402
from blr_node.shim.wire import decode_all, encode  # noqa: E402

FRAME = bytes.fromhex("3c3c3c00083e3e3e")


class BrowserPing(unittest.IsolatedAsyncioTestCase):
    def test_clear_frame_decodes_as_availability(self):
        messages = decode_all(bytearray(FRAME))
        self.assertEqual([(m.type, m.body) for m in messages], [(AVAILABILITY, b"")])

    def test_reply_is_online(self):
        reply = reply_for(FRAME)
        self.assertIsNotNone(reply)
        messages = decode_all(bytearray(reply))
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].type, AVAILABILITY)
        self.assertEqual(messages[0].raw, REPLY.encode())

    def test_browser_type_zero_ping_is_answered(self):
        nonce = b"\x11\x22\x33\x44"
        reply = reply_for(encode(BROWSER_PING, nonce))
        self.assertIsNotNone(reply)
        messages = decode_all(bytearray(reply))
        self.assertEqual(messages[0].type, BROWSER_PING)
        self.assertEqual(messages[0].raw, BROWSER_REPLY.encode())
        clear = reply_for(bytes.fromhex("3c3c3c00003e3e3e"))
        self.assertEqual(decode_all(bytearray(clear))[0].raw, BROWSER_REPLY.encode())

    def test_other_datagrams_are_ignored(self):
        self.assertIsNone(reply_for(b"\x00\x40\x1e\x3e"))  # what the game port answered
        self.assertIsNone(reply_for(b""))

    async def test_socket_answers_the_frame(self):
        transport = await serve("127.0.0.1", 0)
        self.assertIsNotNone(transport)
        port = transport.get_extra_info("sockname")[1]
        loop = asyncio.get_running_loop()
        sock_reply: asyncio.Future = loop.create_future()

        class Catch(asyncio.DatagramProtocol):
            def datagram_received(self, data: bytes, addr: tuple) -> None:
                if not sock_reply.done():
                    sock_reply.set_result(data)

        client, _ = await loop.create_datagram_endpoint(lambda: Catch(), local_addr=("127.0.0.1", 0))
        try:
            client.sendto(FRAME, ("127.0.0.1", port))
            data = await asyncio.wait_for(sock_reply, 2)
        finally:
            client.close()
            transport.close()
        messages = decode_all(bytearray(data))
        self.assertEqual(messages[0].raw, REPLY.encode())
