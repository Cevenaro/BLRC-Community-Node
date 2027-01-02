"""Node <-> Main Server link behaviour that must hold while the Main Server is away. Run: python -m unittest discover -s tests

Uses a fake Main Server (a websockets server in this process), no BLR.exe: reports survive an outage and a node
restart until acked, tickets of present players do not expire, protocol 2 hello, persisted server list.
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from websockets.asyncio.server import serve  # noqa: E402

from blr_node import config as config_mod  # noqa: E402
from blr_node.release import RELEASE  # noqa: E402
from blr_node.link import Link, ORDERS, PROTOCOL  # noqa: E402
from blr_node.shim import Tickets  # noqa: E402


class StubSupervisor:
    def __init__(self):
        self.relogins = 0

    def describe(self):
        return []

    def node_stats(self):
        return {"rss": 0}

    async def relogin_game_servers(self):
        self.relogins += 1


class FakeMain:
    """Welcomes every node; acks `match_end` only once `ack` is set. Records everything it receives."""

    def __init__(self):
        self.received: list[dict] = []
        self.connections = 0
        self.ack = False
        self.server = None
        self.port = 0

    async def handler(self, ws):
        self.connections += 1
        await ws.send(json.dumps({"type": "challenge", "nonce": "abc", "time": 1}))
        async for raw in ws:
            m = json.loads(raw)
            self.received.append(m)
            if m["type"] == "hello":
                await ws.send(json.dumps({"type": "welcome", "node_id": 1, "name": "t"}))
            elif m["type"] == "match_end" and self.ack:
                await ws.send(json.dumps({"type": "match_ack", "match_uid": m["match_uid"]}))

    async def start(self, port: int = 0):
        self.server = await serve(self.handler, "127.0.0.1", port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()


def make_cfg(tmp: Path, port: int) -> config_mod.Config:
    cfg = config_mod.Config(path=tmp / "config.toml", data_dir=tmp / "data")
    cfg.main_server, cfg.token, cfg.heartbeat, cfg.name = f"ws://127.0.0.1:{port}/node", "t", 1, "t"
    return cfg


class LinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_match_report_survives_outage_and_restart_until_acked(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            main = FakeMain()
            await main.start()
            port = main.port
            await main.stop()  # Main Server is down while the match ends
            cfg = make_cfg(tmp, port)
            link = Link(cfg)
            link.supervisor = StubSupervisor()
            await link.emit({"type": "match_end", "match_uid": "abc", "key": "7777", "players": []})
            self.assertIn("abc", (tmp / "data" / "outbox.jsonl").read_text())

            # the node restarts during the outage: a new Link reads the outbox from disk
            link = Link(cfg)
            link.supervisor = StubSupervisor()
            self.assertEqual(list(link.outbox.items), ["abc"])
            runner = asyncio.create_task(link.run())
            await asyncio.sleep(1.5)  # a failed connect attempt while it is still down
            await main.start(port)  # Main Server is back, but does not ack the first copy
            for _ in range(80):
                if any(m["type"] == "match_end" for m in main.received):
                    break
                await asyncio.sleep(0.1)
            hello = next(m for m in main.received if m["type"] == "hello")
            self.assertEqual(hello["protocol"], PROTOCOL)
            self.assertEqual(hello["version"], RELEASE.removeprefix("BLRC Community Node v"))
            self.assertEqual(hello["orders"], ORDERS)
            self.assertEqual([m["match_uid"] for m in main.received if m["type"] == "match_end"][:1], ["abc"])
            self.assertTrue((tmp / "data" / "outbox.jsonl").read_text().strip(), "no ack yet: still on disk")

            main.ack = True  # acked on the resend (30 s after the last send, or the next reconnect)
            link.outbox.sent.clear()
            for _ in range(60):
                if not link.outbox.items:
                    break
                await asyncio.sleep(0.1)
            self.assertEqual(link.outbox.items, {})
            self.assertEqual((tmp / "data" / "outbox.jsonl").read_text(), "")
            runner.cancel()
            await main.stop()

    async def test_ticket_of_a_present_player_does_not_expire(self):
        calls = []

        async def request(user_id):
            calls.append(user_id)
            return {"ok": True, "user_id": user_id, "profile": "", "inventory": ""}

        tickets = Tickets(request, ttl=0.05)
        self.assertIsNotNone(await tickets.get(5))
        tickets.hold(5)
        await asyncio.sleep(0.15)
        self.assertIsNotNone(await tickets.get(5))
        self.assertEqual(calls, [5], "held ticket must be reused, not fetched again")
        tickets.evict(5)
        self.assertIsNotNone(await tickets.get(5))
        self.assertEqual(calls, [5, 5], "after the player left a rejoin reads fresh data")
        self.assertIsNotNone(await tickets.get(6))
        await asyncio.sleep(0.15)
        await tickets.get(6)
        self.assertEqual(calls, [5, 5, 6, 6], "a ticket for someone who is not on a server still expires")


class ServerListTests(unittest.TestCase):
    def test_servers_json_overrides_the_seed_in_config_toml(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "config.toml").write_text('[[servers]]\nname = "Seed"\nmap = "HeloDeck"\nmode = "TDM"\n')
            self.assertEqual([s.name for s in config_mod.load(tmp / "config.toml").servers], ["Seed"])
            cfg = config_mod.load(tmp / "config.toml")
            cfg.servers = [config_mod.ServerSpec(name="Managed", map="Centre", mode="OS", persistent=True)]
            config_mod.save_servers(cfg)
            loaded = config_mod.load(tmp / "config.toml")
            self.assertEqual([(s.name, s.map, s.persistent) for s in loaded.servers], [("Managed", "Centre", True)])

    def test_shim_mode_needs_no_credentials_or_hosts_file(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "config.toml").write_text('[game]\ndata_source = "shim"\nargs = "-unattended"\n')
            cfg = config_mod.load(tmp / "config.toml")
            self.assertEqual(cfg.login_host, "127.0.0.1")
            self.assertTrue(cfg.args.startswith("?user=gameserver?password=shim"))
            (tmp / "config.toml").write_text('[game]\nlogin_host = "' + "x" * 26 + '"\n')
            with self.assertRaises(SystemExit):
                config_mod.load(tmp / "config.toml")


class WelcomeReloginTests(unittest.IsolatedAsyncioTestCase):
    async def test_welcome_asks_the_supervisor_to_relogin(self):
        with tempfile.TemporaryDirectory() as d:
            main = FakeMain()
            await main.start()
            cfg = make_cfg(Path(d), main.port)
            link = Link(cfg)
            supervisor = StubSupervisor()
            link.supervisor = supervisor
            runner = asyncio.create_task(link.run())
            for _ in range(50):
                if supervisor.relogins:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(supervisor.relogins, 1)
            runner.cancel()
            await main.stop()


class _Game:
    def __init__(self, result=True, boom=False):
        self.calls = 0
        self.result = result
        self.boom = boom

    def alive(self):
        return True

    def login_main(self):
        self.calls += 1
        if self.boom:
            raise RuntimeError("login job failed")
        return self.result


class SupervisorReloginTests(unittest.IsolatedAsyncioTestCase):
    async def test_shim_skips_and_main_logs_in_running_servers_only(self):
        from blr_node.supervisor import Slot, Supervisor

        async def emit(_message):
            return None

        cfg = config_mod.Config()
        cfg.data_source = "shim"
        cfg.args = "?user=gameserver?password=shim -unattended"
        supervisor = Supervisor(cfg, emit)
        running = _Game()
        stopped = _Game()
        supervisor.slots["up"] = Slot("up", config_mod.ServerSpec(name="Metro"), 7777, game=running, state="running")
        supervisor.slots["down"] = Slot("down", config_mod.ServerSpec(name="Dead"), 7778, game=stopped, state="starting")
        await supervisor.relogin_game_servers()
        self.assertEqual(running.calls, 0)

        cfg.data_source = "main"
        cfg.args = "?user=gameserver?password=secret -unattended"
        broken = _Game(boom=True)
        supervisor.slots["bad"] = Slot("bad", config_mod.ServerSpec(name="Bad"), 7779, game=broken, state="running")
        await supervisor.relogin_game_servers()
        self.assertEqual(running.calls, 1)
        self.assertEqual(stopped.calls, 0)
        self.assertEqual(broken.calls, 1)


class RemoteControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_remote_control_refuses_and_ping_is_echoed(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = config_mod.Config(path=Path(d) / "config.toml", data_dir=Path(d) / "data")
            # Community defaults to opt-in OFF; official defaults to ON unless disabled
            self.assertFalse(cfg.remote_control_enabled())
            cfg.tier = "official"
            self.assertTrue(cfg.remote_control_enabled())
            cfg.disable_remote_control = True
            self.assertFalse(cfg.remote_control_enabled())
            link = Link(cfg)

            class Ws:
                def __init__(self):
                    self.sent = []

                async def send(self, raw):
                    self.sent.append(json.loads(raw))

            ws = Ws()
            reply = {"type": "ack", "id": 7, "ok": True}
            await link._run_order(ws, "restart_server", 7, {"key": "a"}, reply)
            self.assertFalse(reply["ok"])
            self.assertIn("remote control", reply["error"])
            self.assertFalse(ws.sent[-1]["ok"])

            # Remote instance creation is always refused even when remote_control is enabled
            cfg.remote_control = True
            cfg.disable_remote_control = False
            spawn_reply = {"type": "ack", "id": 8, "ok": True}
            await link._run_order(ws, "start_server", 8, {"spec": {"name": "x"}}, spawn_reply)
            self.assertFalse(spawn_reply["ok"])
            self.assertIn("disabled", spawn_reply["error"])

            await link._order(ws, {"type": "ping", "t": 12.5})
            self.assertEqual(ws.sent[-1], {"type": "pong", "t": 12.5})


class MainAddressTests(unittest.TestCase):
    def test_empty_address_is_default_main_and_a_host_gains_the_node_port(self):
        from blr_node.config import DEFAULT_MAIN, normalize_main, set_toml_key
        self.assertEqual(normalize_main(""), DEFAULT_MAIN)
        self.assertEqual(normalize_main("example.test"), "ws://example.test:9010/node")
        self.assertEqual(normalize_main("wss://example.test:9010/node"), "wss://example.test:9010/node")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            set_toml_key(path, "node", "disable_remote_control", "true")
            cfg = config_mod.load(path)
            self.assertTrue(cfg.disable_remote_control)


if __name__ == "__main__":
    unittest.main()
