"""Custom playlists: one map, mode and set of mutators per match, in order or shuffled."""
import unittest
from dataclasses import asdict

from blr_node import config as config_mod
from blr_node.config import ServerSpec
from blr_node.game.process import Snapshot
from test_runtime import RuntimeBase, pri

LOW, HEAD = {"gravity": 0.5}, {"headshots_only": True}
MATCHES = {"maps": ["Metro", "HeloDeck", "Vertigo"], "modes": ["TDM", "DM", "TDM"]}


def spec(**more) -> ServerSpec:
    return ServerSpec.from_dict({"name": "A", **MATCHES, **more})


class PlaylistTests(unittest.TestCase):
    def test_every_match_plays_once_per_round_and_never_twice_in_a_row(self):
        for size in (2, 3, 7):
            for _ in range(30):
                s = ServerSpec.from_dict({"maps": ["Metro"] * size, "modes": ["TDM"], "shuffle": True})
                s.start_playlist()
                played = [s.map_index]
                for _ in range(size * 4 - 1):
                    ahead = [s._shuffled(1), s._shuffled(2)]
                    s.advance()
                    self.assertEqual(s.map_index, ahead[0])
                    played.append(s.map_index)
                    self.assertEqual(s._shuffled(1), ahead[1])      # what the intermission showed stays true
                for at in range(0, len(played), size):
                    self.assertEqual(sorted(played[at:at + size]), list(range(size)))
                self.assertTrue(all(a != b for a, b in zip(played, played[1:])))

    def test_order_survives_a_restart(self):
        s = spec(shuffle=True)
        s.advance()
        again = ServerSpec.from_dict(asdict(s))
        self.assertEqual(asdict(again), asdict(s))

    def test_without_repeat_it_stays_on_the_last_match(self):
        for shuffle in (False, True):
            s = spec(shuffle=shuffle, repeat_maps=False, repeat_modes=False)
            s.start_playlist()
            played = [s.map_index]
            for _ in range(5):
                s.advance()
                played.append(s.map_index)
            self.assertEqual(sorted(played[:3]), [0, 1, 2])
            self.assertEqual(set(played[2:]), {played[2]})
            self.assertEqual(asdict(ServerSpec.from_dict(asdict(s))), asdict(s))

    def test_mutators_of_a_match_or_of_the_lobby(self):
        s = spec(mutators=HEAD, match_mutators=[None, LOW, {}])
        self.assertEqual([s.mutators_after(i) for i in range(4)], [HEAD, LOW, {}, HEAD])
        s.advance()
        self.assertEqual((s.map, s.mode, s.mutators_after(0)), ("HeloDeck", "DM", LOW))

    def test_bad_playlists_are_refused(self):
        for bad in ({"match_mutators": [None, LOW]}, {"match_mutators": [LOW, {"gravity": 99}, None]},
                    {"match_mutators": "x"}, {"shuffle": True, "modes": ["TDM", "DM"]},
                    {"shuffle": True, "maps": ["Metro"] * 17, "modes": ["TDM"]}):
            with self.assertRaises(ValueError, msg=str(bad)):
                spec(**bad)

    def test_an_old_lobby_is_unchanged(self):
        old = {"name": "A", "map": "Metro", "mode": "TDM", "maps": ["Metro", "HeloDeck"], "modes": ["TDM"]}
        s = ServerSpec.from_dict(old)
        self.assertEqual((s.maps, s.modes, s.match_mutators, s.shuffle, s.upcoming),
                         (["Metro", "HeloDeck"], ["TDM"], [], False, []))

    def test_healing_takes_the_mutators_along(self):
        s = ServerSpec.from_dict({"maps": ["Metro", "Metro", "HeloDeck"], "modes": ["TDM", "OS", "DM"],
                                  "match_mutators": [None, HEAD, LOW], "shuffle": True, "upcoming": [1, 2]})
        self.assertTrue(s.heal_compatibility())
        self.assertEqual((s.maps, s.match_mutators), (["Metro", "HeloDeck"], [None, LOW]))
        self.assertTrue(all(i < 2 for i in s.upcoming))


class LobbyTests(RuntimeBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.slot = await self.sup.start(self.spec("A", persistent=True))
        self.game = self.slot.game

    async def see(self, status, level="", game="FoxGameMP_TDM", humans=True):
        self.game.next = Snapshot(map="FoxEntry", game_status=status, game_status_known=True, level=level, game=game,
                                  players=[pri(1000, 3)] if humans else [])
        await self.sup._poll(self.slot)

    async def play(self, level, humans=True):
        """One whole match; returns the class written for the match after it."""
        await self.see(1, humans=humans)
        self.assertEqual(self.game.steers[-1][0], level)
        await self.see(3, level, humans=humans)
        during = self.slot.mutators_now()
        await self.see(4, level, humans=humans)
        self.assertEqual(self.slot.mutators_now(), during)      # kept until the round end screen is over
        return during, self.game.steers[-1][2]

    async def configure(self, **raw):
        res = await self.sup.configure_server(self.slot.key, raw)
        self.slot = self.sup.slots[res["key"]]      # a new process when the first match needs another mode
        await self.slot.task
        self.game = self.slot.game
        return res

    async def test_mutators_change_with_the_match(self):
        await self.configure(**MATCHES, mutators=HEAD, match_mutators=[None, LOW, {}], shuffle=False)
        self.assertEqual(self.slot.mutators_now(), HEAD)
        self.assertEqual(await self.play("Metro"), (HEAD, "FoxGame.FoxGameMP_DM"))
        await self.see(1)
        self.assertEqual(self.slot.mutators_now(), LOW)
        self.assertEqual(await self.play("HeloDeck"), (LOW, "FoxGame.FoxGameMP_TDM"))
        self.assertEqual((await self.play("Vertigo"))[0], {})
        self.assertEqual((await self.play("Metro"))[0], HEAD)
        self.assertEqual(config_mod.load(self.cfg.path).servers[0].match_mutators, [None, LOW, {}])

    async def test_a_playlist_loaded_in_a_match_starts_with_its_first_one(self):
        first = self.slot.spec.map
        await self.configure(mutators=HEAD)
        await self.see(1)
        await self.see(3, first)
        res = await self.configure(**MATCHES, mutators={}, match_mutators=[LOW, None, None])
        self.assertFalse(res["restarted"])
        self.assertEqual(self.slot.mutators_now(), HEAD)
        await self.see(4, first)
        self.assertEqual(self.game.steers[-1][2], "FoxGame.FoxGameMP_TDM")
        self.assertEqual((await self.play("Metro"))[0], LOW)
        self.assertEqual((await self.play("HeloDeck"))[0], {})

    async def test_a_mode_the_game_already_loaded_is_played_before_the_new_list(self):
        first = self.slot.spec.map
        await self.play(first)
        await self.see(1)
        res = await self.configure(maps=["HeloDeck", "Metro"], modes=["DM", "TDM"], match_mutators=[LOW, HEAD])
        self.assertFalse(res["restarted"])
        self.assertEqual(self.slot.mutators_now(), {})
        self.assertEqual(await self.play(first), ({}, "FoxGame.FoxGameMP_DM"))
        self.assertEqual((await self.play("HeloDeck"))[0], LOW)
        self.assertEqual((await self.play("Metro"))[0], HEAD)

    async def test_an_empty_lobby_restarts_instead(self):
        await self.play(self.slot.spec.map, humans=False)
        await self.see(1, humans=False)
        self.assertTrue((await self.configure(maps=["HeloDeck", "Metro"], modes=["DM", "TDM"]))["restarted"])

    async def test_a_reset_match_goes_on_with_the_next_one(self):
        await self.configure(**MATCHES, match_mutators=[None, LOW, HEAD])
        await self.see(1)
        await self.see(3, "Metro")
        await self.sup.reset_match(self.slot.key)
        self.assertEqual(self.game.steers[-1][2], "FoxGame.FoxGameMP_DM")
        await self.see(3, "Metro")                              # still unloading
        self.assertEqual(self.slot.mutators_now(), {})
        self.assertEqual((await self.play("HeloDeck"))[0], LOW)
        self.assertEqual(self.slot.describe()["mutators_now"], LOW)
        self.assertEqual((await self.play("Vertigo"))[0], HEAD)

    async def test_the_position_is_kept_when_the_matches_are_the_same(self):
        await self.configure(**MATCHES, match_mutators=[None, LOW, None], shuffle=True)
        await self.play(self.slot.spec.map)
        await self.play(self.slot.coming()[0])
        at, order = self.slot.spec.map_index, list(self.slot.spec.upcoming)
        await self.configure(**MATCHES, map_index=0, upcoming=[], match_mutators=[HEAD, HEAD, HEAD], shuffle=True)
        self.assertEqual((self.slot.spec.map_index, self.slot.spec.upcoming), (at, order))
        # An older editor does not send the new settings.
        await self.sup.set_servers([{"name": "A", **MATCHES, "map": "Metro", "mode": "TDM"}])
        self.assertEqual((self.slot.spec.map_index, self.slot.spec.upcoming), (at, order))
        self.assertEqual(self.slot.spec.match_mutators, [HEAD] * 3)
        # And other matches drop them.
        await self.sup.set_servers([{"name": "A", "maps": ["Metro"], "modes": ["TDM"]}])
        self.assertEqual((self.slot.spec.match_mutators, self.slot.spec.shuffle, self.slot.spec.upcoming), ([], False, []))


if __name__ == "__main__":
    unittest.main()
