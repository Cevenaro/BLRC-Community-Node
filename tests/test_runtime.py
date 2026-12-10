"""Supervision of live game servers (F17) and who counts as a player (F19), against a fake game process."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node import config as config_mod  # noqa: E402
from blr_node import supervisor as supervisor_mod  # noqa: E402
from blr_node.game.process import PlayerState, Snapshot  # noqa: E402
from blr_node.supervisor import Slot, Supervisor, Tracked  # noqa: E402


def pri(uid=1000, pid=3, *, spectator=False, inactive=False, kills=0, team=0, name="p") -> PlayerState:
    return PlayerState(player_id=pid, user_id=uid, name=name, team=team, kills=kills, deaths=0, assists=0, score=0,
                       bot=False, spectator=spectator, start_time=0, inactive=inactive)


class RunGame:
    """A booted game server whose memory the test controls."""

    instances: list["RunGame"] = []

    def __init__(self, exe, port, url, args, tick_rate, layout, login_host=""):
        self.port, self.pid = port, 7000 + len(RunGame.instances)
        self.proc = None
        self.ticks = 0
        self.advance = True          # False: the engine is frozen (tick counter stands still)
        self.snapshots = 0
        self.fail_with: Exception | None = None
        self.block = threading.Event()   # snapshot() waits here while it is cleared
        self.block.set()
        self.next = Snapshot(map="OffShore")
        self.stopped = False
        self.menus: list[tuple] = []
        self.travels: list[str] = []
        self.resets: list[int] = []
        self.steers: list[tuple] = []
        self.round_ends: list[int] = []
        self.kicks: list[tuple] = []
        self.onslaught_ready: list[str] = []
        self.cancelled = threading.Event()
        RunGame.instances.append(self)

    def boot(self, timeout):
        return

    def cancel(self):
        self.cancelled.set()
        self.block.set()

    def stop(self):
        self.stopped = True
        self.cancelled.set()
        self.block.set()     # a hung worker thread unwinds once its process is gone

    def alive(self):
        return not self.stopped

    def exit_code(self):
        return None if not self.stopped else 1

    def relisten(self):
        return False

    def set_intermission(self, next_index, next_next, seconds):
        self.menus.append((next_index, next_next, seconds))

    def server_travel(self, url):
        self.travels.append(url)
        self.url = url

    def reset_match(self):
        self.resets.append(1)

    def steer_rotation(self, map_name, next_name, game_class, min_players):
        self.steers.append((map_name, next_name, game_class, min_players))
        return f"map={map_name} next={next_name} class={game_class} min={min_players}"

    def end_round_to_intermission(self):
        self.round_ends.append(1)
        return True

    def kick(self, player_id, reason):
        self.kicks.append((player_id, reason))
        return True

    def ensure_onslaught_ready(self):
        self.onslaught_ready.append(self.next.level)
        return True

    def read_profile(self, player_id):
        return True

    def snapshot(self):
        self.snapshots += 1
        self.block.wait(10)
        if self.fail_with:
            raise self.fail_with
        if self.advance:
            self.ticks += 5
        self.next.ticks = self.ticks
        return self.next


class RuntimeBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        RunGame.instances = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = config_mod.Config(path=Path(tmp.name) / "config.toml", data_dir=Path(tmp.name) / "data")
        cfg.blr_exe = str(Path(tmp.name) / "Live" / "Binaries" / "Win32" / "BLR.exe")
        cfg.max_servers, cfg.port_range, cfg.boot_timeout = 3, (7777, 7779), 30
        cfg.poll, cfg.watchdog_seconds, cfg.operation_deadline, cfg.max_poll_failures = 0.05, 0.4, 0.4, 3
        self.cfg = cfg
        from blr_node import crashlog as crashlog_mod
        old_docs = crashlog_mod._user_docs_logs_dir
        crashlog_mod._user_docs_logs_dir = lambda: None
        self.addCleanup(setattr, crashlog_mod, "_user_docs_logs_dir", old_docs)
        self.events: list[dict] = []
        self.emit_error: Exception | None = None

        async def emit(message):
            if self.emit_error:
                raise self.emit_error
            self.events.append(message)

        self.sup = Supervisor(cfg, emit)
        self.sup.game_factory = RunGame
        old = supervisor_mod.RESTART_DELAYS
        supervisor_mod.RESTART_DELAYS = (0.05,)
        self.addCleanup(setattr, supervisor_mod, "RESTART_DELAYS", old)
        self.addAsyncCleanup(self._shutdown)

    async def _shutdown(self):
        for game in RunGame.instances:
            game.block.set()
        await self.sup.stop_all()

    def spec(self, name="t", persistent=False):
        return config_mod.ServerSpec(name=name, map="OffShore", mode="TDM", persistent=persistent)

    async def pump(self, seconds: float, until=None):
        """Drives the supervisor the way `run()` does, every 50 ms."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            for slot in list(self.sup.slots.values()):
                self.sup._supervise(slot)
            await asyncio.sleep(0.05)
            if until and until():
                return True
        return until() if until else None


class WatchdogTests(RuntimeBase):
    async def test_one_stuck_slot_does_not_delay_the_others(self):
        a = await self.sup.start(self.spec("a"))
        b = await self.sup.start(self.spec("b"))
        game_a, game_b = a.game, b.game
        game_a.block.clear()                      # slot a: the game thread never answers
        await self.pump(0.5)
        self.assertGreaterEqual(game_b.snapshots, 5, "slot b was held up by slot a")
        self.assertEqual(game_a.snapshots, 1, "a second poll started while the first was still in flight")

    async def test_frozen_engine_is_killed_and_restarted(self):
        slot = await self.sup.start(self.spec(persistent=True))
        first = slot.game
        first.advance = False                     # alive, answering, but the tick counter stands still
        restarted = await self.pump(4.0, until=lambda: len(RunGame.instances) == 2 and slot.state == "running")
        self.assertTrue(restarted, "no restart after the engine froze")
        self.assertTrue(first.stopped)
        stopped = [e for e in self.events if e["type"] == "server_stopped"]
        self.assertTrue(stopped and stopped[0]["reason"].startswith("hung (engine ticks stopped"), stopped)
        self.assertEqual(slot.kill_reason, "")

    async def test_moving_ticks_are_never_killed(self):
        slot = await self.sup.start(self.spec())
        await self.pump(1.0)
        self.assertFalse(slot.game.stopped)

    async def test_operation_past_its_deadline_is_killed(self):
        slot = await self.sup.start(self.spec(persistent=True))
        first = slot.game
        first.block.clear()                       # a poll (or a 120 s `open`) that never returns
        await self.pump(3.0, until=lambda: first.stopped)
        self.assertTrue(first.stopped)
        await self.pump(3.0, until=lambda: len(RunGame.instances) == 2)
        self.assertEqual(len(RunGame.instances), 2, "no replacement booted")

    async def test_repeated_poll_failures_escalate(self):
        slot = await self.sup.start(self.spec(persistent=True))
        first = slot.game
        first.fail_with = RuntimeError("unreadable")
        await self.pump(3.0, until=lambda: any(e['type'] == 'server_stopped' for e in self.events))
        self.assertTrue(first.stopped)
        stopped = [e for e in self.events if e["type"] == "server_stopped"]
        self.assertTrue(stopped and "polls failed in a row" in stopped[0]["reason"], stopped)

    async def test_isolated_failure_is_not_escalated_and_recovers(self):
        slot = await self.sup.start(self.spec())
        game = slot.game
        self.cfg.max_poll_failures = 5
        game.fail_with = RuntimeError("blip")
        await self.pump(0.12)
        game.fail_with = None
        await self.pump(0.3)
        self.assertFalse(game.stopped)
        self.assertEqual(slot.failures, 0)

    async def test_stale_state_is_reported(self):
        slot = await self.sup.start(self.spec())
        self.assertFalse(slot.describe()["stale"])
        slot.failures = 1
        self.assertTrue(slot.describe()["stale"])
        slot.failures = 0
        slot.last_snapshot = time.monotonic() - 60
        info = slot.describe(stale_after=10)
        self.assertTrue(info["stale"])
        self.assertGreaterEqual(info["snapshot_age"], 59)

    async def test_onslaught_never_triggers_in_foxentry_intermission(self):
        slot = await self.sup.start(config_mod.ServerSpec(name="os", map="Centre", mode="OS"))
        game = slot.game
        game.next = Snapshot(map="FoxEntry", level="", game="FoxGameMP_OS",
                             game_status=1, game_status_known=True, players=[pri()])
        await self.sup._poll(slot)
        game.next = Snapshot(map="FoxEntry", level="", game="FoxGameMP_OS",
                             game_status=2, game_status_known=True, players=[pri()])
        await self.sup._poll(slot)
        self.assertEqual(game.onslaught_ready, [])
        self.assertEqual(game.round_ends, [])

    async def test_onslaught_gs2_fallback_runs_only_on_streamed_map(self):
        slot = await self.sup.start(config_mod.ServerSpec(name="os", map="Centre", mode="OS"))
        game = slot.game
        game.next = Snapshot(map="FoxEntry", level="Centre", game="FoxGameMP_OS",
                             game_status=2, game_status_known=True, players=[pri()])
        await self.sup._poll(slot)
        self.assertEqual(game.onslaught_ready, ["Centre"])
        game.next = Snapshot(map="FoxEntry", level="Centre", game="FoxGameMP_OS",
                             game_status=3, game_status_known=True, match_has_begun=True, players=[pri()])
        await self.sup._poll(slot)
        self.assertEqual(game.onslaught_ready, ["Centre"])
        game.next = Snapshot(map="FoxEntry", level="Centre", game="FoxGameMP_OS",
                             game_status=2, game_status_known=True, match_over=True, players=[pri()])
        await self.sup._poll(slot)
        self.assertEqual(game.onslaught_ready, ["Centre"])

    async def test_onslaught_abandoned_resets_to_intermission_after_grace_period(self):
        old_grace = supervisor_mod.OS_EMPTY_RESET_SECONDS
        supervisor_mod.OS_EMPTY_RESET_SECONDS = 0.08
        self.addCleanup(setattr, supervisor_mod, "OS_EMPTY_RESET_SECONDS", old_grace)

        slot = await self.sup.start(config_mod.ServerSpec(name="os", map="Centre", mode="OS"))
        slot.match_id = "os-match"
        game = slot.game

        # Human joins and plays on streamed Centre.
        game.next = Snapshot(map="FoxEntry", level="Centre", game="FoxGameMP_OS",
                             game_status=3, game_status_known=True, match_has_begun=True,
                             connections=1, players=[pri(1000, 3)])
        await self.sup._poll(slot)
        self.assertEqual(game.round_ends, [])

        # Human leaves early; should wait for the grace period before resetting.
        game.next = Snapshot(map="FoxEntry", level="Centre", game="FoxGameMP_OS",
                             game_status=3, game_status_known=True, match_has_begun=True,
                             connections=0, players=[])
        await self.sup._poll(slot)
        self.assertEqual(game.round_ends, [])
        self.assertGreater(slot.os_empty_since, 0.0)

        await asyncio.sleep(0.1)
        await self.sup._poll(slot)
        self.assertEqual(game.round_ends, [1])
        self.assertTrue(slot.holding_travel)
        self.assertEqual([e for e in self.events if e["type"] == "match_end"], [])

        # While DelayedBeginRoundEnd is still winding down on gs=3, do not fire a second time.
        await asyncio.sleep(0.1)
        await self.sup._poll(slot)
        self.assertEqual(game.round_ends, [1])

        # Entering gs=4 (FoxRoundEnd) clears holding_travel, then gs=1 returns to intermission.
        game.next = Snapshot(map="FoxEntry", level="Centre", game="FoxGameMP_OS",
                             game_status=4, game_status_known=True, match_over=True,
                             connections=0, players=[])
        await self.sup._poll(slot)
        self.assertFalse(slot.holding_travel)
        game.next = Snapshot(map="FoxEntry", level="", game="FoxGameMP_OS",
                             game_status=1, game_status_known=True, connections=0, players=[])
        await self.sup._poll(slot)
        self.assertFalse(slot.holding_travel)
        self.assertEqual(slot.os_empty_since, 0.0)

    async def test_onslaught_abandoned_cancels_when_connection_returns(self):
        old_grace = supervisor_mod.OS_EMPTY_RESET_SECONDS
        supervisor_mod.OS_EMPTY_RESET_SECONDS = 0.08
        self.addCleanup(setattr, supervisor_mod, "OS_EMPTY_RESET_SECONDS", old_grace)

        slot = await self.sup.start(config_mod.ServerSpec(name="os", map="Centre", mode="OS"))
        game = slot.game
        game.next = Snapshot(map="FoxEntry", level="Centre", game="FoxGameMP_OS",
                             game_status=3, game_status_known=True, match_has_begun=True,
                             connections=0, players=[])
        await self.sup._poll(slot)
        self.assertGreater(slot.os_empty_since, 0.0)

        # Client connects (still loading map so humans=[] but connections=1) before timeout.
        game.next = Snapshot(map="FoxEntry", level="Centre", game="FoxGameMP_OS",
                             game_status=3, game_status_known=True, match_has_begun=True,
                             connections=1, players=[])
        await self.sup._poll(slot)
        self.assertEqual(slot.os_empty_since, 0.0)
        self.assertEqual(game.round_ends, [])

    async def test_emit_failure_is_contained_in_the_poll(self):
        slot = await self.sup.start(self.spec())
        slot.game.next = Snapshot(map="OffShore", players=[pri()])
        self.emit_error = RuntimeError("disk full")
        self.sup._supervise(slot)
        await slot.poll_task                      # must not raise
        self.assertGreaterEqual(slot.failures, 1)
        self.assertFalse(slot.game.stopped)
        self.emit_error = None

    async def test_run_loop_survives_a_supervise_error(self):
        slot = await self.sup.start(self.spec())
        original = self.sup._supervise
        calls = []

        def broken(s):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            original(s)

        self.sup._supervise = broken
        task = asyncio.create_task(self.sup.run())
        await asyncio.sleep(0.4)
        self.assertFalse(task.done(), "run() died with the supervise error")
        self.assertGreater(len(calls), 2)
        self.sup._stopping = True
        await asyncio.wait_for(task, 2)

    async def test_stop_that_cannot_kill_keeps_the_port_and_can_be_retried(self):
        slot = await self.sup.start(self.spec())
        game = slot.game
        attempts = []

        def stubborn_stop():
            attempts.append(1)
            if len(attempts) <= 3:
                raise OSError("TerminateProcess failed (5)")
            game.stopped = True

        game.stop = stubborn_stop
        with self.assertRaises(OSError):
            await self.sup.stop(slot.key)
        self.assertIn(slot.key, self.sup.slots, "the slot (and its port) was released while the process lives")
        self.assertEqual(slot.state, "stuck")
        self.assertEqual(len(attempts), 3)
        self.assertTrue(await self.sup.stop(slot.key))     # retried and works now
        self.assertNotIn(slot.key, self.sup.slots)


class PlayerFilterTests(RuntimeBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.slot = await self.sup.start(self.spec())
        self.game = self.slot.game
        self.game.advance = True
        self.slot.match_id = "issued"

    async def poll(self, snapshot: Snapshot):
        self.game.next = snapshot
        await self.sup._poll(self.slot)

    def of(self, kind):
        return [e for e in self.events if e["type"] == kind]

    async def test_inactive_record_is_not_a_connected_player(self):
        snap = Snapshot(map="OffShore", players=[pri(1000, 3), pri(1000, 9, inactive=True, kills=4)])
        self.assertEqual([p.player_id for p in snap.humans], [3])
        self.assertEqual([p.player_id for p in snap.inactive], [9])

    async def test_departure_is_detected_although_an_inactive_record_remains(self):
        await self.poll(Snapshot(map="OffShore", players=[pri(1000, 3, kills=1)]))
        self.assertEqual(len(self.of("player_joined")), 1)
        await self.poll(Snapshot(map="OffShore", players=[pri(1000, 3, inactive=True, kills=6)]))
        self.assertEqual(len(self.of("player_left")), 1, "the inactive record kept the player 'present'")

    async def test_final_numbers_come_from_the_inactive_record(self):
        await self.poll(Snapshot(map="OffShore", players=[pri(1000, 3, kills=1)]))
        await self.poll(Snapshot(map="OffShore", players=[pri(1000, 3, inactive=True, kills=6)]))
        await self.poll(Snapshot(map="OffShore", match_over=True, winner_team=0,
                                 players=[pri(1000, 3, inactive=True, kills=6)]))
        (report,) = self.of("match_end")
        (row,) = report["players"]
        self.assertEqual((row["user_id"], row["kills"]), (1000, 6))

    async def test_spectator_only_is_connected_but_not_reported(self):
        await self.poll(Snapshot(map="OffShore", players=[pri(1000, 3, kills=2), pri(1001, 4, spectator=True)]))
        self.assertEqual(len(self.of("player_joined")), 2, "a spectator holds a slot and must be admitted/tracked")
        await self.poll(Snapshot(map="OffShore", match_over=True, winner_team=0,
                                 players=[pri(1000, 3, kills=2), pri(1001, 4, spectator=True)]))
        (report,) = self.of("match_end")
        self.assertEqual([p["user_id"] for p in report["players"]], [1000])

    async def test_spectator_who_joined_the_game_is_reported(self):
        await self.poll(Snapshot(map="OffShore", players=[pri(1001, 4, spectator=True)]))
        await self.poll(Snapshot(map="OffShore", players=[pri(1001, 4, spectator=False, kills=3)]))
        await self.poll(Snapshot(map="OffShore", match_over=True, winner_team=0,
                                 players=[pri(1001, 4, spectator=False, kills=3)]))
        (report,) = self.of("match_end")
        self.assertEqual([p["user_id"] for p in report["players"]], [1001])

    async def test_only_spectators_means_no_report(self):
        await self.poll(Snapshot(map="OffShore", players=[pri(1001, 4, spectator=True)]))
        await self.poll(Snapshot(map="OffShore", match_over=True, players=[pri(1001, 4, spectator=True)]))
        self.assertEqual(self.of("match_end"), [])

    async def test_empty_match_does_not_reload_or_travel(self):
        await self.poll(Snapshot(map="FoxEntry", players=[pri(1000, 3)]))
        done = Snapshot(map="FoxEntry", match_over=True, winner_team=0, players=[pri(1000, 3, inactive=True)])
        await self.poll(done)
        await self.poll(done)
        self.assertEqual(self.game.resets, [])
        self.assertEqual(self.game.travels, [])
        self.assertEqual(self.game.menus, [])

    async def test_a_finished_match_keeps_the_connection_and_does_not_travel(self):
        await self.poll(Snapshot(map="FoxEntry", level="OffShore", players=[pri(1000, 3)]))
        done = Snapshot(map="FoxEntry", level="OffShore", match_over=True, winner_team=0, connections=1,
                        players=[pri(1000, 3, inactive=True)])
        await self.poll(done)
        await self.poll(done)
        self.assertEqual(self.game.travels, [])
        self.assertEqual(self.game.resets, [])
        self.assertEqual(self.of("match_end")[0]["map"], "OffShore")

    async def test_a_counting_menu_timer_is_not_a_travel(self):
        await self.poll(Snapshot(map="FoxEntry", players=[pri(1000, 3)]))
        await self.poll(Snapshot(map="FoxEntry", match_over=True, menu_time=12, connections=1,
                                 players=[pri(1000, 3, inactive=True)]))
        self.assertEqual(self.game.menus, [])
        self.assertEqual(self.game.travels, [])
        self.assertEqual(self.game.resets, [])

    async def test_entry_rotation_steers_maps_and_classes_without_travel(self):
        self.slot.spec.maps = ["OffShore", "Vertigo"]
        self.slot.spec.map_index = 0
        self.slot.spec.map = "OffShore"
        self.slot.spec.modes = ["TDM", "DM"]
        self.slot.spec.mode_index = 0
        self.slot.spec.mode = "TDM"
        await self.poll(Snapshot(map="FoxEntry", game_status=1, game_status_known=True, menu_time=60,
                                 players=[pri(1000, 3)]))
        self.assertEqual(self.game.steers[-1][:3], ("OffShore", "Vertigo", None))
        await self.poll(Snapshot(map="FoxEntry", game_status=3, game_status_known=True, level="OffShore",
                                 game="FoxGameMP_TDM", players=[pri(1000, 3, kills=1)]))
        self.assertEqual(self.slot.matches_started, 1)
        self.assertEqual((self.slot.spec.map, self.slot.spec.mode), ("OffShore", "TDM"))
        await self.poll(Snapshot(map="FoxEntry", game_status=4, game_status_known=True, level="OffShore",
                                 match_over=True, players=[pri(1000, 3, kills=2)]))
        self.assertIn((None, None, "FoxGame.FoxGameMP_DM", 0), self.game.steers)
        self.assertEqual(self.game.travels, [])
        await self.poll(Snapshot(map="FoxEntry", game_status=1, game_status_known=True, menu_time=50))
        self.assertEqual(self.game.steers[-1][0], "Vertigo")
        await self.poll(Snapshot(map="FoxEntry", game_status=3, game_status_known=True, level="Vertigo",
                                 game="FoxGameMP_DM", players=[pri(1000, 3)]))
        self.assertEqual((self.slot.spec.map, self.slot.spec.mode), ("Vertigo", "DM"))
        self.assertEqual(self.game.resets, [])

    async def test_hot_steer_vs_restart_and_soft_reset_match(self):
        slot = await self.sup.start(self.spec("Persist", persistent=True))
        first = slot.game
        slot.snapshot = Snapshot(map="FoxEntry", game_status=1, game_status_known=True, menu_time=45)

        # Changing min_players + map rotation applies live without restarting BLR.exe
        res = await self.sup.set_servers([{
            "name": "Persist", "map": "Vertigo", "mode": "TDM",
            "maps": ["Vertigo", "Metro"], "modes": ["TDM"], "min_players": 1, "max_players": 16,
        }])
        self.assertEqual(res["updated"], ["Persist"])
        self.assertEqual(res["restarted"], [])
        self.assertFalse(first.stopped)
        self.assertEqual(slot.spec.min_players, 1)

        # Soft reset during an active match calls DelayedBeginRoundEnd and aborts payout without killing BLR.exe
        slot.snapshot = Snapshot(map="FoxEntry", game_status=3, game_status_known=True, level="Vertigo",
                                 players=[pri(1000, 3, kills=5)])
        slot.players[3] = Tracked(pri(1000, 3, kills=5), joined=time.time() - 30, played=True)
        slot.match_id = "paid-id"
        reset_res = await self.sup.reset_match(slot.key, hard=False)
        self.assertEqual(reset_res["mode"], "intermission")
        self.assertFalse(reset_res["restarted"])
        self.assertEqual(first.round_ends, [1])
        self.assertEqual(self.of("match_end"), [])

        # Changing max_players (a launch URL option) restarts only that slot
        cfg_res = await self.sup.configure_server(slot.key, {"max_players": 24})
        self.assertTrue(cfg_res["restarted"])
        self.assertTrue(first.stopped)
        self.assertEqual(self.sup.slots[slot.key].spec.max_players, 24)


if __name__ == "__main__":
    unittest.main()
