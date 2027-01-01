"""NAT traversal: which player gets which connection, and on Windows a real one through juice.dll."""
import asyncio
import ctypes
import socket
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from blr_node import nat
from blr_node.config import Config, save_nat


class FakePipe:
    made: list = []

    def __init__(self, _lib, port, send, changed):
        self.port, self.send, self.changed = port, send, changed
        self.up, self.offer, self.candidates, self.signals, self.closed = False, "", [], [], False
        FakePipe.made.append(self)

    def signal(self, kind, sdp):
        self.signals.append((kind, sdp))
        if kind == "ice":
            self.offer = sdp
            self.send({"type": "ice", "sdp": "answer"})

    def close(self):
        self.closed = True


class Pipes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakePipe.made = []
        for patch in (mock.patch.object(nat, "Pipe", FakePipe), mock.patch.object(nat, "library", lambda: None)):
            patch.start()
            self.addCleanup(patch.stop)
        self.sent = []

        async def send(message):
            self.sent.append(message)
        self.pipes = nat.NatPipes(types.SimpleNamespace(nat_enabled=True), send, {"7777": 7777, "7778": 7778}.get)

    async def signal(self, kind="ice", peer=11, key="7777", sdp="offer"):
        await self.pipes.handle({"type": kind, "key": key, "peer": peer, "sdp": sdp})
        await asyncio.sleep(0.01)

    async def test_one_connection_per_player_and_server(self):
        await self.signal()
        await self.signal("candidate", sdp="c")
        await self.signal(peer=12)
        await self.signal(key="7778")
        self.assertEqual([p.port for p in FakePipe.made], [7777, 7777, 7778])
        self.assertEqual(FakePipe.made[0].signals, [("ice", "offer"), ("candidate", "c")])
        self.assertEqual(self.sent[0], {"type": "ice", "sdp": "answer", "key": "7777", "peer": 11})

    async def test_a_launcher_that_starts_over_gets_a_new_connection(self):
        await self.signal()
        await self.signal()                   # the same offer again changes nothing
        self.assertEqual(len(FakePipe.made), 1)
        await self.signal(sdp="second")
        first, second = FakePipe.made
        self.assertTrue(first.closed)
        self.assertEqual(second.signals, [("ice", "second")])
        self.assertEqual(list(self.pipes.pipes.values()), [second])

    async def test_a_lost_connection_is_removed(self):
        await self.signal()
        [pipe] = FakePipe.made
        pipe.changed(nat.FAILED)
        await asyncio.sleep(0.05)
        self.assertTrue(pipe.closed)
        self.assertEqual(self.pipes.pipes, {})

    async def test_what_is_ignored(self):
        await self.signal(key="9999")
        await self.signal(peer=0)
        await self.signal(peer="11")
        await self.signal(sdp="")
        await self.signal(sdp="x" * (nat.MAX_SDP + 1))
        self.pipes.cfg.nat_enabled = False
        await self.signal()
        self.assertEqual(FakePipe.made, [])

    async def test_no_more_than_the_limit(self):
        with mock.patch.object(nat, "MAX_PIPES", 2):
            for peer in (1, 2, 3):
                await self.signal(peer=peer)
        self.assertEqual(len(FakePipe.made), 2)
        await self.pipes.stop()
        self.assertTrue(all(p.closed for p in FakePipe.made))


class Setting(unittest.TestCase):
    def test_it_is_off_until_chosen_and_is_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            path.write_text("[node]\nname = \"n\"\n", encoding="utf-8")
            cfg = Config()
            cfg.path = path
            self.assertFalse(cfg.nat_enabled)
            save_nat(cfg, True)
            self.assertIn("[nat]\nenabled = true", path.read_text(encoding="utf-8"))

    def test_layout_of_the_library(self):
        self.assertEqual(ctypes.sizeof(nat.JuiceConfig), 96)


class Joiner(nat.Pipe):
    """The player's side: sends its offer first, like the launcher."""

    def start(self):
        text = ctypes.create_string_buffer(nat.MAX_SDP)
        self.lib.juice_gather_candidates(self._agent)
        self.lib.juice_get_local_description(self._agent, text, len(text))
        self.send({"type": "ice", "sdp": text.value.decode()})

    def signal(self, kind, sdp):
        if kind == "ice":
            self.offer = sdp
            self.lib.juice_set_remote_description(self._agent, sdp.encode())
            for _when, candidate in self.candidates:
                self.lib.juice_add_remote_candidate(self._agent, candidate)
        else:
            super().signal(kind, sdp)


@unittest.skipUnless(sys.platform == "win32", "juice.dll needs Windows")
class RealConnection(unittest.IsolatedAsyncioTestCase):
    async def test_packets_go_both_ways_and_the_end_is_noticed(self):
        game, player = (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2))
        for sock in (game, player):
            sock.bind(("127.0.0.1", 0))
            sock.settimeout(5)
            self.addCleanup(sock.close)
        loop = asyncio.get_running_loop()
        joiner = None

        async def to_player(message):
            await asyncio.to_thread(joiner.signal, message["type"], message.get("sdp", ""))

        pipes = nat.NatPipes(types.SimpleNamespace(nat_enabled=True), to_player,
                             {"7777": game.getsockname()[1]}.get)
        self.assertEqual(pipes.error, "")

        def to_node(message):
            asyncio.run_coroutine_threadsafe(pipes.handle({**message, "key": "7777", "peer": 11}), loop)
        joiner = Joiner(nat.library(), player.getsockname()[1], to_node, lambda _state: None, stun=("", 0))
        await asyncio.to_thread(joiner.start)
        async with asyncio.timeout(20):
            while not (joiner.up and pipes.describe()["players"] == 1):
                await asyncio.sleep(0.05)

        # The sockets that the pipes opened towards the game and the player are found by what they send.
        joiner.lib.juice_send(joiner._agent, b"hello", 5)
        data, node_side = await asyncio.to_thread(game.recvfrom, 100)
        self.assertEqual(data, b"hello")
        game.sendto(b"world", node_side)
        data, _ = await asyncio.to_thread(player.recvfrom, 100)
        self.assertEqual(data, b"world")
        await asyncio.to_thread(joiner.close)
        await pipes.stop()
        self.assertEqual(pipes.pipes, {})


if __name__ == "__main__":
    unittest.main()
