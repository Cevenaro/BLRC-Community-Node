"""Mutators: what a lobby may change, and that an edit applies without a restart."""
import json
import struct
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from blr_node import config as config_mod
from blr_node.config import ServerSpec
from blr_node.game.mutators import BLOCKED_COST, DEPOT_SIZE, GEAR_SIZE, SLOT_SIZE, MutatorRuntime
from blr_node.mutators import DEPOT_SECONDARIES, PRIMARIES, SECONDARIES, clean, decode_loadout, mutator_setting, pack_slot
from test_runtime import RuntimeBase

CODE = "BLR1-RSJXG-B00NQ-14Y07-ZY8FN-DC5CY-4001Z-ZZJPA"


class CleanTests(unittest.TestCase):
    def test_values_of_a_normal_server_are_dropped(self):
        self.assertEqual(clean({"allow_gear": True, "headshots_only": False, "gravity": 1, "gear": {}, "loadout": " "}), {})
        self.assertEqual(clean({"gravity": 0.5, "rounds": 3.0, "allow_gear": False}),
                         {"gravity": 0.5, "rounds": 3, "allow_gear": False})
        self.assertEqual(clean({"gear": {"helmet": 30301, "attachments": [12001]}}),
                         {"gear": {"helmet": 30301, "attachments": [12001]}})

    def test_bad_values_are_refused(self):
        for bad in ([], {"nope": 1}, {"gravity": 0}, {"gravity": "1"}, {"gravity": float("nan")}, {"rounds": 1.5},
                    {"headshots_only": 1}, {"headshots_only": True, "allow_headshots": False},
                    {"team_spawn_tickets": 5, "personal_spawn_tickets": 5}, {"loadout": CODE[:-1] + "B"},
                    {"gear": {"boots": 1}}, {"gear": {"helmet": "x"}}, {"gear": {"attachments": [1, 2, 3, 4, 5]}}):
            with self.assertRaises(ValueError, msg=str(bad)):
                clean(bad)

    def test_slots_keep_their_position(self):
        self.assertEqual(clean({"gear": {"attachments": [None, 12001, -1, 0]}}), {"gear": {"attachments": [0, 12001, -1]}})
        self.assertEqual(clean({"depots": [0, -1, 20001]}), {"depots": [0, -1, 20001]})
        self.assertEqual(clean({"depots": [0, 0], "gear": {"attachments": [0]}}), {})
        for bad in ({"depots": [1] * 6}, {"depots": [-2]}, {"depots": [True]}, {"depots": 5}, {"depots": ["x"]}):
            with self.assertRaises(ValueError, msg=str(bad)):
                clean(bad)

    def test_forced_weapons(self):
        self.assertEqual(clean({"primary": 40003, "secondary": 0}), {"primary": 40003})
        self.assertEqual(clean({"primary": 40003, "allow_primaries": False}), {"allow_primaries": False})
        for bad in ({"primary": 40001}, {"secondary": 40003}, {"primary": -1}, {"primary": "x"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                clean(bad)

    def test_the_panel_offers_what_the_node_accepts(self):
        items = json.loads((Path(__file__).parents[1] / "ui/src/components/gearItems.json").read_text(encoding="utf-8"))
        self.assertEqual({i for i, _ in items["primary"]}, set(PRIMARIES))
        self.assertEqual({i for i, _ in items["secondary"]}, set(SECONDARIES))
        # The depot list without the three supplies is the second group of the secondary dropdown.
        self.assertEqual({i for i, _ in items["depot"]} - {20000, 20001, 20010}, set(DEPOT_SECONDARIES))
        self.assertEqual(clean({"secondary": 20012}), {"secondary": 20012})
        for bad in ({"secondary": 20001}, {"primary": 20012}):
            with self.assertRaises(ValueError, msg=str(bad)):
                clean(bad)

    def test_loadout_code(self):
        slot = decode_loadout(CODE.lower())
        self.assertEqual(len(pack_slot(slot)), 24)
        self.assertTrue(all(0 <= v <= 1023 for v in slot.values()))

    def test_setting_bits(self):
        self.assertEqual(mutator_setting(0, {"headshots_only": True, "allow_gear": True}), 1 << 15 | 1 << 11)
        self.assertEqual(mutator_setting(0x98009, {"allow_depots": False}), 0x98001)

    def test_spec_checks_and_keeps_them(self):
        spec = ServerSpec.from_dict({"name": "A", "map": "Metro", "mode": "TDM", "mutators": {"gravity": 0.5}})
        self.assertEqual(spec.mutators, {"gravity": 0.5})
        with self.assertRaises(ValueError):
            ServerSpec.from_dict({"name": "A", "map": "Metro", "mode": "TDM", "mutators": {"gravity": 99}})


class Memory:
    """A flat piece of memory with the few reads the runtime uses."""

    def __init__(self):
        self.data, self.top = bytearray(0x40000), 0x100

    def new(self, size):
        at, self.top = self.top, self.top + size + 16
        return at

    def read(self, at, size):
        return bytes(self.data[at:at + size])

    def write(self, at, data):
        self.data[at:at + len(data)] = data

    def u32(self, at):
        return struct.unpack_from("<I", self.data, at)[0]

    def i32(self, at):
        return struct.unpack_from("<i", self.data, at)[0]

    def fstring(self, at, limit=256):
        ptr, num = struct.unpack_from("<Ii", self.data, at)
        return self.read(ptr, num * 2).decode("utf-16-le").rstrip("\0") if ptr and num > 0 else ""

    def tarray(self, at, limit=4096):
        ptr, num = struct.unpack_from("<Ii", self.data, at)
        return list(struct.unpack_from(f"<{num}I", self.data, ptr)) if ptr else []

    def strict_reads(self):
        return nullcontext()

    def put(self, at, *words):
        self.write(at, struct.pack(f"<{len(words)}i", *words))

    def text(self, at, value):
        raw = (value + "\0").encode("utf-16-le") if value else b""
        ptr = self.new(len(raw)) if raw else 0
        self.write(ptr, raw) if raw else None
        self.put(at, ptr, len(raw) // 2, len(raw) // 2)

    def array(self, at, size, rows):
        ptr = self.new(size * len(rows))
        self.put(at, ptr, len(rows), len(rows))
        return [ptr + i * size for i in range(len(rows))]


class PlayerTests(unittest.TestCase):
    """The player half of the runtime against a model of the game's memory."""

    OFFSETS = {"PRIArray": 0, "Loadout": 0, "bBot": 4, "WeaponLoadouts": 0x100, "GearInfo": 0x200, "AvatarIndex": 0x240,
               "CurrentLoadoutIndex": 0x244, "UnlockablesDataStore": 0x248, "DepotItems": 0x300, "DepotPresetNames": 0x40,
               "PrimaryWeaponNames": 0x4C, "SecondaryWeaponNames": 0x58, "AmmoModNames": 0x64, "MuzzleModNames": 0x70,
               "StockModNames": 0x7C, "BarrelModNames": 0x88, "ScopeModNames": 0x94, "GripModNames": 0xA0,
               "DefaultWeaponPresets": 0, "DepotPresets": 0xC, "MagazineProviderArray": 0, "AttachmentProviderArray": 0xC,
               "HelmetProviderArray": 0x18, "UpperBodyProviderArray": 0x24, "LowerBodyProviderArray": 0x30,
               "TacticalProviderArray": 0x3C, "SecondaryWeaponInfo": 0x250}
    DEPOTS = [("Health", 20001, 100), ("Ammo", 20000, 100), ("WpnPreset_FLA_0", 20003, 350), ("WpnPreset_RL_1", 20011, 400),
              ("WpnPreset_HST_0", 20004, 1300), ("WpnPreset_KTN_0", 20012, 350)]

    def setUp(self):
        m = self.mem = Memory()
        self.gri, self.pri, self.loadout, cls, self.store, self.unlocks = (m.new(0x800) for _ in range(6))
        m.put(m.array(self.gri, 4, [0])[0], self.pri)
        m.put(self.pri, self.loadout)
        m.put(self.loadout + 0x34, cls)
        m.put(cls + 0x154, self.loadout)         # the default object holds the same name lists
        m.put(self.loadout + 0x248, self.store)
        self.names = {1: "Mag_556"}
        for prop, names in {"DepotPresetNames": [d[0] for d in self.DEPOTS], "AmmoModNames": ["None"],
                            "PrimaryWeaponNames": ["FoxWeapon_SMG", "FoxWeapon_AssaultRifle"],
                            "SecondaryWeaponNames": ["FoxWeapon_9mmPistol"], "MuzzleModNames": ["A", "Muz_1"],
                            "StockModNames": ["Sto_1"], "BarrelModNames": ["A", "B", "Bar_1"], "ScopeModNames": ["Sco_1"],
                            "GripModNames": ["A"]}.items():
            for at, name in zip(m.array(self.loadout + self.OFFSETS[prop], 12, names), names):
                m.text(at, name)
        preset, = m.array(self.unlocks, 0xB0, [0])
        for at, name in {0x50: "FoxWeapon_AssaultRifle", 0x5C: "Muz_1", 0x68: "Sto_1", 0x74: "Bar_1", 0x80: "Mag_556_3",
                         0x8C: "Sco_1"}.items():
            m.text(preset + at, name)
        for at, (name, item, cost) in zip(m.array(self.unlocks + 0xC, DEPOT_SIZE, self.DEPOTS), self.DEPOTS):
            m.put(at, item)
            m.text(at + 8, name)
            m.text(at + 0x50, name + "_Wpn")
            m.text(at + 0x98, "Grip_1" if item == 20012 else "")
            m.put(at + 0xC8, cost)
        for at, item in ((0, 0), (0xC, 12001), (0x18, 30301)):
            providers = [m.new(0x80), m.new(0x80)]
            for ptr, provider in zip(m.array(self.store + at, 4, providers), providers):
                m.put(ptr, provider)
            m.put(providers[1] + 0x68, item)
            m.put(providers[1] + 0x2C, 1, 4)     # Mag_556_3
        self.weapons, self.gear = bytes(range(120)), bytes(range(100, 136))
        m.write(self.loadout + 0x100, self.weapons)
        m.write(self.loadout + 0x200, self.gear)
        m.put(self.loadout + 0x240, -1)
        self.calls = []
        game = SimpleNamespace(
            proc=m, port=1, _mark_dirty=lambda obj: None,
            layout=SimpleNamespace(off=lambda c, p: self.OFFSETS.get(p), mask=lambda c, p: 1),
            objects=SimpleNamespace(names=SimpleNamespace(find=lambda names: {n: n for n in names}),
                                    name=lambda obj: self.names.get(m.i32(obj + 0x2C), "")),
            engine=SimpleNamespace(call_event=self.call))
        self.runtime = MutatorRuntime(game)
        self.runtime._unlock_info = self.unlocks
        for i in range(5):
            self.depot(i, i)

    def depot(self, slot, preset):
        name, item, cost = self.DEPOTS[preset]
        at = self.loadout + 0x300 + slot * DEPOT_SIZE
        self.mem.put(at, item)
        self.mem.text(at + 8, name)
        self.mem.text(at + 0x50, name + "_Wpn")
        self.mem.put(at + 0xC8, cost)

    def call(self, target, function, params):
        self.calls.append(function)
        if function == "SetupDepotItemAtIndex":
            self.depot(*struct.unpack("<ii", params))
        elif function == "SelectAvatarIndex":
            self.mem.write(self.loadout + 0x240, params)
        elif function == "ChangeLoadoutIndex":      # the game builds the next spawn's secondary from the slots
            self.mem.write(self.loadout + 0x250, bytes(0x2C))
        elif function == "GetDepotPresetClasses":
            weapon, grip = self.mem.new(0x40), self.mem.new(0x40)
            self.names[2], self.names[3] = self.mem.fstring(self.unlocks_at(params)), "Grip"
            self.mem.put(weapon + 0x2C, 2)
            self.mem.put(grip + 0x2C, 3)
            return params[:DEPOT_SIZE] + struct.pack("<5IB3x2I", weapon, 0, 0, 0, 0, 255, grip, 0)

    def unlocks_at(self, params):
        """Where the weapon name of the preset in `params` is."""
        at = self.mem.new(12)
        self.mem.write(at, params[0x50:0x5C])
        return at

    def apply(self, **mutators):
        self.calls.clear()
        return self.runtime._players(clean(mutators), self.gri)

    def now(self):
        m, at = self.mem, self.loadout
        shop = [(m.fstring(p + 8), m.i32(p + 0xC8), bool(m.fstring(p + 0x50)))
                for p in range(at + 0x300, at + 0x300 + 5 * DEPOT_SIZE, DEPOT_SIZE)]
        return m.read(at + 0x100, SLOT_SIZE * 5), m.read(at + 0x200, GEAR_SIZE), shop

    def test_weapon_gets_its_default_parts_and_leaves_the_other_one(self):
        before = self.now()
        self.assertEqual(self.apply(primary=40003), ["primary"])
        weapons = self.now()[0]
        for slot in range(0, 120, SLOT_SIZE):
            self.assertEqual(weapons[slot:slot + 9], bytes([255, 1, 1, 2, 1, 0, 0, 255, 0]))
            self.assertEqual(weapons[slot + 9:slot + 24], self.weapons[slot + 9:slot + 24])
        self.apply(primary=40003)
        self.assertEqual(self.calls, [])
        self.apply()
        self.assertEqual(self.now(), before)
        self.assertTrue(self.runtime.idle)

    def test_depot_weapon_as_secondary(self):
        def weapon():
            return self.names.get(self.mem.i32(self.mem.u32(self.loadout + 0x254) + 0x2C)) \
                if self.mem.u32(self.loadout + 0x254) else None
        self.assertEqual(self.apply(secondary=20012), ["secondary"])
        self.assertEqual(weapon(), "WpnPreset_KTN_0_Wpn")
        self.assertEqual(self.now()[0], self.weapons)       # the slots stay the player's own
        self.apply(secondary=20012)
        self.assertEqual(self.calls, [])                    # a numbered class name is still recognised
        self.mem.write(self.loadout + 0x250, bytes(0x2C))   # the player picks another loadout
        self.apply(secondary=20012)
        self.assertEqual(weapon(), "WpnPreset_KTN_0_Wpn")
        self.apply()
        self.assertEqual(self.calls, ["ChangeLoadoutIndex"])
        self.assertIsNone(weapon())
        self.assertTrue(self.runtime.idle)
        self.apply(secondary=20050)                         # a DLC this server lacks
        self.assertIsNone(weapon())

    def test_a_weapon_this_server_lacks_changes_nothing(self):
        self.apply(primary=40024)
        self.assertEqual(self.now()[0], self.weapons)

    def test_one_gear_slot_leaves_the_others(self):
        before = self.now()
        self.apply(gear={"attachments": [0, 12001, -1]})
        self.assertEqual(self.now()[1][8:12], bytes([self.gear[8], 1, 255, self.gear[11]]))
        # A changed choice gives back what it no longer forces.
        self.apply(gear={"helmet": 30301})
        self.assertEqual(self.now()[1][8:12], self.gear[8:12])
        self.assertEqual(self.now()[1][3], 1)
        self.apply()
        self.assertEqual(self.now(), before)

    def test_depots(self):
        before = self.now()
        self.apply(depots=[20012, -1])
        shop = self.now()[2]
        self.assertEqual(shop[0], ("WpnPreset_KTN_0", 350, True))
        self.assertEqual(shop[1], ("Ammo", BLOCKED_COST, False))
        self.assertEqual(shop[2:], before[2][2:])
        self.apply(depots=[20012, -1])
        self.assertEqual(self.calls, [])
        self.depot(1, 2)                         # the player saves another depot in the armory
        self.apply(depots=[20012, -1])
        self.assertEqual(self.now()[2][1], ("WpnPreset_FLA_0", BLOCKED_COST, False))
        self.apply(depots=[-1])
        self.assertEqual(self.now()[2][:2], [("Health", BLOCKED_COST, False), ("WpnPreset_FLA_0", 350, True)])
        self.apply()
        self.assertEqual(self.now()[2][0], before[2][0])
        self.assertTrue(self.runtime.idle)


class LiveEditTests(RuntimeBase):
    async def test_edit_is_hot_saved_and_kept_when_a_row_omits_it(self):
        slot = await self.sup.start(self.spec("A", persistent=True))
        game = slot.game
        res = await self.sup.configure_server(slot.key, {"mutators": {"infinite_sprint": True, "loadout": CODE}})
        self.assertFalse(res["restarted"])
        self.assertIs(slot.game, game)
        self.assertEqual(self.sup.describe()[0]["mutators"], {"infinite_sprint": True, "loadout": CODE})
        self.assertEqual(config_mod.load(self.cfg.path).servers[0].mutators, {"infinite_sprint": True, "loadout": CODE})
        row = {"name": "A", "map": slot.spec.map, "mode": slot.spec.mode, "maps": slot.spec.maps, "modes": slot.spec.modes,
               "max_players": slot.spec.max_players}
        await self.sup.save_server("A", row)
        self.assertEqual(slot.spec.mutators, {"infinite_sprint": True, "loadout": CODE})
        await self.sup.save_server("A", {**row, "mutators": {}})
        self.assertEqual(slot.spec.mutators, {})
        self.assertFalse(game.stopped)


if __name__ == "__main__":
    unittest.main()
