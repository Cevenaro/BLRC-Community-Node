"""The Windows service's parent process, its config file and the page's open status, on any system."""
import asyncio
import io
import json
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from blr_node import config as config_mod
from blr_node import service
from blr_node.clientpack import EXE
from blr_node.panel.auth import PanelStore


def child(code: str) -> list[str]:
    return [sys.executable, "-c", code]


class HostTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.runs = self.home / "runs"

    def host(self, code: str) -> service.Host:
        code = f"import sys; open({str(self.runs)!r}, 'a').write('x'); " + code
        return service.Host(child(code), self.home, self.home / "logs" / "service.log", retry=0.05)

    def count(self) -> int:
        return len(self.runs.read_text()) if self.runs.is_file() else 0

    def test_a_restart_the_node_asks_for_and_a_crash_start_it_again(self):
        host = self.host(f"n = len(open({str(self.runs)!r}).read()); sys.exit({{1: 75, 2: 1}}.get(n, 0))")
        self.assertEqual(host.run(), 0)
        self.assertEqual(self.count(), 3)

    def test_stop_closes_stdin_and_does_not_start_it_again(self):
        host = self.host("sys.stdin.read(); print('bye')")
        runner = threading.Thread(target=host.run)
        runner.start()
        while self.count() == 0:
            time.sleep(0.02)
        host.stop(10)
        runner.join(10)
        self.assertFalse(runner.is_alive())
        self.assertEqual(self.count(), 1)
        self.assertIn("bye", (self.home / "logs" / "service.log").read_text())

    def test_a_node_that_does_not_stop_is_ended(self):
        host = self.host("import time; time.sleep(60)")
        runner = threading.Thread(target=host.run)
        runner.start()
        while self.count() == 0:
            time.sleep(0.02)
        host.stop(0.2)
        runner.join(10)
        self.assertFalse(runner.is_alive())

    def test_stop_while_waiting_to_try_again(self):
        host = self.host("sys.exit(1)")
        host.retry = 30
        runner = threading.Thread(target=host.run)
        runner.start()
        while host.child is None or host.child.poll() is None:
            time.sleep(0.02)
        host.stop()
        runner.join(5)
        self.assertFalse(runner.is_alive())


class InstallTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "node"
        self.home.mkdir()
        self.live = Path(folder.name) / "Live"
        for name, data in {EXE: b"exe", "FoxGame/Config/a.ini": b"ini", "FoxGame/Movies/x.bik": b"film",
                           "FoxGame/DLC/PCConsole/MyMap/MyMap.upk": b"map"}.items():
            path = self.live / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    def copy(self) -> list[dict]:
        out = io.StringIO()
        with redirect_stdout(out):
            service.copy_client(self.live, self.home)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_copies_what_a_server_needs_and_reports_progress(self):
        from blr_node import clientpack
        with mock.patch.object(clientpack, "KNOWN_EXE_SHA256", clientpack.sha256(self.live / EXE)):
            events = self.copy()
        self.assertEqual((self.home / "client/FoxGame/DLC/PCConsole/MyMap/MyMap.upk").read_bytes(), b"map")
        self.assertFalse((self.home / "client/FoxGame/Movies").exists())
        self.assertFalse((self.home / "client.part").exists())
        self.assertEqual(events[-1]["done"], events[-1]["total"])
        self.assertEqual(self.copy(), [])       # there already: left as it is

    def test_refuses_another_exe_before_copying(self):
        with self.assertRaisesRegex(service.InstallError, "stock v1.40"):
            self.copy()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_config_loads_and_is_kept(self):
        port = service.write_config(self.home, "au.example", 'A "quoted" name')
        cfg = config_mod.load(self.home / "config.toml")
        self.assertEqual((cfg.name, cfg.main_server), ('A "quoted" name', config_mod.normalize_main("au.example")))
        self.assertEqual((cfg.panel_host, cfg.panel_port, cfg.auto_onboard), ("127.0.0.1", port, False))
        self.assertEqual(Path(cfg.blr_exe), self.home / "client" / EXE)
        self.assertFalse(cfg.remote_control_enabled())
        self.assertEqual(service.write_config(self.home, "other.example", "x"), port)
        self.assertEqual(tomllib.loads((self.home / "config.toml").read_text())["node"]["name"], 'A "quoted" name')

    def test_the_page_takes_the_next_free_port(self):
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            taken = s.getsockname()[1]
            self.assertNotEqual(service.free_port(range(taken, taken + 50)), taken)

    def test_user_ids(self):
        self.assertEqual(service.valid_sid("s-1-5-21-1-2-3-1001"), "S-1-5-21-1-2-3-1001")
        self.assertEqual(service.valid_sid(""), "")
        for bad in ("S-1", "WD", "S-1-5-21-1)(A;;GA;;;WD", "S-1-5-21-x"):
            with self.assertRaises(service.InstallError):
                service.valid_sid(bad)

    def test_setup_code_from_the_installer(self):
        store = PanelStore(self.home / "panel.json")
        self.assertFalse(store.setup_code_chosen())
        store.set_setup_code("ABCdef123456")
        self.assertTrue(store.setup_code_chosen())      # so the log does not show it
        self.assertEqual(store.ensure_setup_code(), "abcdef123456")
        store.create_owner("abcdef123456", "owner", "a long password")
        store.set_setup_code("zzzzzz999999")
        self.assertFalse(store.code_ok("zzzzzz999999"))
        with self.assertRaises(ValueError):
            store.set_setup_code("short")


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_without_signing_in_and_says_nothing_private(self):
        from types import SimpleNamespace

        from blr_node.panel.server import Panel
        with tempfile.TemporaryDirectory() as folder:
            cfg = config_mod.Config(name="Node", public_host="203.0.113.5", panel_host="127.0.0.1", panel_port=0,
                                    data_dir=Path(folder))
            slots = [{"state": "running", "players": 3}, {"state": "booting", "players": 0}]
            panel = Panel(cfg, SimpleNamespace(describe=lambda: slots), SimpleNamespace(onboarded=True, _ws=None))
            await panel.start()
            try:
                port = panel._server.sockets[0].getsockname()[1]
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(b"GET /api/health HTTP/1.1\r\n\r\n")
                head, _, body = (await reader.read()).partition(b"\r\n\r\n")
                writer.close()
            finally:
                await panel.stop()
        self.assertIn(b"200 OK", head)
        data = json.loads(body)
        self.assertEqual((data["servers_running"], data["servers_total"], data["players_online"]), (1, 2, 3))
        self.assertNotIn("203.0.113.5", body.decode())
        self.assertEqual(set(data), {"version", "name", "setup_complete", "onboarded", "connected", "servers_running",
                                     "servers_total", "players_online", "nat"})


if __name__ == "__main__":
    unittest.main()
