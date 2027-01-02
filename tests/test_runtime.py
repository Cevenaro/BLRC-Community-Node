"""Supervision of live game servers (F17) and who counts as a player (F19), against a fake game process."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node import config as config_mod  # noqa: E402
from blr_node import supervisor as supervisor_mod  # noqa: E402
from blr_node.catalog import launch_url  # noqa: E402
from blr_node.game.process import GameProcess, PlayerState, Snapshot  # noqa: E402
from blr_node.link import Link  # noqa: E402
from blr_node.panel.server import HttpError, Panel  # noqa: E402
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


class PresetGame(RunGame):
    def __init__(self, *args, bot_difficulty):
        super().__init__(*args)
        self.active_bot_difficulty = bot_difficulty
        self.changes = []

    def set_bot_difficulty(self, difficulty):
        self.changes.append(difficulty)
        self.active_bot_difficulty = difficulty
        return difficulty


class BotDifficultyTests(RuntimeBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.sup.game_factory = PresetGame
        self.cfg.remote_control = True
        self.panel = Panel(self.cfg, self.sup, None, None)
        self.link = Link(self.cfg)
        self.link.supervisor = self.sup

    async def order(self, kind, **fields):
        ws = AsyncMock()
        await self.link._order(ws, {"type": kind, "id": 1, **fields})
        return json.loads(ws.send.await_args.args[0])

    async def save(self, name, server):
        return (await self.panel._save_server({"body": json.dumps({"name": name, "server": server}).encode()}))["result"]

    async def test_config_defaults_validation_and_no_native_difficulty(self):
        self.cfg.path.write_text('[[servers]]\nname = "legacy"\n', encoding="utf-8")
        self.assertEqual(config_mod.load(self.cfg.path).servers[0].bot_difficulty, "hard")
        os = config_mod.ServerSpec(map="Centre", mode="OS", max_players=4)
        for preset in ("stock", "easy", "normal", "hard", "veteran"):
            spec = replace(os, bot_difficulty=preset)
            self.assertEqual(launch_url(spec), launch_url(os))
            self.cfg.path.write_text(f'[[servers]]\nname = "os"\nmap = "{spec.map}"\nmode = "{spec.mode}"\n'
                                     f'bots = {spec.bots}\nbot_difficulty = "{preset}"\n', encoding="utf-8")
            saved = config_mod.load(self.cfg.path).servers[0]
            self.assertEqual((saved.bot_difficulty, saved.bots), (preset, 0))
        for value in ("", "Hard", "expert", None, 0, [], False):
            with self.assertRaisesRegex(ValueError, "bot_difficulty"):
                config_mod.ServerSpec.from_dict({"bot_difficulty": value})

    async def test_depot_bot_settings_are_read_and_saved_remotely(self):
        await self.sup.start(replace(self.spec("A", True), bot_difficulty="easy"))
        path = self.cfg.data_dir / "bots.toml"
        told = await self.order("get_bots")
        self.assertFalse(path.exists())
        self.assertEqual(told["bots"], told["defaults"])
        self.assertEqual([(s["name"], s["bot_difficulty"]) for s in told["servers"]], [("A", "easy")])
        saved = await self.order("set_bots", bot="mk2", values={"health": 2.0, "cp_per_kill": 75})
        self.assertEqual((saved["bots"]["mk2"]["health"], saved["bots"]["mk2"]["cp_per_kill"]), (2.0, 75))
        self.assertEqual(saved["bots"]["mk1"], told["bots"]["mk1"])
        refused = await self.order("set_bots", bot="mk2", values={"speed": 2})
        self.assertFalse(refused["ok"])
        self.assertIn("speed", refused["error"])
        self.assertEqual((await self.order("get_bots"))["bots"], saved["bots"])
        self.cfg.remote_control = False
        self.assertFalse((await self.order("set_bots", bot="mk2", values={}))["ok"])

    async def test_remote_change_waits_for_intermission_and_isolated_per_slot(self):
        a = await self.sup.start(replace(self.spec("A", True), bots=9, max_players=24))
        b = await self.sup.start(replace(self.spec("B", True), bot_difficulty="easy"))
        first, other = a.game, b.game
        players = [pri(), replace(pri(0, 4), bot=True)]
        first.next = Snapshot(game_status=3, game_status_known=True, level="OffShore", players=players)
        await self.sup._poll(a)
        self.assertEqual([s["active_bot_difficulty"] for s in self.sup.describe()], ["hard", "easy"])
        result = await self.order("configure_server", key=a.key, spec={"bot_difficulty": "veteran"})
        self.assertFalse(result["restarted"])
        row = result["server"]
        self.assertEqual((row["bot_difficulty"], row["active_bot_difficulty"]), ("veteran", "hard"))
        self.assertEqual((row["configured_bots"], row["bots"], row["players"]), (9, 1, 1))
        self.assertEqual(config_mod.load(self.cfg.path).servers[0].bot_difficulty, "veteran")
        for status in (3, 4, 2, 3, 4):
            first.next = replace(first.next, game_status=status)
            await self.sup._poll(a)
        self.assertEqual(first.changes, [])
        first.next = Snapshot(game_status=1, game_status_known=True, players=[pri()])
        other.next = Snapshot(game_status=1, game_status_known=True)
        await self.sup._poll(a)
        await self.sup._poll(a)
        await self.sup._poll(b)
        self.assertEqual(first.changes, ["veteran"])
        self.assertEqual(other.changes, [])
        self.assertEqual([s["active_bot_difficulty"] for s in self.sup.describe()], ["veteran", "easy"])
        self.assertEqual(a.describe()["players"], 1)
        self.assertEqual((a.game, b.game), (first, other))
        self.assertFalse(any(e["type"] in ("player_left", "server_stopped") for e in self.events))

    async def test_panel_and_legacy_bulk_edits_preserve_saved_settings(self):
        a = await self.sup.start(replace(self.spec("A", True), bots=6, max_players=20, bot_difficulty="easy"))
        b = await self.sup.start(replace(self.spec("B", True), bot_difficulty="normal"))
        first = a.game
        first.next = Snapshot(game_status=1, game_status_known=True)
        await self.sup._poll(a)
        self.assertEqual(await self.save("A", {"bot_difficulty": "stock"}), "updated")
        self.assertIs(a.game, first)
        await self.sup._poll(a)
        self.assertEqual(first.changes, ["stock"])
        self.assertEqual((a.spec.bots, a.spec.max_players, b.spec.bots), (6, 20, 0))
        rows = self.panel._rotation()["servers"]
        for row in rows:
            row.pop("bot_difficulty")
        rows[0]["min_players"] = 2
        await self.save("A", rows[0])
        rows[1]["min_players"] = 3
        self.assertTrue((await self.order("set_servers", servers=rows))["ok"])
        self.assertTrue((await self.order("configure_server", key=a.key, spec={"min_players": 1}))["ok"])
        saved = config_mod.load(self.cfg.path).servers
        self.assertEqual([(s.bot_difficulty, s.bots, s.min_players) for s in saved],
                         [("stock", 6, 1), ("normal", 0, 3)])
        rows[0]["bot_difficulty"] = "veteran"
        rows[1]["bot_difficulty"] = None
        self.assertFalse((await self.order("set_servers", servers=rows))["ok"])
        with self.assertRaises(HttpError) as error:
            await self.save("B", rows[1])
        self.assertEqual(error.exception.status, 400)
        self.assertEqual(a.spec.bot_difficulty, "stock")
        self.assertEqual(config_mod.load(self.cfg.path).servers, saved)

    async def test_sparse_bulk_saves_preserve_current_rotation_playlist_and_sibling(self):
        spec = config_mod.ServerSpec.from_dict({
            "name": "A", "maps": ["Metro", "Vertigo", "OffShore"], "modes": ["TDM", "DM", "TDM"],
            "map_index": 1, "mode_index": 1, "bots": 9, "max_players": 24, "time_limit": 14,
        }, persistent=True)
        a = await self.sup.start(spec)
        b = await self.sup.start(replace(spec, name="B", bots=0, playlist="TDM_Extended", bot_difficulty="easy"))
        games = (a.game, b.game)
        # The forms were opened before this rotation advanced.
        a.spec.advance()
        expected = [replace(a.spec, bot_difficulty="veteran"), replace(b.spec)]
        result = await self.order("set_servers", servers=[{"name": "A", "bot_difficulty": "veteran"}, {"name": "B"}])
        self.assertEqual((result["updated"], result["restarted"]), (["A"], []))
        self.assertEqual(config_mod.load(self.cfg.path).servers, expected)
        expected[1].bot_difficulty = "stock"
        self.assertEqual(await self.save("B", {"bot_difficulty": "stock"}), "updated")
        self.assertEqual(config_mod.load(self.cfg.path).servers, expected)
        self.assertEqual((a.game, b.game), games)
        self.assertFalse(any(game.stopped for game in games))

    async def test_missing_component_reports_stock_without_poll_failures(self):
        slot = await self.sup.start(self.spec("A", True))
        game = slot.game
        game.active_bot_difficulty = "stock"
        game.next = Snapshot(game_status=1, game_status_known=True)
        game.set_bot_difficulty = Mock(return_value="stock")
        await self.sup.configure_server(slot.key, {"bot_difficulty": "easy"})
        await self.sup._poll(slot)
        await self.sup._poll(slot)
        game.set_bot_difficulty.assert_called_once_with("easy")
        self.assertEqual(slot.describe()["active_bot_difficulty"], "stock")
        game.set_bot_difficulty.side_effect = FileNotFoundError("missing component")
        await self.sup.configure_server(slot.key, {"bot_difficulty": "normal"})
        await self.sup._poll(slot)
        self.assertEqual((slot.failures, slot.spec.bot_difficulty), (0, "normal"))
        self.assertEqual(slot.describe()["active_bot_difficulty"], "stock")
        self.assertFalse(game.stopped)

    async def test_real_game_process_preset_switch_reports_last_acknowledged_value(self):
        # Exercise the real constructor, opt-in and setter across the supervisor boundary. Only
        # process startup, the synthetic snapshots and the game-thread acknowledgement are faked.
        self.sup.game_factory = GameProcess
        with patch.object(GameProcess, "boot"):
            slot = await self.sup.start(replace(self.spec("A", True), bot_difficulty="stock"))
        game = slot.game
        game.proc = Mock(pid=7010)
        game.proc.working_set.return_value = game.proc.cpu_seconds.return_value = 0
        game.engine = Mock()
        game.relisten = Mock(return_value=False)
        game.steer_rotation = Mock(return_value="")
        game.snapshot = Mock(return_value=Snapshot(game_status=1, game_status_known=True))
        with patch("blr_node.game.better_bots.BetterBots") as component:
            component.return_value.set_difficulty.side_effect = ["normal", TimeoutError("no acknowledgement")]
            await self.sup.configure_server(slot.key, {"bot_difficulty": "normal"})
            await self.sup._poll(slot)
            component.assert_called_once_with(game.engine, game.exe)
            self.assertEqual(slot.describe()["active_bot_difficulty"], "normal")
            await self.sup.configure_server(slot.key, {"bot_difficulty": "hard"})
            with self.assertLogs("blr_node", level="WARNING"):
                await self.sup._poll(slot)
            await self.sup._poll(slot)
            self.assertEqual(component.return_value.set_difficulty.call_count, 2)
        row = slot.describe()
        self.assertEqual((row["bot_difficulty"], row["active_bot_difficulty"]), ("hard", "normal"))
        self.assertEqual(row["poll_failures"], 0)
        self.assertIs(slot.game, game)

    async def test_bulk_change_during_boot_keeps_auto_ports_and_other_slot(self):
        self.sup.update_boot_concurrency(1)
        async with self.sup._boot_gate:
            a = await self.sup.start(self.spec("A", True), wait=False)
            b = await self.sup.start(self.spec("B", True), wait=False)
            await asyncio.sleep(0)  # Both game objects exist but neither has entered boot().
            first, other = a.game, b.game
            rows = (await self.order("get_config"))["servers"]
            rows[0]["bot_difficulty"] = "normal"
            result = await self.order("set_servers", servers=rows)
            self.assertEqual((result["updated"], result["restarted"]), (["A"], []))
        await asyncio.gather(a.task, b.task)
        self.assertEqual((a.game, b.game), (first, other))
        self.assertEqual([s.port for s in config_mod.load(self.cfg.path).servers], [0, 0])
        first.next = Snapshot(game_status=1, game_status_known=True)
        await self.sup._poll(a)
        self.assertEqual(first.changes, ["normal"])
        self.assertEqual(other.changes, [])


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

    async def test_rejoin_after_epoch_roll_reports_the_live_session(self):
        """Leave after the roll, rejoin under a new player id: one row, and it is the new session."""
        playing = dict(map="FoxEntry", game_status=3, game_status_known=True, level="OffShore")
        first = pri(1000, 3, kills=4)
        first.round_xp = 100
        await self.poll(Snapshot(**playing, players=[first]))
        await self.poll(Snapshot(map="FoxEntry", game_status=4, game_status_known=True, level="OffShore",
                                 match_over=True, winner_team=0, elapsed=100, players=[first]))
        # Still connected through the roll, so the old id is kept with zeroed stats.
        await self.poll(Snapshot(map="FoxEntry", game_status=1, game_status_known=True,
                                 players=[pri(1000, 3)]))
        # Disconnects after that roll. The old id would otherwise survive into the next report.
        await self.poll(Snapshot(map="FoxEntry", game_status=1, game_status_known=True, players=[]))
        self.assertIn(3, self.slot.players)
        self.assertIsNotNone(self.slot.players[3].left)
        live = pri(1000, 9, kills=11)
        live.round_xp, live.game_gp, live.end_xp = 4035, 120, 500
        await self.poll(Snapshot(**playing, players=[live]))
        self.assertNotIn(3, self.slot.players)
        self.assertIn(9, self.slot.players)
        self.slot.match_id = "rejoined"
        self.slot.players[9].joined = time.time() - 360
        self.slot.match_started = self.slot.players[9].joined
        ghost = pri(1000, 3, inactive=True)
        ghost.end_xp = 500
        await self.poll(Snapshot(map="FoxEntry", game_status=4, game_status_known=True, level="OffShore",
                                 match_over=True, winner_team=0, elapsed=360, players=[live, ghost]))
        report = self.of("match_end")[-1]
        self.assertEqual(len(report["players"]), 1)
        row = report["players"][0]
        self.assertEqual((row["user_id"], row["kills"], row["round_xp"], row["game_gp"], row["end_xp"]),
                         (1000, 11, 4035, 120, 500))
        self.assertGreaterEqual(row["seconds"], 300)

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
        res = await self.sup.save_server("Persist", {
            "name": "Persist", "map": "Vertigo", "mode": "TDM",
            "maps": ["Vertigo", "Metro"], "modes": ["TDM"], "min_players": 1, "max_players": 16,
        })
        self.assertEqual(res["result"], "updated")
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


class OverLimitTests(RuntimeBase):
    """More servers are set up than max_servers allows, as after the limit was lowered."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cfg.max_servers = 2
        self.cfg.port_range = (7777, 7790)
        self.cfg.servers = [replace(self.spec(name, True), maps=["OffShore"], modes=["TDM"])
                            for name in ("Waiting", "A", "B", "C")]
        self.a = await self.sup.start(self.cfg.servers[1])
        self.b = await self.sup.start(self.cfg.servers[2])
        self.panel = Panel(self.cfg, self.sup, None, None)

    async def save(self, name, /, **server):
        return (await self.panel._save_server({"body": json.dumps({"name": name, "server": server}).encode()}))["result"]

    async def refused(self, name, /, **server):
        with self.assertRaises(HttpError) as ctx:
            await self.save(name, **server)
        self.assertEqual(ctx.exception.status, 400)
        return str(ctx.exception)

    def running(self):
        return sorted(s.spec.name for s in self.sup.slots.values())

    def waiting(self):
        return [r["name"] for r in self.panel._servers()["waiting"]]

    def saved(self):
        return [s.name for s in config_mod.load(self.cfg.path).servers]

    async def test_edit_applies_live_and_the_rest_keeps_waiting(self):
        self.assertEqual(await self.save("A", min_players=1), "updated")
        self.assertEqual(self.a.spec.min_players, 1)
        self.assertEqual((self.running(), self.waiting()), (["A", "B"], ["Waiting", "C"]))
        self.assertEqual(self.saved(), ["Waiting", "A", "B", "C"])

    async def test_edit_that_restarts_keeps_its_place(self):
        self.assertEqual(await self.save("A", max_players=24), "restarted")
        self.assertEqual((self.running(), self.waiting()), (["A", "B"], ["Waiting", "C"]))
        self.assertEqual(self.sup.slots[self.a.key].spec.max_players, 24)

    async def test_rename_keeps_the_server_running(self):
        self.assertEqual(await self.save("A", name="A new"), "updated")
        self.assertFalse(self.a.game.stopped)
        self.assertEqual((self.running(), self.waiting()), (["A new", "B"], ["Waiting", "C"]))
        self.assertEqual(self.saved(), ["Waiting", "A new", "B", "C"])
        self.assertIn("already exists", await self.refused("A new", name="C"))
        self.assertIn("already exists", await self.refused("Waiting", name="B"))
        self.assertIn("does not exist", await self.refused("A", min_players=1))
        self.assertIn("needs a name", await self.refused("Waiting", name=" "))

    async def test_edit_leaves_the_rotation_of_the_others_alone(self):
        self.b.spec.maps, self.b.spec.map_index, self.b.spec.map = ["OffShore", "Metro"], 1, "Metro"
        await self.save("A", min_players=1)
        await self.save("B", min_players=1)
        self.assertEqual((self.b.spec.map, self.b.spec.map_index), ("Metro", 1))

    async def test_a_broken_server_does_not_block_the_others(self):
        self.cfg.servers[0].maps = ["NoSuchMap"]
        self.assertEqual(await self.save("A", min_players=1), "updated")
        self.assertIn("NoSuchMap", await self.refused("Waiting", min_players=1))

    async def request(self, method, path, query=""):
        return await self.panel._api({"method": method, "path": path, "query": query, "headers": {}, "body": b"", "token": ""})

    async def test_waiting_servers_are_listed_and_can_be_deleted(self):
        self.cfg.servers[3].name = "C [8X BOTS] 50%/é&+"
        self.cfg.servers[0].name = ".."
        with self.assertRaises(HttpError) as ctx:   # not signed in
            await self.request("DELETE", "/api/servers/waiting", "name=..")
        self.assertEqual(ctx.exception.status, 401)
        with patch.object(self.panel.store, "user_for", return_value={"username": "owner"}):
            self.assertEqual(self.waiting(), ["..", "C [8X BOTS] 50%/é&+"])
            await self.request("DELETE", "/api/servers/waiting", "name=C%20%5B8X%20BOTS%5D%2050%25%2F%C3%A9%26%2B")
            await self.request("DELETE", "/api/servers/waiting", "name=..")
            self.assertEqual(self.saved(), ["A", "B"])
            for name in ("A", "missing"):   # a running server is not deleted this way
                with self.assertRaises(HttpError) as ctx:
                    await self.request("DELETE", "/api/servers/waiting", f"name={name}")
                self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(self.running(), ["A", "B"])

    async def test_deleting_a_waiting_server_does_not_start_a_stopped_one(self):
        await self.sup.stop(self.b.key, "stopped from the panel")
        self.assertEqual(self.waiting(), ["Waiting", "B", "C"])
        self.panel._delete_waiting("Waiting")
        self.assertEqual((self.running(), self.waiting()), (["A"], ["B", "C"]))

    async def test_only_the_chosen_server_starts(self):
        self.assertEqual(await self.save("C", max_players=20), "waiting")
        await self.sup.stop(self.b.key, "stopped from the panel")
        self.assertEqual(await self.save("C"), "started")
        self.assertEqual((self.running(), self.waiting()), (["A", "C"], ["Waiting", "B"]))
        self.assertEqual(self.sup.slots["7778"].spec.max_players, 20)

    async def test_bot_difficulty_can_be_saved_while_another_server_is_stopped(self):
        await self.sup.stop(self.b.key)
        self.assertEqual(await self.save("A", bot_difficulty="easy"), "updated")
        self.assertEqual((self.a.spec.bot_difficulty, self.running()), ("easy", ["A"]))

    async def test_a_server_can_be_added_only_below_the_limit(self):
        self.assertIn("at most 2 servers", await self.refused("", name="New"))
        self.assertEqual(len(self.cfg.servers), 4)
        self.cfg.max_servers = 5
        self.assertEqual(await self.save("", name="New", map="Metro", mode="TDM"), "started")
        self.assertEqual(self.running(), ["A", "B", "New"])
        self.assertEqual(self.saved()[-1], "New")

    async def test_a_waiting_server_whose_port_was_taken_gets_another(self):
        self.cfg.servers[0].port = self.a.port
        self.cfg.max_servers = 3
        self.assertEqual(await self.save("A", min_players=1), "updated")
        self.assertEqual(self.cfg.servers[0].name, "Waiting")   # its settings were not replaced by those of A
        self.assertEqual(await self.save("Waiting"), "started")
        self.assertEqual(self.sup.slots["7779"].spec.name, "Waiting")
        self.assertIn("in use", await self.refused("A", port=self.b.port))
        self.assertEqual(await self.save("A", port=7785), "restarted")
        self.assertEqual(sorted(self.sup.slots), ["7778", "7779", "7785"])

    async def test_restart_works_while_more_run_than_allowed(self):
        self.cfg.max_servers = 1
        slot = await self.sup.restart(self.a.key)
        self.assertEqual((slot.state, self.running()), ("running", ["A", "B"]))
        self.assertEqual(await self.save("B", max_players=24), "restarted")
        self.assertEqual(self.running(), ["A", "B"])

    def slow_stop(self, slot):
        """The process of `slot` ends only when the returned event is set."""
        gate, stop = threading.Event(), slot.game.stop
        self.addCleanup(gate.set)
        slot.game.stop = lambda: (gate.wait(10), stop())
        return gate

    async def test_edit_during_a_restart_is_used_and_kept(self):
        gate = self.slow_stop(self.a)
        restart = asyncio.create_task(self.sup.restart(self.a.key))
        await asyncio.sleep(0.05)
        self.assertEqual(self.waiting(), ["Waiting", "C"])      # A keeps its place
        self.assertEqual(await self.save("A", max_players=24, name="A new"), "restarted")
        gate.set()
        slot = await restart
        self.assertEqual((slot.spec.name, slot.spec.max_players, slot.port), ("A new", 24, self.a.port))
        self.assertEqual((self.running(), self.saved()), (["A new", "B"], ["Waiting", "A new", "B", "C"]))

    async def test_delete_or_stop_during_a_restart_wins(self):
        for slot, forget in ((self.a, True), (self.b, False)):
            gate = self.slow_stop(slot)
            restart = asyncio.create_task(self.sup.restart(slot.key))
            await asyncio.sleep(0.05)
            stop = asyncio.create_task(self.sup.stop(slot.key, forget=forget))
            await asyncio.sleep(0.05)
            gate.set()
            self.assertTrue(await stop)
            with self.assertRaises(ValueError):
                await restart
        self.assertEqual((self.running(), self.saved()), ([], ["Waiting", "B", "C"]))

    async def test_a_deleted_server_cannot_be_restarted_or_edited_while_it_stops(self):
        gate = self.slow_stop(self.a)
        stop = asyncio.create_task(self.sup.stop(self.a.key, forget=True))
        await asyncio.sleep(0.05)
        with self.assertRaises(ValueError):
            await self.sup.restart(self.a.key)
        await self.refused("A", min_players=1)
        self.assertTrue(await self.sup.stop(self.b.key, hold=True))
        held = asyncio.create_task(self.sup.stop(self.a.key, hold=True))    # as an order for all servers does
        gate.set()
        await asyncio.gather(stop, held)
        self.assertEqual(self.running(), ["B"])
        self.assertEqual((await self.sup.bring_back(self.b)).state, "running")

    async def test_a_restart_survives_its_caller(self):
        gate = self.slow_stop(self.a)
        restart = asyncio.create_task(self.sup.restart(self.a.key))
        await asyncio.sleep(0.05)
        restart.cancel()
        await asyncio.gather(restart, return_exceptions=True)
        gate.set()
        await asyncio.sleep(0.2)
        self.assertIsNot(self.sup.slots[self.a.key], self.a)
        self.assertEqual(self.running(), ["A", "B"])

    async def test_dlc_order_brings_all_servers_back_except_a_deleted_one(self):
        link = Link(self.cfg)
        link.supervisor = self.sup
        self.cfg.max_servers = 1    # lowered while both run
        during = []

        def swap():
            during.append((self.running(), self.waiting(), [s.game.stopped for s in (self.a, self.b)]))
            asyncio.run_coroutine_threadsafe(self.sup.stop(self.a.key, forget=True), loop).result(5)
            return {}
        loop = asyncio.get_running_loop()
        res = await link._execute_dlc_order("apply", "Maps302", "now", swap)
        self.assertEqual(during, [(["A", "B"], ["Waiting", "C"], [True, True])])
        self.assertEqual(res["restarted_servers"], [self.b.key])
        self.assertEqual((self.running(), self.saved()), (["B"], ["Waiting", "B", "C"]))

    async def test_a_restart_waits_for_a_dlc_order_and_both_report_the_same_server(self):
        link = Link(self.cfg)
        link.supervisor = self.sup
        gate = self.slow_stop(self.a)
        restart = asyncio.create_task(self.sup.restart(self.a.key))
        await asyncio.sleep(0.05)
        alive = []

        def swap():
            time.sleep(0.1)
            alive.extend(s.game.pid for s in self.sup.slots.values() if s.game and not s.game.stopped)
            return {}
        order = asyncio.create_task(link._execute_dlc_order("apply", "Maps302", "now", swap))
        await asyncio.sleep(0.05)
        gate.set()
        res = await order
        self.assertEqual(alive, [])
        self.assertEqual(sorted(res["restarted_servers"]), ["7777", "7778"])
        self.assertIs(await restart, self.sup.slots["7777"])
        self.assertEqual(self.running(), ["A", "B"])

    async def test_a_deleted_server_that_will_not_end_does_not_come_back(self):
        stop, self.a.game.stop = self.a.game.stop, Mock(side_effect=OSError("still running"))
        with patch.object(supervisor_mod.asyncio, "sleep", AsyncMock()), self.assertRaises(OSError):
            await self.sup.stop(self.a.key, forget=True)
        self.assertEqual(self.a.state, "stuck")
        self.cfg.max_servers = 4
        self.assertEqual(await self.save("", name="A", map="Metro", mode="TDM"), "started")
        await asyncio.sleep(0.1)
        self.assertEqual(await self.save("A", min_players=1), "updated")
        self.assertEqual([(s.map, s.min_players) for s in self.cfg.servers if s.name == "A"], [("Metro", 1)])
        self.a.game.stop = stop
        link = Link(self.cfg)
        link.supervisor = self.sup
        await link._execute_dlc_order("apply", "Maps302", "now", dict)
        self.assertEqual(self.running(), ["A", "B"])
        self.assertEqual(next(s.spec.map for s in self.sup.slots.values() if s.spec.name == "A"), "Metro")
        self.assertEqual(sorted(self.saved()), ["A", "B", "C", "Waiting"])

    async def test_a_port_a_server_is_moving_to_is_taken(self):
        gate = self.slow_stop(self.a)
        move = asyncio.create_task(self.save("A", port=7785))
        await asyncio.sleep(0.05)
        self.assertIn("in use", await self.refused("B", port=7785))
        self.cfg.max_servers = 5
        self.assertIn("in use", await self.refused("", name="New", port=7785))
        self.assertEqual(len(self.cfg.servers), 4)
        remote = asyncio.create_task(self.sup.configure_server(self.a.key, {"min_players": 1}))
        await asyncio.sleep(0.05)
        gate.set()
        self.assertEqual(await move, "restarted")
        await remote
        slot = self.sup.slots["7785"]
        self.assertEqual((slot.spec.name, slot.spec.min_players, slot.spec.port), ("A", 1, 7785))

    async def test_a_port_can_be_fixed_and_made_automatic_again(self):
        for port in (7777, 0):
            self.assertEqual(await self.save("A", port=port), "updated")
            self.assertEqual(config_mod.load(self.cfg.path).servers[1].port, port)
            self.assertIn("7777", self.sup.slots)
            self.assertFalse(self.a.game.stopped)
        self.assertEqual(await self.save("A", port=0), "unchanged")
        self.assertEqual(await self.save("A", max_players=24), "restarted")
        self.assertEqual(self.sup.slots["7777"].spec.max_players, 24)

    async def test_node_start_does_not_start_a_server_twice(self):
        await self.sup.stop(self.b.key)
        self.sup._stopping = True       # run() then only starts the saved servers
        with patch.object(self.sup, "start", AsyncMock()) as start:
            await self.sup.run()
        self.assertEqual([c.args[0].name for c in start.await_args_list], ["Waiting", "B", "C"])

    async def test_a_dlc_order_does_not_wait_for_a_server_that_cannot_boot(self):
        link = Link(self.cfg)
        link.supervisor = self.sup
        gate = self.slow_stop(self.a)
        restart = asyncio.create_task(self.sup.restart(self.a.key))
        await asyncio.sleep(0.05)
        with patch.object(RunGame, "boot", lambda game, timeout: 1 / 0 if game.port == 7777 else None):
            order = asyncio.create_task(link._execute_dlc_order("apply", "Maps302", "now", dict))
            await asyncio.sleep(0.05)
            gate.set()
            await asyncio.wait_for(order, 2)
            await asyncio.sleep(0.1)
        self.assertEqual([self.sup.slots[k].state for k in ("7777", "7778")], ["restarting", "running"])
        await self.sup.stop("7777")
        with self.assertRaises(ValueError):
            await restart

    async def test_a_dlc_order_in_the_middle_of_a_restart_leaves_nothing_behind(self):
        link = Link(self.cfg)
        link.supervisor = self.sup
        for steps in range(8):
            slot = self.sup.slots["7777"]
            restart = asyncio.create_task(self.sup.restart("7777"))
            while not (slot.stopper and slot.stopper.done()):
                await asyncio.sleep(0)
            for _ in range(steps):
                await asyncio.sleep(0)
            res = await link._execute_dlc_order("apply", "Maps302", "now", dict)
            self.assertEqual(sorted(res["restarted_servers"]), ["7777", "7778"], steps)
            await asyncio.gather(restart, return_exceptions=True)
            await asyncio.sleep(0.05)
            self.assertEqual([s.state for s in self.sup.slots.values()], ["running"] * 2, steps)

    async def test_no_server_starts_while_dlc_files_are_replaced(self):
        link = Link(self.cfg)
        link.supervisor = self.sup
        for slot in (self.a, self.b):
            await self.sup.stop(slot.key)
        loop, states = asyncio.get_running_loop(), []

        def swap():
            asyncio.run_coroutine_threadsafe(self.sup.save_server("A", {}), loop).result(5)
            time.sleep(0.1)
            states.extend(s.state for s in self.sup.slots.values())
            return {}
        await link._execute_dlc_order("apply", "Maps302", "now", swap)
        await asyncio.sleep(0.1)
        self.assertEqual((states, [s.state for s in self.sup.slots.values()]), (["starting"], ["running"]))

    async def test_remote_list_edit_can_rename_a_server_with_an_automatic_port(self):
        link = Link(self.cfg)
        link.supervisor, self.cfg.remote_control = self.sup, True
        ws = AsyncMock()
        rows = [{"name": s.name, "port": s.port} for s in self.cfg.servers]
        rows[1]["name"] = "A new"
        await link._order(ws, {"type": "set_servers", "id": 1, "servers": rows})
        self.assertTrue(json.loads(ws.send.await_args.args[0])["ok"])
        self.assertEqual((self.running(), self.saved()), (["A new", "B"], ["Waiting", "A new", "B", "C"]))

    async def test_the_handles_of_a_game_that_exited_are_closed(self):
        old = self.a.game
        old.stopped = True   # the process ended by itself
        with patch.object(self.sup, "_backoff", AsyncMock()):
            await self.sup._poll(self.a)
        self.assertTrue(old.cancelled.is_set())   # stop() was called
        await asyncio.sleep(0.05)
        self.assertEqual(self.a.state, "running")
        self.assertIsNot(self.a.game, old)

    async def test_remote_list_edit_does_not_mix_up_servers_with_the_same_saved_port(self):
        link = Link(self.cfg)
        link.supervisor, self.cfg.remote_control = self.sup, True
        self.cfg.servers[0].port = self.a.port
        ws = AsyncMock()
        rows = [{"name": s.name, "port": s.port} for s in self.cfg.servers]
        rows[1]["min_players"] = 1
        await link._order(ws, {"type": "set_servers", "id": 1, "servers": rows})
        self.assertTrue(json.loads(ws.send.await_args.args[0])["ok"])
        self.assertEqual((self.a.spec.name, self.a.spec.min_players), ("A", 1))
        self.assertEqual(self.saved(), ["Waiting", "A", "B", "C"])


if __name__ == "__main__":
    unittest.main()
