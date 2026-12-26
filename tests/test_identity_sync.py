"""Identity agreed with the Main Server: local edits are proposed, manager edits are saved. No BLR.exe."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from blr_node import config as config_mod  # noqa: E402
from blr_node.identity_sync import IdentitySync  # noqa: E402


def cfg_in(d: str, name: str = "BLRC-NODE-AU-01") -> config_mod.Config:
    path = Path(d) / "config.toml"
    if not path.exists():
        path.write_text(f'[node]\nname = "{name}"\nregion = "AU"\npublic_host = "1.2.3.4"\n', encoding="utf-8")
    return config_mod.load(path)


def main_has(name, region="AU", host="1.2.3.4", error=""):
    return {"name": name, "region": region, "public_host": host, "error": error}


class IdentitySyncTest(unittest.TestCase):
    def test_first_link_proposes_only_the_name(self):
        with tempfile.TemporaryDirectory() as d:
            sync = IdentitySync(cfg_in(d))
            self.assertEqual(sync.proposal(), {"name": "BLRC-NODE-AU-01"})
            sync.accept(main_has("BLRC-NODE-AU-01", "AU", "5.6.7.8"))
            self.assertEqual(cfg_in(d).public_host, "5.6.7.8")   # Main Server's address wins the first time
            self.assertEqual(IdentitySync(cfg_in(d)).proposal(), {})

    def test_default_name_never_replaces_the_manager_name(self):
        with tempfile.TemporaryDirectory() as d:
            sync = IdentitySync(cfg_in(d, "node"))
            self.assertEqual(sync.proposal(), {})
            sync.accept(main_has("Community Node 2"))
            self.assertEqual(cfg_in(d).name, "Community Node 2")

    def test_manager_edit_is_saved_and_a_local_edit_is_proposed(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = cfg_in(d)
            sync = IdentitySync(cfg)
            sync.accept(main_has("BLRC-NODE-AU-01"))
            self.assertTrue(sync.accept(main_has("From manager")))
            self.assertEqual(cfg_in(d).name, "From manager")
            config_mod.save_node_settings(cfg, name="BLRC-NODE-AU-01")   # deliberately back to the replaced name
            sync.edited("name")
            self.assertEqual(sync.proposal(), {"name": "BLRC-NODE-AU-01"})

    def test_environment_name_does_not_undo_a_manager_edit(self):
        with tempfile.TemporaryDirectory() as d:
            sync = IdentitySync(cfg_in(d))
            sync.accept(main_has("BLRC-NODE-AU-01"))
            sync.accept(main_has("From manager"))
            again = cfg_in(d)
            again.name = "BLRC-NODE-AU-01"   # BLR_NODE_NAME on the next start
            self.assertEqual(IdentitySync(again).proposal(), {})

    def test_refused_name_returns_to_the_stored_one(self):
        with tempfile.TemporaryDirectory() as d:
            sync = IdentitySync(cfg_in(d))
            sync.accept(main_has("n1", error="another node is already named 'BLRC-NODE-AU-01'"))
            self.assertIn("already named", sync.error)
            self.assertEqual(cfg_in(d).name, "n1")
            self.assertEqual(sync.proposal(), {})

    def test_older_main_server_changes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            sync = IdentitySync(cfg_in(d))
            self.assertFalse(sync.accept(None))
            self.assertEqual(sync.proposal(), {"name": "BLRC-NODE-AU-01"})
            self.assertFalse((Path(d) / "data" / "identity.json").exists())


class LiveIdentityTest(unittest.IsolatedAsyncioTestCase):
    async def test_panel_edit_and_manager_push_on_a_live_link(self):
        from test_link import FakeMain, StubSupervisor
        from blr_node.link import Link

        class Main(FakeMain):
            name = "Community Node 2"

            async def handler(self, ws):
                self.ws = ws
                await ws.send(json.dumps({"type": "challenge", "nonce": "abc", "time": 1}))
                async for raw in ws:
                    m = json.loads(raw)
                    if m["type"] in ("hello", "identity"):
                        propose = m["identity"]["propose"] if m["type"] == "hello" else m["propose"]
                        self.name = propose.get("name", self.name)
                        block = main_has(self.name)
                        await ws.send(json.dumps({"type": "welcome", "node_id": 1, "name": self.name, "identity": block}
                                                 if m["type"] == "hello" else {"type": "identity", **block}))

        with tempfile.TemporaryDirectory() as d:
            main = Main()
            await main.start()
            cfg = cfg_in(d)
            cfg.main_server = f"ws://127.0.0.1:{main.port}/node"
            link = Link(cfg)
            link.supervisor = StubSupervisor()
            task = asyncio.create_task(link.run())
            try:
                async with asyncio.timeout(5):
                    while link._ws is None:
                        await asyncio.sleep(0.02)
                self.assertEqual(main.name, "BLRC-NODE-AU-01")
                config_mod.save_node_settings(cfg, name="AU 2")
                await link.send_identity("name")
                self.assertEqual((main.name, link.identity.error), ("AU 2", ""))
                await main.ws.send(json.dumps({"type": "identity", **main_has("Renamed")}))
                async with asyncio.timeout(5):
                    while cfg.name != "Renamed":
                        await asyncio.sleep(0.02)
                self.assertEqual(cfg_in(d).name, "Renamed")
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await main.stop()


if __name__ == "__main__":
    unittest.main()
