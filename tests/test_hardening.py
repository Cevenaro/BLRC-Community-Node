"""Node hardening (audit F11/F21 follow-ups): ticket holders are reference-counted per game server, orders that change
the server set are serialized, config/token files are written atomically (and owner-only where the OS allows)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node import config as config_mod, fsutil  # noqa: E402
from blr_node.link import Link, SERIAL_ORDERS  # noqa: E402
from blr_node.shim import Shim, Tickets  # noqa: E402
from blr_node.shim.wire import Message, MessageType, decode_all, encode  # noqa: E402
try:
    from tests.test_link import StubSupervisor, make_cfg  # noqa: E402
except ModuleNotFoundError:
    class StubSupervisor:  # type: ignore[no-redef]
        def __init__(self):
            self.relogins = 0

        def describe(self):
            return []

        def node_stats(self):
            return {"rss": 0}

        async def relogin_game_servers(self):
            self.relogins += 1

    def make_cfg(tmp: Path, port: int):  # type: ignore[no-redef]
        cfg = config_mod.Config(path=tmp / "config.toml", data_dir=tmp / "data")
        cfg.main_server, cfg.token, cfg.heartbeat, cfg.name = f"ws://127.0.0.1:{port}/node", "t", 1, "t"
        return cfg


def _tickets(ttl=0.05):
    calls = []

    async def request(user_id):
        calls.append(user_id)
        return {"ok": True, "user_id": user_id, "profile": "", "inventory": ""}

    return Tickets(request, ttl=ttl), calls


class TicketHolders(unittest.IsolatedAsyncioTestCase):
    async def test_same_account_on_two_servers_keeps_its_ticket_until_both_release(self):
        tickets, calls = _tickets()
        await tickets.get(5)
        tickets.hold(5, "7777")
        tickets.hold(5, "7778")
        tickets.evict(5, "7777")   # left the first server, still on the second
        await asyncio.sleep(0.15)
        await tickets.get(5)
        self.assertEqual(calls, [5], "ticket must survive: server 7778 still has the player")
        tickets.evict(5, "7778")
        await tickets.get(5)
        self.assertEqual(calls, [5, 5], "last holder gone: a rejoin reads fresh data")

    async def test_hold_before_the_ticket_arrives_still_protects_it(self):
        tickets, calls = _tickets()
        tickets.hold(8, "7777")   # player_joined can be seen before anything fetched the ticket
        await tickets.get(8)
        await asyncio.sleep(0.15)
        await tickets.get(8)
        self.assertEqual(calls, [8])

    async def test_a_stopped_server_releases_everything_it_held(self):
        tickets, calls = _tickets()
        await tickets.get(5)
        await tickets.get(6)
        tickets.hold(5, "7777")
        tickets.hold(6, "7777")
        tickets.hold(6, "7778")
        tickets.release_holder("7777")
        await tickets.get(5)
        await tickets.get(6)
        self.assertEqual(calls, [5, 6, 5], "5 had only the dead server; 6 is still on 7778")

    async def test_link_events_drive_holders(self):
        with tempfile.TemporaryDirectory() as d:
            link = Link(make_cfg(Path(d), 1))
            link.supervisor = StubSupervisor()
            await link.emit({"type": "player_joined", "key": "7777", "user_id": 5})
            await link.emit({"type": "player_joined", "key": "7778", "user_id": 5})
            await link.emit({"type": "player_left", "key": "7777", "user_id": 5})
            self.assertEqual(link.tickets._holders, {5: {"7778"}})
            await link.emit({"type": "server_stopped", "key": "7778", "reason": "crashed"})
            self.assertEqual(link.tickets._holders, {})


class SerialOrders(unittest.IsolatedAsyncioTestCase):
    async def test_orders_that_change_the_server_set_run_one_at_a_time_in_arrival_order(self):
        trace = []

        class Sup(StubSupervisor):
            async def configure_server(self, key, spec):
                trace.append("cfg+")
                await asyncio.sleep(0.15)
                trace.append("cfg-")
                return {"key": key, "port": 7777, "restarted": False, "updated": True, "server": {"name": "a"}}

            async def reset_match(self, key, hard=False):
                trace.append("reset")
                return {"key": key, "port": 7777, "mode": "intermission", "restarted": False}

            def get_config(self):
                trace.append("get_config")
                return {}

        class Ws:
            def __init__(self):
                self.sent = []

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d), 1)
            cfg.remote_control = True
            link = Link(cfg)
            link.supervisor = Sup()
            ws = Ws()
            spec = {"name": "a", "map": "OffShore", "mode": "TDM"}
            orders = [{"type": "configure_server", "id": 1, "key": "7777", "spec": spec},
                      {"type": "reset_match", "id": 2, "key": "7777"},
                      {"type": "get_config", "id": 3}]
            await asyncio.gather(*(asyncio.create_task(link._order(ws, m)) for m in orders))
        self.assertEqual(trace, ["cfg+", "get_config", "cfg-", "reset"],
                         "the read runs while configure works; the reset waits for configure before it")
        self.assertEqual([m["ok"] for m in sorted(ws.sent, key=lambda m: m["id"])], [True, True, True])

    def test_reads_and_kicks_are_not_serialized(self):
        self.assertEqual(SERIAL_ORDERS, {"configure_server", "reset_match", "restart_server", "set_servers",
                                         "dlc_chunk", "dlc_apply", "dlc_remove",
                                         "turn_grant"})


class Files(unittest.TestCase):
    def test_atomic_write_replaces_in_one_step(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sub" / "config.toml"
            fsutil.atomic_write(path, "one\n")
            fsutil.atomic_write(path, "two\n")
            self.assertEqual(path.read_text(), "two\n")
            self.assertEqual([p.name for p in path.parent.iterdir()], ["config.toml"], "no temp file left behind")

    def test_a_failed_write_keeps_the_old_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "token"
            fsutil.atomic_write(path, "old")
            real = os.replace

            def broken(*_):
                raise OSError("disk full")

            os.replace = broken
            try:
                with self.assertRaises(OSError):
                    fsutil.atomic_write(path, "new")
            finally:
                os.replace = real
            self.assertEqual(path.read_text(), "old")
            self.assertEqual([p.name for p in path.parent.iterdir()], ["token"])

    def test_private_files_are_restricted(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "token"
            fsutil.atomic_write(path, "secret", private=True)
            self.assertEqual(path.read_text(), "secret")
            if sys.platform == "win32":
                import subprocess
                acl = subprocess.run(["icacls", str(path)], capture_output=True, text=True).stdout
                self.assertNotIn("BUILTIN\\Users", acl)
                self.assertNotIn("Everyone", acl)
            else:
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class AtomicWriteConcurrent(unittest.TestCase):
    def test_parallel_writers_to_one_file(self):
        import tempfile
        import threading
        from pathlib import Path

        from blr_node.fsutil import atomic_write

        errors = []
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "layout.json"

            def work(i):
                try:
                    for n in range(40):
                        atomic_write(target, f"{i}:{n}")
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=work, args=(i,)) for i in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual([p.name for p in Path(d).iterdir()], ["layout.json"])


class ShimConsumeItemTests(unittest.IsolatedAsyncioTestCase):
    async def test_consume_item_replies_ok_for_valid_user_and_fail_for_invalid(self):
        class FakeWriter:
            def __init__(self) -> None:
                self.buf = bytearray()

            def write(self, data: bytes) -> None:
                self.buf += data

        tickets, _ = _tickets()
        shim = Shim(tickets)

        writer = FakeWriter()
        await shim._dispatch("item", Message(MessageType.ConsumeItem, b"1005:T:30001,1:30002,1"), writer)
        replies = decode_all(writer.buf)
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0].type, MessageType.ConsumeItem)
        self.assertEqual(replies[0].raw, b"T:1005")

        bad_writer = FakeWriter()
        await shim._dispatch("item", Message(MessageType.ConsumeItem, b"bad:T:30001,1"), bad_writer)
        bad_replies = decode_all(bad_writer.buf)
        self.assertEqual(len(bad_replies), 1)
        self.assertEqual(bad_replies[0].type, MessageType.ConsumeItem)
        self.assertEqual(bad_replies[0].raw, b"F:0")


if __name__ == "__main__":
    unittest.main()
