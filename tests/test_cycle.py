"""A persistent server walks its map list and its mode list after a match."""
import unittest

from blr_node.catalog import launch_url
from blr_node.config import ServerSpec


class CycleTests(unittest.TestCase):
    def test_lists_default_to_the_single_map_and_mode(self):
        spec = ServerSpec.from_dict({"name": "Metro", "map": "Metro", "mode": "TDM"})
        self.assertEqual(spec.maps, ["Metro"])
        self.assertEqual(spec.modes, ["TDM"])

    def test_repeat_wraps_and_a_stopped_list_stays_on_the_last_entry(self):
        spec = ServerSpec.from_dict({"map": "Metro", "mode": "TDM", "maps": ["Metro", "OffShore"],
                                     "modes": ["TDM", "KC"], "repeat_maps": True, "repeat_modes": False})
        spec.advance()
        self.assertEqual((spec.map, spec.mode), ("OffShore", "KC"))
        spec.advance()
        self.assertEqual((spec.map, spec.mode), ("Metro", "KC"))

    def test_launch_url_is_the_persistent_entry_map(self):
        spec = ServerSpec.from_dict({"map": "Vertigo", "mode": "TDM", "max_players": 8, "bots": 0,
                                     "goal_score": 10, "playlist": "TDM"})
        url = launch_url(spec)
        self.assertTrue(url.startswith("FoxEntry?Game=FoxGame.FoxGameMP_TDM?"), url)
        self.assertIn("MaxPlayers=8", url)
        self.assertIn("NumBots=0", url)
        self.assertIn("Playlist=TDM", url)
        self.assertIn("GoalScore=10", url)
        self.assertNotIn("Vertigo?", url)
