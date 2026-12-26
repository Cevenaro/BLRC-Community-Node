"""Match identity the node reports: `instance` per game process, `epoch` per match (F09)."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node import config as config_mod  # noqa: E402
from blr_node.game.process import PlayerState, Snapshot  # noqa: E402
from blr_node.supervisor import Slot, Supervisor, Tracked  # noqa: E402


def player(uid=1000, pid=3) -> PlayerState:
    return PlayerState(player_id=pid, user_id=uid, name="p", team=0, kills=2, deaths=1, assists=0, score=10,
                       bot=False, spectator=False, start_time=0)


class MatchIdentityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = config_mod.Config(path=Path(tmp.name) / "config.toml", data_dir=Path(tmp.name) / "data")
        self.events: list[dict] = []

        async def emit(message):
            self.events.append(message)
        self.sup = Supervisor(cfg, emit)
        self.slot = Slot(key="7777", spec=config_mod.ServerSpec(name="t", map="OffShore", mode="TDM"), port=7777,
                         instance="abc", state="running", match_id="issued")
        self.slot.players = {3: Tracked(player(), joined=0.0)}

    async def test_report_carries_instance_and_epoch_and_the_next_match_bumps_it(self):
        snap = Snapshot(map="OffShore", match_over=True, winner_team=0)
        await self.sup._end_match(self.slot, snapshot=snap)
        (report,) = [e for e in self.events if e["type"] == "match_end"]
        self.assertEqual((report["instance"], report["epoch"]), ("abc", 0))
        self.assertEqual(self.slot.epoch, 0)               # still the same match until the next one begins
        await self.sup._end_match(self.slot)               # next match on the same map
        self.assertEqual(self.slot.epoch, 1)
        self.assertEqual(self.slot.describe()["epoch"], 1)
        self.assertEqual(self.slot.describe()["instance"], "abc")

    async def test_aborted_match_starts_a_new_epoch_without_a_report(self):
        await self.sup._end_match(self.slot, aborted=True)
        self.assertEqual([e for e in self.events if e["type"] == "match_end"], [])
        self.assertEqual(self.slot.epoch, 1)

    async def test_heartbeat_players_name_their_player_id(self):
        (listed,) = self.slot.describe()["player_list"]
        self.assertEqual((listed["user_id"], listed["player_id"]), (1000, 3))

    async def test_report_carries_foxpri_aar_rewards_and_clamps_foxentry_wait(self):
        self.slot.match_started = 100.0  # hours ago in FoxEntry intermission
        st = player()
        st.round_xp, st.end_xp, st.bonus_xp = 8625, 500, 0
        st.game_gp, st.bonus_gp, st.on_winning_team = 180, 0, True
        self.slot.players = {3: Tracked(st, joined=100.0)}
        snap = Snapshot(map="FoxEntry", level="Safehold", match_over=True, game_status=4,
                        game_status_known=True, elapsed=600, winner_team=0)
        await self.sup._end_match(self.slot, snapshot=snap)
        (report,) = [e for e in self.events if e["type"] == "match_end"]
        self.assertEqual(report["elapsed"], 600)
        self.assertAlmostEqual(report["ended"] - report["started"], 600, delta=2)
        p0 = report["players"][0]
        self.assertEqual((p0["round_xp"], p0["end_xp"], p0["game_gp"], p0["won"]), (8625, 500, 180, True))
        self.assertEqual(p0["counters"], {"Kill": 2, "Assist": 0})
        self.assertNotIn("career", p0)

    async def test_report_carries_harvested_career_counters(self):
        st = player()
        st.career = {"headshots": 3, "roundsfired": 40, "roundshit": 18, "kills_ar_pri_gen": 7}
        self.slot.players = {3: Tracked(st, joined=0.0)}
        snap = Snapshot(map="OffShore", match_over=True, winner_team=0, elapsed=120)
        await self.sup._end_match(self.slot, snapshot=snap)
        (report,) = [e for e in self.events if e["type"] == "match_end"]
        row = report["players"][0]
        self.assertEqual(row["career"]["kills_ar_pri_gen"], 7)
        self.assertEqual((row["headshots"], row["fired"], row["hits"]), (3, 40, 18))
        self.assertEqual(row["kills"], 2)


if __name__ == "__main__":
    unittest.main()
