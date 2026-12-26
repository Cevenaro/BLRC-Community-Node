"""Tests for verified 31-map x 13-gamemode compatibility, presets, paired queues, and legacy self-healing."""
import unittest

from blr_node.catalog import (
    MAPS,
    MODES,
    ROTATION_PRESETS,
    STOCK_PLAYLISTS,
    catalog_payload,
    compatible_maps_for_mode,
    is_compatible,
    validate_rotation,
)
from blr_node.config import ServerSpec


class MapCompatibilityTests(unittest.TestCase):
    def test_all_catalog_maps_and_modes_covered(self):
        self.assertEqual(len(MAPS), 31)
        self.assertEqual(len(MODES), 13)
        payload = catalog_payload()
        self.assertEqual(len(payload["maps"]), 31)
        self.assertEqual(len(payload["modes"]), 13)
        self.assertEqual([m.package for m in MAPS[24:]], [
            "Outpost", "Convoy", "Rig", "Crashsite", "DeathMetal", "Lockdown", "Terminus",
        ])

    def test_strict_objective_tiers(self):
        # NetWar (EOTS) only on OffShore and Containment
        eots_maps = [m.package for m in compatible_maps_for_mode("EOTS")]
        self.assertEqual(eots_maps, ["OffShore", "Containment"])
        self.assertFalse(is_compatible("Metro", "EOTS"))
        self.assertFalse(is_compatible("HeloDeck", "EOTS"))

        # Siege / Payload (PL) only on Nuken; Nuken only supports PL
        pl_maps = [m.package for m in compatible_maps_for_mode("PL")]
        self.assertEqual(pl_maps, ["Nuken"])
        self.assertFalse(is_compatible("Nuken", "TDM"))
        self.assertFalse(is_compatible("HeloDeck", "PL"))

        # Onslaught (OS) on Centre, Shelter, and the ported co-op maps
        os_maps = [m.package for m in compatible_maps_for_mode("OS")]
        self.assertEqual(os_maps, ["Centre", "Shelter", "DeathMetal", "Lockdown", "Terminus"])
        self.assertFalse(is_compatible("Centre", "DM"))
        self.assertFalse(is_compatible("Metro", "OS"))
        self.assertFalse(is_compatible("DeathMetal", "TDM"))

        # COMP_Nuken lacks COMP_Nuken_SND.upk
        self.assertTrue(is_compatible("COMP_Nuken", "CTF"))
        self.assertTrue(is_compatible("COMP_Nuken", "CP"))
        self.assertFalse(is_compatible("COMP_Nuken", "SND"))

        # Ported Maps302 sublevels
        self.assertTrue(is_compatible("Outpost", "SND"))
        self.assertFalse(is_compatible("Outpost", "TKOTH"))
        self.assertTrue(is_compatible("Convoy", "TKOTH"))
        self.assertTrue(is_compatible("Convoy", "SND"))
        self.assertTrue(is_compatible("Rig", "CTF"))
        self.assertFalse(is_compatible("Rig", "SND"))
        self.assertTrue(is_compatible("Crashsite", "TKOTH"))
        self.assertFalse(is_compatible("Crashsite", "CTF"))
        self.assertFalse(is_compatible("Crashsite", "SND"))

    def test_all_presets_pass_validation(self):
        self.assertGreaterEqual(len(ROTATION_PRESETS), 10)
        for preset in ROTATION_PRESETS:
            maps = preset["maps"]
            modes = preset.get("modes") or [preset["mode"]]
            validate_rotation(maps, modes)
        onslaught = next(p for p in ROTATION_PRESETS if p["id"] == "onslaught")
        self.assertEqual(onslaught.get("min_players"), 1)

    def test_validate_rotation_rejects_incompatible_combinations(self):
        with self.assertRaises(ValueError):
            validate_rotation(["Metro"], ["EOTS"])
        with self.assertRaises(ValueError):
            validate_rotation(["COMP_Nuken"], ["SND"])
        with self.assertRaises(ValueError):
            validate_rotation(["Centre", "HeloDeck"], ["TDM"])
        # Cross-product mismatch on unequal-length multi-mode lists
        with self.assertRaises(ValueError):
            validate_rotation(["OffShore", "Metro"], ["EOTS", "TDM", "CP"])

    def test_paired_mixed_queue_walks_in_lockstep(self):
        spec = ServerSpec.from_dict({
            "name": "Variety",
            "maps": ["OffShore", "Nuken", "Metro"],
            "modes": ["EOTS", "PL", "SND"],
            "repeat_maps": True,
            "repeat_modes": True,
        })
        validate_rotation(spec.maps, spec.modes)
        self.assertEqual((spec.map, spec.mode), ("OffShore", "EOTS"))
        self.assertEqual((spec.map_after(1), spec.mode_after(1)), ("Nuken", "PL"))
        spec.advance()
        self.assertEqual((spec.map, spec.mode), ("Nuken", "PL"))
        spec.advance()
        self.assertEqual((spec.map, spec.mode), ("Metro", "SND"))
        spec.advance()
        self.assertEqual((spec.map, spec.mode), ("OffShore", "EOTS"))

    def test_legacy_boot_spec_self_heals_incompatible_entries(self):
        spec = ServerSpec.from_dict({
            "name": "Legacy",
            "map": "Nuken",
            "mode": "TDM",
            "maps": ["Nuken", "Centre", "Metro", "HeloDeck"],
            "modes": ["TDM"],
        })
        notes = spec.heal_compatibility()
        self.assertTrue(notes)
        self.assertEqual(spec.maps, ["Metro", "HeloDeck"])
        self.assertIn(spec.map, ("Metro", "HeloDeck"))
        validate_rotation(spec.maps, spec.modes)

    def test_stock_playlists_use_real_foxplaylists_ini_names(self):
        self.assertIn("DOM", STOCK_PLAYLISTS)
        self.assertIn("KOTH", STOCK_PLAYLISTS)
        self.assertIn("Netwar", STOCK_PLAYLISTS)
        self.assertIn("Siege", STOCK_PLAYLISTS)
        self.assertNotIn("CP", STOCK_PLAYLISTS)
        self.assertNotIn("TKOTH", STOCK_PLAYLISTS)


if __name__ == "__main__":
    unittest.main()
