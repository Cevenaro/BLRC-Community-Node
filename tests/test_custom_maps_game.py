"""The game's own map list gets the custom maps when their pack does not refill it itself. Fake engine, no BLR.exe."""
from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node import catalog  # noqa: E402
from blr_node.custom_maps import CustomMap  # noqa: E402
from blr_node.game.process import GameProcess  # noqa: E402

DEFAULT, STORE, MAP_CLASS = 1, 2, 3
NAMES = {DEFAULT: ("FoxDataStore_MenuItems", "Default__FoxDataStore_MenuItems"),
         STORE: ("FoxDataStore_MenuItems", "FoxDataStore_MenuItems_0"), MAP_CLASS: ("Class", "FoxDataProvider_MapInfo")}


class RefillTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(catalog.CUSTOM_MAPS.clear)
        catalog.CUSTOM_MAPS[:] = [CustomMap(-1, "Arena", "Arena", "Arena", category="custom")]

    def run_with(self, listed: list[str], returned: int):
        calls, writes = [], []
        game = GameProcess.__new__(GameProcess)
        game.proc = SimpleNamespace(tarray=lambda at, limit: list(range(100, 100 + len(listed))),
                                    fstring=lambda at: listed[at - 100 - 0x40], write=lambda at, data: writes.append((at, data)))
        game.objects = SimpleNamespace(all=lambda: list(NAMES), class_name=lambda o: NAMES[o][0], name=lambda o: NAMES[o][1],
                                       names=SimpleNamespace(find=lambda wanted: {n: 7 for n in wanted}))
        game.layout = SimpleNamespace(off=lambda cls, prop: {"MapProviders": 0x80, "MapName": 0x40}[prop])

        def call_event(target, index, params):
            calls.append((target, index, params))
            return params[:4] + struct.pack("<Iii", 0xABC, returned, returned)

        game.engine = SimpleNamespace(call_event=call_event)
        game._refill_map_list()
        return calls, writes

    def test_a_missing_map_refills_the_list(self):
        calls, writes = self.run_with(["Metro", "Evac"], 3)
        self.assertEqual(calls, [(b"\xbe" + struct.pack("<I", STORE), 7, struct.pack("<I", MAP_CLASS) + bytes(12))])
        self.assertEqual(writes, [(STORE + 0x80, struct.pack("<Iii", 0xABC, 3, 3))])

    def test_a_pack_that_refills_it_itself_is_left_alone(self):
        self.assertEqual(self.run_with(["Metro", "Arena"], 3), ([], []))

    def test_an_answer_without_new_maps_is_not_used(self):
        self.assertEqual(self.run_with(["Metro", "Evac"], 2)[1], [])

    def test_nothing_happens_without_custom_maps(self):
        catalog.CUSTOM_MAPS.clear()
        self.assertEqual(self.run_with(["Metro"], 3), ([], []))


if __name__ == "__main__":
    unittest.main()
