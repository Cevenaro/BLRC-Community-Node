"""Human-victim combat tracker for Human players only missions."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node.game.combat import CombatTracker, Combatant  # noqa: E402


def _row(**fields) -> Combatant:
    base = dict(player_id=1, user_id=1001, bot=False, deaths=0, health=100, controller=0x10,
                last_hit_by=0, headshot=False, weapon_suffix="cr_pri_gen")
    base.update(fields)
    return Combatant(**base)


class CombatTrackerTest(unittest.TestCase):
    def test_human_kill_and_headshot_are_credited(self):
        tracker = CombatTracker()
        killer = _row(player_id=1, user_id=1001, controller=0x10)
        victim = _row(player_id=2, user_id=1002, controller=0x20, health=100)
        tracker.observe([killer, victim])
        tracker.observe([
            killer,
            _row(player_id=2, user_id=1002, controller=0x20, health=0, deaths=1,
                 last_hit_by=0x10, headshot=True),
        ])
        stats = tracker.for_user(1001)
        self.assertEqual(stats["kills_human"], 1)
        self.assertEqual(stats["kills_human_cr_pri_gen"], 1)
        self.assertEqual(stats["headshots_human"], 1)
        self.assertEqual(stats["headshots_human_cr_pri_gen"], 1)
        self.assertEqual(stats["hits_human"], 1)

    def test_kill_goes_to_the_weapon_the_game_credits_not_the_one_in_hand(self):
        tracker = CombatTracker()
        victim = _row(player_id=2, user_id=1002, controller=0x20)
        bot = _row(player_id=9, user_id=0, bot=True, controller=0x90)
        tracker.observe([_row(weapon_kills={"cr_pri_gen": 4}), victim, bot])
        # The rifle is back in hand when the poison finishes the victim.
        poisoned = _row(player_id=2, user_id=1002, controller=0x20, health=0, deaths=1, last_hit_by=0x10)
        tracker.observe([_row(weapon_kills={"cr_pri_gen": 4, "heal_tac_gen": 1}), poisoned, bot])
        # A bot victim uses up its own kill and is not credited.
        tracker.observe([_row(weapon_kills={"cr_pri_gen": 4, "heal_tac_gen": 1, "frag_gear_gen": 1}), poisoned,
                         _row(player_id=9, user_id=0, bot=True, controller=0x90, health=0, deaths=1, last_hit_by=0x10)])
        stats = tracker.for_user(1001)
        self.assertEqual({k: v for k, v in stats.items() if k.startswith("kills")},
                         {"kills_human": 1, "kills_human_heal_tac_gen": 1})

    def test_bot_victim_is_ignored(self):
        tracker = CombatTracker()
        killer = _row(player_id=1, user_id=1001, controller=0x10)
        bot = _row(player_id=9, user_id=0, bot=True, controller=0x90, health=100)
        tracker.observe([killer, bot])
        tracker.observe([
            killer,
            _row(player_id=9, user_id=0, bot=True, controller=0x90, health=0, deaths=1,
                 last_hit_by=0x10, headshot=True),
        ])
        self.assertEqual(tracker.for_user(1001), {})
