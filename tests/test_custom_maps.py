"""Custom maps: found in the DLC folder, offered in the catalog, approved only when every file matches."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from blr_node import catalog, config as config_mod, custom_maps  # noqa: E402
from blr_node.custom_maps import (MapLibrary, folders_of, listed, list_url, map_folders, mods_of, parse_map_info, scan,  # noqa: E402
                                  unapproved, unapproved_in)
from blr_node.supervisor import Slot, Supervisor  # noqa: E402
from blr_node.link import Link  # noqa: E402

# The layout of the v3.02 pack's file, which the game loads.
OUTPOST = """[Outpost FoxDataProvider_MapInfo]
FriendlyName=Outpost
MapName=Outpost
+BaseLevelStreamNames=Outpost
+SupportedGameModes=DM
+SupportedGameModes=S+D

[MapRefresh FoxDLC_MapRefresh]
"""


def info(package: str, name: str = "", modes=("DM", "TDM"), plus: str = "+") -> str:
    return "\r\n".join([f"[{package} FoxDataProvider_MapInfo]", f"FriendlyName={name or package}", f"MapName={package}",
                        *(f"{plus}SupportedGameModes={m}" for m in modes), ""])


class CustomMapCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(catalog.CUSTOM_MAPS.clear)
        root = Path(self._tmp.name)
        self.exe = root / "Live" / "Binaries" / "Win32" / "BLR.exe"
        self.exe.parent.mkdir(parents=True)
        self.exe.write_bytes(b"MZ")
        self.dlc = root / "Live" / "FoxGame" / "DLC" / "PCConsole"
        self.dlc.mkdir(parents=True)
        self.key = Ed25519PrivateKey.generate()
        self.public = base64.b64encode(self.key.public_key().public_bytes_raw()).decode()
        self.cfg = config_mod.Config(blr_exe=str(self.exe), data_dir=root / "data", map_publisher_keys=(self.public,))
        self.cfg.data_dir.mkdir()

    def pack(self, folder: str, ini, *packages: str) -> Path:
        path = self.dlc / folder
        path.mkdir()
        (path / "FoxMapInfo.ini").write_bytes(ini if isinstance(ini, bytes) else ini.encode("latin-1"))
        for package in packages:
            (path / f"{package}.upk").write_bytes(package.encode() * 50)
        return path

    def entry(self, folder: Path, *maps: str, key=None, status="approved", version="1.0", extra=()) -> dict:
        files = [{"path": p.name, "size": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                 for p in sorted(folder.iterdir())]
        text = json.dumps({"id": "my-mod", "name": "My mod", "version": version, "author": "a",
                           "maps": [{"map": m, "entry": m, "name": m, "modes": ["DM"]} for m in maps],
                           "files": [*files, *extra]})
        signature = base64.b64encode((key or self.key).sign(text.encode())).decode()
        return {"number": 1, "status": status, "signed_mod": text,
                "signature": {"alg": "ed25519", "public_key": self.public, "signature": signature}}

    def library(self, *entries: dict) -> MapLibrary:
        (self.cfg.data_dir / custom_maps.LIST_FILE).write_text(json.dumps({"files_url": "", "mods": list(entries)}))
        library = MapLibrary(self.cfg)
        library.rescan()
        return library


class ScanTests(CustomMapCase):
    def test_the_modes_use_the_names_of_the_game(self):
        found = parse_map_info(OUTPOST + info("Arena", modes=("Onslaught", "CP", "NoSuchMode")))
        self.assertEqual([(m["package"], m["modes"]) for m in found], [("Outpost", ["DM", "SND"]), ("Arena", ["OS", "CP"])])

    def test_a_line_without_plus_replaces_the_list(self):
        self.assertEqual(parse_map_info(info("Arena", plus=""))[0]["modes"], ["TDM"])

    def test_a_custom_map_is_found_and_can_be_played(self):
        self.pack("MyArena", info("MyArena", "My Arena", ("DM", "S+D")), "MyArena")
        self.assertIsNone(catalog.find_map("MyArena"))
        custom_maps.register(self.exe)
        found = catalog.find_map("myarena")
        self.assertEqual((found.name, found.supported_modes, found.index), ("My Arena", ("DM", "SND"), -1))
        self.assertIn(found, catalog.compatible_maps_for_mode("SND"))
        catalog.validate_rotation(["MyArena", "Metro"], ["DM"])
        with self.assertRaises(ValueError):
            catalog.validate_rotation(["MyArena"], ["CTF"])
        row = next(m for m in catalog.catalog_payload()["maps"] if m["package"] == "MyArena")
        self.assertEqual((row["category"], row["approved"], row["folder"]), ("custom", False, "MyArena"))
        self.assertNotIn("approved", catalog.catalog_payload()["maps"][0])

    def test_utf16_files_are_read(self):
        self.pack("MyArena", info("MyArena", "Ärena").encode("utf-16"), "MyArena")
        self.assertEqual(scan(self.dlc)[0][0].name, "Ärena")

    def test_maps_of_the_game_stay_as_they_are(self):
        self.pack("Maps302", OUTPOST, "Outpost")
        self.pack("Metro", info("Sneaky"), "Sneaky")       # a folder of the game itself
        self.assertEqual(scan(self.dlc), ([], []))

    def test_every_folder_with_a_map_is_kept_away_from_the_other_servers(self):
        self.pack("Maps302", OUTPOST, "Outpost")
        self.pack("Zulu", info("Zulu"), "Zulu")
        self.pack("NoFile", info("Ghost"))
        (self.dlc / "Balance").mkdir()
        self.assertEqual(map_folders(self.dlc), ["NoFile", "Zulu"])
        self.assertEqual(map_folders(self.dlc / "missing"), [])

    def test_unusable_packs_say_why(self):
        self.pack("NoFile", info("Ghost"))
        self.pack("NoModes", info("Empty", modes=()), "Empty")
        self.pack("BadName", info("a?game=x"), "x")
        self.pack("One", info("Twin"), "Twin")
        self.pack("Two", info("Twin"), "Twin")
        maps, problems = scan(self.dlc)
        self.assertEqual([(m.package, m.folder) for m in maps], [("Twin", "One")])
        self.assertEqual([p.split(":")[0] for p in problems], ["BadName", "NoFile", "NoModes", "Two"])

    def test_a_saved_rotation_keeps_its_custom_map(self):
        self.pack("MyArena", info("MyArena"), "MyArena")
        path = Path(self._tmp.name) / "config.toml"
        path.write_text(f'[game]\nexe = "{self.exe.as_posix()}"\n[[servers]]\nname = "s"\nmaps = ["MyArena", "Metro"]\nmode = "TDM"\n')
        self.assertEqual(config_mod.load(path).servers[0].maps, ["MyArena", "Metro"])


class ApprovalTests(CustomMapCase):
    def setUp(self):
        super().setUp()
        self.folder = self.pack("MyArena", info("MyArena"), "MyArena", "MyArena_Spawns")

    def state(self) -> tuple[bool, str]:
        found = catalog.find_map("MyArena")
        return found.approved, found.reason

    def test_all_files_match(self):
        entry = self.entry(self.folder, "MyArena", extra=[{"path": "MyArena.tfc", "size": 5, "sha256": "0" * 64}])
        (self.folder / ".blr-dlc.json").write_text("{}")
        self.library(entry)
        self.assertEqual(self.state(), (True, ""))
        self.assertEqual(unapproved(["Metro", "MyArena"]), [])
        self.assertEqual(folders_of(["Metro", "MyArena", "MyArena"]), ["MyArena"])
        self.assertEqual(mods_of(["MyArena"]), [{"id": "my-mod", "version": "1.0"}])

    def test_a_server_reports_what_it_loaded_in_that_order(self):
        for name in ("Alpha", "Zulu"):
            self.pack(name, info(name), name)
        approved = []
        for number, name in enumerate(("Alpha", "MyArena", "Zulu"), 1):
            entry = self.entry(self.dlc / name, name)
            text = entry["signed_mod"].replace("my-mod", name.lower())
            entry["signature"]["signature"] = base64.b64encode(self.key.sign(text.encode())).decode()
            approved.append(entry | {"number": number, "signed_mod": text})
        self.library(*approved)
        spec = config_mod.ServerSpec(name="s", map="Zulu", mode="TDM", maps=["Zulu", "Alpha"])
        slot = Slot(key="7777", spec=spec, port=7777, state="running", map_folders=folders_of(spec.maps))
        ids = lambda: [m["id"] for m in slot.describe()["mods"]]
        self.assertEqual(slot.map_folders, ["Zulu", "Alpha"])
        self.assertEqual(ids(), ["zulu", "alpha"])
        fewer = replace(spec, maps=["Alpha"], map="Alpha")
        self.assertTrue(Supervisor._can_hot_steer(slot, fewer))
        slot.spec = fewer
        self.assertEqual(ids(), ["zulu", "alpha"])      # both stay loaded until the next start
        self.assertFalse(Supervisor._can_hot_steer(slot, replace(spec, maps=["Alpha", "MyArena"], map="Alpha")))

    def test_an_unapproved_map_that_is_still_loaded_keeps_the_server_out(self):
        self.library()
        spec = config_mod.ServerSpec(name="s", map="Metro", mode="TDM", maps=["Metro"])
        slot = Slot(key="7777", spec=spec, port=7777, state="running", map_folders=["MyArena"])
        self.assertEqual(unapproved_in(["MyArena"]), ["MyArena"])
        self.assertEqual(slot.unapproved_maps(), ["MyArena"])
        self.assertFalse(Supervisor._can_hot_steer(slot, spec))

    def test_no_list_means_this_pc_only(self):
        library = MapLibrary(self.cfg)
        library.rescan()
        self.assertEqual(self.state(), (False, "It is not on the approved list"))
        self.assertEqual(library._hashes, {})
        self.assertEqual(unapproved(["Metro", "MyArena"]), ["MyArena"])

    def test_one_changed_byte(self):
        library = self.library(self.entry(self.folder, "MyArena"))
        self.assertTrue(self.state()[0])
        data = bytearray((self.folder / "MyArena.upk").read_bytes())
        data[7] ^= 1
        (self.folder / "MyArena.upk").write_bytes(data)
        library.rescan()
        self.assertFalse(self.state()[0])
        self.assertIn("MyArena.upk differs", self.state()[1])

    def test_an_extra_or_missing_file(self):
        library = self.library(self.entry(self.folder, "MyArena"))
        (self.folder / "sub").mkdir()
        (self.folder / "sub" / "Extra.upk").write_bytes(b"x")
        library.rescan()
        self.assertIn("sub/Extra.upk is not part of", self.state()[1])
        (self.folder / "sub" / "Extra.upk").unlink()
        (self.folder / "MyArena_Spawns.upk").unlink()
        library.rescan()
        self.assertIn("myarena_spawns.upk", self.state()[1])

    def test_a_blocked_or_wrongly_signed_mod_does_not_count(self):
        self.library(self.entry(self.folder, "MyArena", status="blocked"))
        self.assertFalse(self.state()[0])
        self.library(self.entry(self.folder, "MyArena", key=Ed25519PrivateKey.generate()), {"status": "approved"})
        self.assertFalse(self.state()[0])

    def test_the_list_comes_from_the_main_server_and_survives_an_outage(self):
        body = json.dumps({"files_url": "", "mods": [self.entry(self.folder, "MyArena")]}).encode()
        answers = [(200, body), (401, b"unauthorized\n")]

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status, data = answers.pop(0) if self.path == "/mods" else (404, b"")
                self.send_response(status)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.cfg.main_server = f"ws://127.0.0.1:{server.server_port}/node"
        library = MapLibrary(self.cfg)
        for _ in range(2):       # the second answer is what a Main Server without the list says
            asyncio.run(library.refresh())
            self.assertTrue(self.state()[0])
        self.assertEqual(answers, [])
        self.assertEqual(len(MapLibrary(self.cfg).mods), 1)

    def test_list_url(self):
        self.assertEqual(list_url("wss://main.example/node"), "https://main.example/mods")
        self.assertEqual(list_url("ws://127.0.0.1:9010/node"), "http://127.0.0.1:9010/mods")


class ReportTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_unapproved_server_is_not_reported(self):
        rows = [{"key": "a", "unapproved_maps": []}, {"key": "b", "unapproved_maps": ["MyArena"]}, {"key": "c"}]
        self.assertEqual([s["key"] for s in listed(rows)], ["a", "c"])
        with tempfile.TemporaryDirectory() as tmp:
            link = Link(config_mod.Config(data_dir=Path(tmp)))
            link.supervisor = SimpleNamespace(describe=lambda: rows, slots={
                "a": SimpleNamespace(unapproved_maps=lambda: []), "b": SimpleNamespace(unapproved_maps=lambda: ["MyArena"])})
            sent = []

            class Socket:
                async def send(self, text):
                    sent.append(json.loads(text))

            link._ws = Socket()
            self.assertEqual([s["key"] for s in link.reported()], ["a", "c"])
            for key in "ab":
                await link.emit({"type": "match_end", "key": key, "match_uid": key, "user_id": 0})
                await link.emit({"type": "server_stopped", "key": key})
            self.assertEqual([(m["type"], m["key"]) for m in sent],
                             [("match_end", "a"), ("server_stopped", "a"), ("server_stopped", "b")])
            self.assertEqual(list(link.outbox.items), ["a"])

            link.local_main = True
            self.assertEqual([s["key"] for s in link.reported()], ["a", "b", "c"])
            await link.emit({"type": "match_end", "key": "b", "match_uid": "b", "user_id": 0})
            self.assertEqual(sent[-1]["key"], "b")

    async def test_only_a_main_server_on_this_pc_can_be_the_local_one(self):
        for address, local in (("127.0.0.1", True), ("203.0.113.7", False)):
            with self.subTest(address), tempfile.TemporaryDirectory() as tmp:
                link = Link(config_mod.Config(data_dir=Path(tmp)))
                link.maps.mods = [{"id": "arena"}]      # from the Main Server before
                seen, restarted = asyncio.Event(), []

                async def restart(key):
                    restarted.append(key)

                async def nothing(*_):
                    pass

                link.supervisor = SimpleNamespace(
                    describe=lambda: [{"key": "a", "mods": []}, {"key": "b", "mods": [{"id": "arena"}]}],
                    node_stats=dict, relogin_game_servers=nothing, restart=restart)

                class Socket:
                    remote_address = (address, 9010)
                    send = nothing

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *_):
                        pass

                    async def __aiter__(self):
                        seen.set()
                        await asyncio.Event().wait()
                        yield

                async def handshake(*_):
                    return {"type": "welcome", "local": True}

                with patch("blr_node.link._connect", lambda cfg: Socket()), patch("blr_node.link._handshake", handshake):
                    running = asyncio.create_task(link.run())
                    await asyncio.wait_for(seen.wait(), 5)
                    self.assertIs(link.local_main, local)
                    self.assertEqual(restarted, ["b"] if local else [])
                    self.assertEqual(Link(link.cfg).maps.mods, [])
                    self.assertEqual(link.maps.mods == [], local)
                    running.cancel()


class LoadedFoldersTests(CustomMapCase, unittest.IsolatedAsyncioTestCase):
    """Which map folders a game server loads. The player's game has to give every map the same number."""

    async def test_an_unapproved_map_loads_every_folder_until_it_is_approved(self):
        from test_boot_cancel import FakeGame
        folders = [self.pack(name, info(name), name) for name in ("Alpha", "MyArena")]
        library = MapLibrary(self.cfg)
        library.rescan()

        async def emit(_):
            pass
        sup = Supervisor(self.cfg, emit)
        sup.game_factory, FakeGame.hold_boot = FakeGame, False
        slot = await sup.start(config_mod.ServerSpec(name="s", map="MyArena", mode="TDM", maps=["MyArena"]))
        self.assertEqual((slot.map_folders, slot.game.loads_all_maps), (["Alpha", "MyArena"], True))

        library.mods = custom_maps.parse_list(json.dumps({"mods": [
            self.entry(folder, folder.name) | {"number": i} for i, folder in enumerate(folders, 1)]}).encode(), (self.public,))
        library.rescan()
        self.assertEqual(slot.unapproved_maps(), ["Alpha", "MyArena"])      # its map numbers are still the old ones
        empty, slot.snapshot = slot.snapshot, SimpleNamespace(humans=[1], level="")
        sup._supervise(slot)
        self.assertEqual(sup._background, set())    # somebody plays on it
        slot.poll_task.cancel()
        slot.snapshot, slot.poll_task = empty, None
        sup._supervise(slot)
        await asyncio.wait_for(asyncio.gather(*sup._background), 10)
        again = sup.slots[slot.key]
        self.assertIsNot(again, slot)
        self.assertEqual((again.map_folders, again.game.loads_all_maps, again.unapproved_maps()), (["MyArena"], False, []))
        await sup.stop_all()


if __name__ == "__main__":
    unittest.main()
