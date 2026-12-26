"""Career counter mapping and match_end harvest payload."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node.game import career as career_module  # noqa: E402
from blr_node.game.career import (  # noqa: E402
    career_from_groups,
    merge_career,
    weapon_career_suffix,
)


class CareerMappingTest(unittest.TestCase):
    def test_short_name_maps_to_career_swf_suffix(self):
        self.assertEqual(weapon_career_suffix("pri_rif_aut_ar"), "ar_pri_gen")
        self.assertEqual(weapon_career_suffix("pri_aut_smg"), "smg_pri_gen")
        self.assertEqual(weapon_career_suffix("sec_pis_9mm"), "9mm_sec_gen")
        self.assertEqual(weapon_career_suffix("gear_exp_gren_frag"), "frag_gear_gen")
        self.assertEqual(weapon_career_suffix("mel_com"), "com_mel_gen")
        self.assertEqual(weapon_career_suffix("tac_heal"), "heal_tac_gen")
        self.assertEqual(weapon_career_suffix("dpt_hst"), "hst_dpt_gen")
        self.assertEqual(weapon_career_suffix("pri_sni_bow"), "bow_pri_gen")
        self.assertEqual(weapon_career_suffix("shotgunpistol"), "sg_sec_gen")
        self.assertIsNone(weapon_career_suffix(""))

    def test_weapon_groups_emit_general_and_per_weapon_rows(self):
        career = career_from_groups([
            {"kind": "weapon", "statprefix": "pri_rif_aut_ar",
             "stats": {"kills": 7, "headshots": 2, "roundsfired": 40, "roundshit": 18, "assists": 1}},
            {"kind": "weapon", "statprefix": "tac_heal",
             "stats": {"timeplayed": 12}},
            {"kind": "depot", "stats": {"numdepotuses": 3, "healthbuys": 1, "slotonecp": 100, "slottwocp": 50}},
            {"kind": "gametype", "statprefix": "gt_kc",
             "stats": {"kstreak": 4, "tagscollected": 2}},
        ], {"streak": 5, "captures": 1})
        self.assertEqual(career["kills_ar_pri_gen"], 7)
        self.assertEqual(career["headshots_ar_pri_gen"], 2)
        self.assertEqual(career["roundsfired_ar_pri_gen"], 40)
        self.assertEqual(career["roundshit_ar_pri_gen"], 18)
        self.assertEqual(career["headshots"], 2)
        self.assertEqual(career["roundsfired"], 40)
        self.assertEqual(career["roundshit"], 18)
        self.assertEqual(career["timeplayed_heal_tac_gen"], 12)
        self.assertEqual(career["depotuses"], 3)
        self.assertEqual(career["healthbuys"], 1)
        self.assertEqual(career["cpspent"], 150)
        self.assertEqual(career["tagscollected"], 2)
        self.assertEqual(career["streak"], 5)
        self.assertEqual(career["captures"], 1)

    def test_tactical_kills_support_and_objective_counters(self):
        career = career_from_groups([
            {"kind": "weapon", "statprefix": "tac_heal", "stats": {"kills": 2, "killsbot": 5, "healedamount": 340}},
            {"kind": "weapon", "statprefix": "tac_syr", "stats": {"revivals": 3}},
            {"kind": "weapon", "statprefix": "tac_rep", "stats": {"repairs": 12, "destroyedequipment": 1}},
            {"kind": "weapon", "statprefix": "pri_rif_aut_ar",
             "stats": {"killsbot": 4, "damagedealt": 900, "destroyedturrets": 1, "destroyedequipment": 1}},
            {"kind": "gametype", "statprefix": "gt_snd", "stats": {"plants": 2, "def_succ": 1, "def_tries": 4}},
        ])
        self.assertEqual(career, {
            "kills_heal_tac_gen": 2, "killsbot_heal_tac_gen": 5, "killsbot_ar_pri_gen": 4, "killsbot": 9,
            "healedamount": 340, "revivals": 3, "repairs": 12, "damagedealt": 900,
            "destroyedequipment": 2, "destroyedturrets": 1, "plants": 2, "defuses": 1})

    def test_groups_past_the_first_64_are_read_and_fatalities_skipped(self):
        fatalities = list(range(1, 201))

        class Proc:
            def u32(self, _address):
                return 0x1000

            def tarray(self, _address, limit):
                groups = [*fatalities, 500]
                return groups if len(groups) <= limit else []

        class Objects:
            def class_name(self, group):
                return "FoxOnlineStatsWriteWeaponUse" if group == 500 else "FoxOnlineStatsWriteFatalityBase"

        read = []

        def properties(_proc, _layout, _objects, group):
            read.append(group)
            return {"statprefix": "tac_heal", "kills": 1}

        with mock.patch.object(career_module, "_read_properties", properties):
            kills = career_module.harvest_weapon_kills(Proc(), None, Objects(), 0x2000)
        self.assertEqual(kills, {"heal_tac_gen": 1})
        self.assertEqual(read, [500])

    def test_merge_keeps_the_larger_counter(self):
        merged = merge_career({"headshots": 1, "kills_ar_pri_gen": 3},
                              {"headshots": 4, "roundsfired": 10})
        self.assertEqual(merged, {"headshots": 4, "kills_ar_pri_gen": 3, "roundsfired": 10})


if __name__ == "__main__":
    unittest.main()
