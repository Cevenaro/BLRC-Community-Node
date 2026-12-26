"""Dedicated only. BLR_BOTS_TEST_DEPOT points at a scratch build-client depot, never a player install."""
import os
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(sys.platform == "win32", "Win32 node runtime")
class BotRuntimeTests(unittest.TestCase):
    def setUp(self):
        settings = patch("blr_node.game.process.GameProcess._poll_bot_settings")  # writes a file next to the layout
        settings.start()
        self.addCleanup(settings.stop)

    def game(self, preset):
        from blr_node.game.process import GameProcess
        game = GameProcess(Path("BLR.exe"), 29873, "FoxEntry", "", 30, Path("layout.json"),
                           bot_difficulty=preset)
        game.engine = Mock()
        return game

    def test_opt_out_and_stock_do_not_load_native_job(self):
        with patch("blr_node.game.better_bots.BetterBots") as runtime:
            self.assertEqual(self.game(None).set_bot_difficulty("hard"), "stock")
            self.assertEqual(self.game("stock").set_bot_difficulty("stock"), "stock")
            runtime.assert_not_called()

    def test_separate_instances_and_stock_reenable(self):
        first, second = self.game("stock"), self.game("normal")
        with patch("blr_node.game.better_bots.BetterBots") as factory:
            with self.assertLogs("blr_node", level="WARNING"):
                self.assertEqual(first.set_bot_difficulty("not-a-preset"), "stock")
            factory.assert_not_called()
            for game, preset in ((first, "hard"), (second, "normal")):
                instance = Mock()
                instance.set_difficulty.side_effect = lambda value: value
                factory.return_value = instance
                self.assertEqual(game.set_bot_difficulty(preset.title()), preset)
            self.assertEqual(first.set_bot_difficulty("stock"), "stock")
            self.assertEqual(first.set_bot_difficulty("veteran"), "veteran")
            self.assertEqual(second.active_bot_difficulty, "normal")
            self.assertEqual(factory.call_count, 2)
            self.assertIsNot(first._bots, second._bots)
            first.cancel()
            self.assertEqual(first.set_bot_difficulty("easy"), "veteran")

    def test_failure_does_not_claim_requested_difficulty(self):
        game = self.game("hard")
        with patch("blr_node.game.better_bots.BetterBots", side_effect=OSError("missing job")), \
                self.assertLogs("blr_node", level="WARNING") as logs:
            self.assertEqual(game.set_bot_difficulty("hard"), "stock")
        self.assertIn("missing job", logs.output[0])
        game._bots = Mock()
        game._bots.set_difficulty.side_effect = ["normal", TimeoutError("no ack")]
        self.assertEqual(game.set_bot_difficulty("normal"), "normal")
        with self.assertLogs("blr_node", level="WARNING"):
            self.assertEqual(game.set_bot_difficulty("hard"), "normal")

    def test_incompatible_binary_and_invalid_native_ack(self):
        from blr_node.game.better_bots import BetterBots
        engine = Mock(base=0x50000000, bot_slot=True)
        with patch("blr_node.clientpack.sha256", return_value="other"), self.assertRaisesRegex(RuntimeError, "v1.40"):
            BetterBots(engine, Path("BLR.exe"))
        engine.proc.write.assert_not_called()
        from blr_node.clientpack import KNOWN_EXE_SHA256
        with (patch("blr_node.clientpack.sha256", return_value=KNOWN_EXE_SHA256),
              patch.object(BetterBots, "_unlockables", return_value=(1, {}))):
            engine.proc.alloc.return_value = 4096
            component = BetterBots(engine, Path("BLR.exe"))
        from contextlib import nullcontext
        engine.proc.strict_reads.return_value = nullcontext()
        engine.proc.read.return_value = struct.pack("<4I", 0x140BB001, 3, 0, 12)
        with self.assertRaisesRegex(RuntimeError, "check=12"):
            component.set_difficulty("hard")
        engine.proc.read.return_value = struct.pack("<4I", 0x140BB001, 3, 3, 0)
        self.assertEqual(component.set_difficulty("hard"), "hard")

    def test_settings_file(self):
        from blr_node.game import better_bots
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bots.toml"
            better_bots.write_default_settings(path)
            settings, default = better_bots.Settings.load(path), better_bots.Settings()
            self.assertEqual((settings.trace, settings.features, settings.tuning),
                             (default.trace, default.features, default.tuning))
            self.assertEqual([bot.enabled for bot in settings.depot_bots], [False, True])
            path.write_text("[tuning]\nhealth = 99\n[behavior]\ngrenades = false\n[log]\ndecisions = true\n")
            settings = better_bots.Settings.load(path)
            self.assertTrue(settings.trace)
            self.assertNotIn("grenades", settings.features)
            self.assertEqual(settings.tuning[list(better_bots.TUNING).index("health")], better_bots.TUNING["health"][2])
            path.write_text("[behavior]\nfly = true\n")
            with self.assertRaisesRegex(ValueError, "fly"):
                better_bots.Settings.load(path)

    def test_a_saved_depot_bot_keeps_the_rest_of_the_file(self):
        from blr_node.game import better_bots
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bots.toml"
            path.write_text("# my server\n[tuning]\nhealth = 2 # mine\n[depot_bot.mk2]\nenabled = true\n"
                            "difficulty = 'hard'\nhealth = 1.5   # next one\n\n[log]\ndecisions = false\n")
            bot = better_bots.describe_depot_bots(path)["bots"]["mk2"]
            self.assertEqual((bot["difficulty"], bot["health"], bot["follow"], bot["name"]), ("hard", 1.5, 450, "MK2.{owner}"))
            bot |= {"health": 2.25, "name": "José's #{owner}", "follow": 300, "close_range": {"reaction": 1.5, "turn": 1.0, "accuracy": 1.0}}
            bot["behavior"]["knife"] = False
            better_bots.save_depot_bot(path, "mk2", bot)
            self.assertEqual(better_bots.describe_depot_bots(path)["bots"]["mk2"], bot)
            text = path.read_text()
            self.assertTrue(text.startswith("# my server\n[tuning]\nhealth = 2 # mine\n[depot_bot.mk2]\nenabled = true\n"
                                            "difficulty = 'hard'\nhealth = 2.25  # next one\n"), text)
            self.assertIn("[log]\ndecisions = false\n", text)
            for name, values in (("mk3", {}), ("mk2", {"speed": 1}), ("mk2", {"difficulty": "stock"}), ("mk2", {"weapon": 1}), ("mk2", {"name": " "}), ("mk2", {"name": 'a"b'}), ("mk2", {"name": "x" * 32}),
                                 ("mk2", {"name": "\U0001f916"}),
                                 ("mk2", {"health": "much"}), ("mk2", {"behavior": {"fly": True}})):
                with self.assertRaises(ValueError):
                    better_bots.save_depot_bot(path, name, values)
            self.assertEqual(path.read_text(), text)
            path.write_text("[depot_bot.mk2]\nhealth = = 2\n")
            with self.assertRaisesRegex(ValueError, "bots.toml is not valid"):
                better_bots.describe_depot_bots(path)

    def test_depot_bots_have_their_own_settings(self):
        from blr_node.game import better_bots
        layout = "<2I22fi6I4x"
        default = better_bots.Settings()
        self.assertEqual([struct.unpack(layout, bot.pack())[0] for bot in default.depot_bots], [0, 0])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bots.toml"
            path.write_text("[tuning]\ndamage = 3\n[behavior]\nknife = false\n")
            self.assertEqual(better_bots.Settings.load(path).depot_bots, default.depot_bots)
            path.write_text("[depot_bot.mk2]\nenabled = true\ndifficulty = 'Veteran'\ndamage = 2\nfollow = 1\n"
                            "cp_per_kill = 50\n[depot_bot.mk2.behavior]\ngrenades = false\n")
            settings = better_bots.Settings.load(path)
            self.assertEqual((settings.features, settings.tuning, settings.depot_bots[0]),
                             (default.features, default.tuning, default.depot_bots[0]))
            mask, level, *values = struct.unpack(layout, settings.depot_bots[1].pack())
            self.assertEqual(mask, 1 << 31 | (1 << 15) - 1 & ~(1 << better_bots.FEATURES.index("grenades")))
            self.assertEqual(level, 4)
            self.assertEqual(values, [5000, 1, 2, 1, 1, 1, 1, 1, 1000, 2500] + [1] * 9 + [150, 1800, 2500, 50] + [0] * 6)
            path.write_text("[depot_bot.mk2]\nenabled = true\nweapon = 'bolt_action'\n")
            rifle = better_bots.Settings.load(path).depot_bots[1]
            self.assertEqual(struct.unpack(layout, rifle.pack({"bolt_action": 4096}, 8192))[-6:],
                             (4096, 16, 16, 8192, 6, 6))
            self.assertEqual(struct.unpack(layout, rifle.pack({"amr": 4096}))[-6:-3], (0, 0, 0), "this game has no such gun")
            for text in ("[depot_bot.mk1]\nspeed = 2", "[depot_bot.mk1]\nweapon = 'banana'", "[depot_bot.mk1]\ndifficulty = 'stock'", "[depot_bot.mk3]",
                         "[depot_bot.mk2.behavior]\nfly = true"):
                path.write_text(f"{text}\n")
                with self.assertRaises(ValueError):
                    better_bots.Settings.load(path)

    def test_tuning_by_distance(self):
        from blr_node.game import better_bots
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bots.toml"
            path.write_text("[ranges]\nclose = 900\nlong = 500\n[close_range]\nreaction = 2\nturn = 0.5\n"
                            "[depot_bot.mk2.long_range]\naccuracy = 3\n")
            settings = better_bots.Settings.load(path)
            self.assertEqual(settings.spans, (900, 1000, 2, .5, 1, 1, 1, 1, 1, 1, 1))
            self.assertEqual(settings.depot_bots[1].spans, (1000, 2500, 1, 1, 1, 1, 1, 1, 1, 1, 3))
            self.assertEqual(settings.tuning, better_bots.Settings().tuning)
            for text in ("[ranges]\nfar = 1", "[mid_range]\nspeed = 1", "[depot_bot.mk1.close_range]\nfly = 1"):
                path.write_text(f"{text}\n")
                with self.assertRaises(ValueError):
                    better_bots.Settings.load(path)

    def landing(self, code):
        """A game whose landing script is `code`, and what the patch writes to it."""
        game = self.game("hard")
        names = {1: "CleanUpSpecialMove", 0x1FD0CE80: "bUpdateSkelWhenNotRendered"}
        game.objects = Mock()
        game.objects.all.return_value = [1]
        game.objects.name.side_effect = names.get
        game.objects.class_name.return_value = "Function"
        game.objects.outer_name.return_value = "FoxSpecialMove_AIEntry"
        game.proc = Mock()
        game.proc.read.side_effect = [struct.pack("<Ii", 0x1000, len(code)), code]
        return game

    def test_landing_patch_keeps_the_skeleton_updated(self):
        prefix = bytes(20) + b"\x2d\x01" + struct.pack("<Q", 0x1FD0CE80)
        game = self.landing(prefix + b"\x28\x1c" + bytes(12))
        self.assertTrue(game._patch_bot_landing())
        game.proc.write.assert_called_once_with(0x1000 + len(prefix), b"\x27")
        game = self.landing(prefix + b"\x27\x1c" + bytes(12))
        self.assertTrue(game._patch_bot_landing())
        game.proc.write.assert_not_called()

    def test_landing_patch_refuses_unknown_bytecode(self):
        for code in (bytes(64), bytes(20) + b"\x2d\x01" + struct.pack("<Q", 0x2000) + b"\x28\x1c" + bytes(12)):
            game = self.landing(code)
            with self.assertLogs("blr_node", level="WARNING"):
                self.assertFalse(game._patch_bot_landing())
            game.proc.write.assert_not_called()

    def test_job_boundaries_and_checksum(self):
        from blr_node.game import better_bots, engine
        base = 0x30000000
        self.assertLess(len(engine.Engine._cave(base, True)), engine.NULL_DEVICE - engine.CAVE)
        self.assertLessEqual(engine.JOB_DATA + engine.DATA_CAPACITY, engine.BOT_TICK)
        job = better_bots._tick(base)
        self.assertLessEqual(len(job), engine.BOT_STATE - engine.BOT_TICK)
        self.assertNotEqual(job, better_bots._tick(base + 0x10000))
        with patch.object(better_bots._bot_bundle, "PAYLOAD_SHA256", "invalid checksum"):
            with self.assertRaisesRegex(ValueError, "checksum"):
                better_bots._tick(base)

    def test_optional_allocation_failure_leaves_stock_engine(self):
        from blr_node.game import engine
        proc = Mock()
        proc.read.return_value = engine.TICK_SITE_ORIGINAL
        proc.alloc.side_effect = [OSError("no optional memory"), 0x20000000]
        game = engine.Engine(proc)
        with self.assertLogs("blr_node", level="WARNING"):
            game.install_hook(30, bots=True)
        self.assertFalse(game.bot_slot)
        proc.write.assert_any_call(game.base + engine.CAVE, game._cave(game.base))


@unittest.skipUnless(sys.platform == "win32" and os.getenv("BLR_BOTS_TEST_DEPOT"), "requires scratch Win32 depot")
class LocalMatch(unittest.TestCase):
    def test_match(self):
        from blr_node.catalog import launch_url
        from blr_node.config import ServerSpec
        from blr_node.game.process import GameProcess

        root = Path(os.environ["BLR_BOTS_TEST_DEPOT"]).resolve()
        exe = root / "Binaries/Win32/BLR.exe"
        self.assertFalse((exe.parent / "dinput8.dll").exists(), "use a dedicated depot without a player proxy")
        mode = os.getenv("BLR_BOTS_MODE", "TDM")
        level = {"PL": "Nuken", "OS": "Centre"}.get(mode, "Metro")
        preset = os.getenv("BLR_BOTS_PRESET", "stock")
        count = 0 if mode == "OS" else int(os.getenv("BLR_BOTS_COUNT", "8"))
        spec = ServerSpec(name="local bots", map=level, mode=mode, bots=count)
        game = GameProcess(exe, {"TDM": 29873, "CP": 29874, "PL": 29875, "OS": 29876}[mode],
                           launch_url(spec), "-unattended", 30, root / f"layout-{mode}.json",
                           login_host="127.0.0.1", bot_difficulty=preset)
        self.addCleanup(game.stop)
        game.boot()
        self.assertEqual(game.active_bot_difficulty, preset)
        print(game.steer_rotation(level, level, None, 0))
        flow = game._game_flow()
        self.assertEqual(game.objects.class_name(flow), "FoxIntermission")
        p = game.proc
        p.write(flow + 0x3c, struct.pack("<i", 0))
        p.write(flow + 0x60, struct.pack("<f", 1.0))
        p.write(flow + 0x48, struct.pack("<f", 2.0))
        start = time.monotonic()
        cpu = p.cpu_seconds()
        ticks = game.engine.ticks()
        positions = {}
        moved = False
        started = False
        wave_size = 0
        path_probe = False
        sides = {}
        swap = mode == "PL" and os.getenv("BLR_BOTS_SWAP") == "1"
        for i in range(int(os.getenv("BLR_BOTS_SECONDS", "36"))):
            time.sleep(1)
            self.assertTrue(game.alive(), game.exit_code())
            s = game.snapshot()
            self.assertFalse(s.occupied)
            if s.game_status == 3 and not started:
                # Without a human deployment there is no first-spawn event to start the clock.
                if mode == "OS":
                    self.assertEqual(s.game, "FoxGameMP_OS")
                    p.write(s.game_addr + 0x7d4, struct.pack("<i", 1))  # scratch wave countdown
                game.engine.call_on_game(game.objects.names.find({"StartMatchTimer"})["StartMatchTimer"],
                                         game.layout.off("WorldInfo", "Game"))
                started = True
            if mode == "OS" and s.game == "FoxGameMP_OS":
                wave_size = max(wave_size, p.i32(s.game_addr + 0x730))  # RemainingWaveEnemies.Num
            if i >= 8 and mode == "TDM" and game._bots and os.getenv("BLR_BOTS_PATH_PROBE") == "1" and not path_probe:
                # Deliberately cross the stock path-error threshold on one test
                # bot while it's away from combat. It must keep its same pawn.
                bot = next((b for b in s.players if b.bot and p.u32(b.controller + 0x1cc)
                            and not p.u32(b.controller + 0x400)), None)
                if bot is None:
                    continue
                c = bot.controller
                self.assertEqual(game.objects.class_name(c), "FoxAIControllerInterface_Idler")
                self.assertGreater(p.f32(c + 0x488), 1.e29)
                pawn = p.u32(c + 0x1cc)
                p.write(c + 0x480, struct.pack("<f", 1000000))
                time.sleep(.2)
                self.assertEqual(p.u32(c + 0x1cc), pawn)
                self.assertLess(p.f32(c + 0x480), 1000000)
                path_probe = True
            if swap and i == 24 and started:
                # With zero humans, TimeLimitReached ends the entire match.
                # Exercise just the game's native team swap in the scratch server.
                event = "SwapTeamsForRoundEnd"
                game.engine.call_on_game(game.objects.names.find({event})[event],
                                         game.layout.off("WorldInfo", "Game"))
            if i % 3 == 0:
                print(i, s.game, s.game_status, s.level, s.bots, s.menu_time, s.player_wait, s.ticks,
                      sum(b.kills for b in s.players))
                if game._bots:
                    print("ticks spawn eval see hit warn pressure recovery orders placed arrived escort cleanup",
                          struct.unpack("<13I", p.read(game._bots.state + 16, 52)))
                    print("left right pair reversed hold early burst rated offmesh error defend shots pressureShots aim",
                          struct.unpack("<14I", p.read(game._bots.state + 68, 56)))
                if mode == "CP" and started:
                    print("owners", [p.i32(x + 0x2b4) for x in p.tarray(s.game_addr + 0x71c, 32) if x])
                if mode == "PL" and started and s.game_status == 3:
                    tank = p.u32(s.game_addr + 0x730)
                    side = p.u32(s.game_addr + 0x738)
                    if tank and side:
                        team = p.i32(side + 0x1dc)
                        if i in (21, 27):
                            # The game can swap the players while retaining the team index.
                            sides[i] = {b.player_id for b in s.players if b.team == team}
                            print("attackers", sorted(sides[i]))
                        pos = struct.unpack("<3f", p.read(tank + 0x54, 12))
                        near = 0
                        for player in s.players:
                            pawn = p.u32(player.controller + 0x1cc) if player.controller else 0
                            if pawn and player.team == team:
                                xy = struct.unpack("<2f", p.read(pawn + 0x54, 8))
                                near += sum((a - b) ** 2 for a, b in zip(pos, xy)) < 1200 ** 2
                        print("escort", game.objects.class_name(tank), team, "within 1200", near)
            for b in s.players:
                if not b.bot or not b.controller:
                    continue
                c = b.controller
                pawn = p.u32(c + 0x1cc)
                if not pawn:
                    continue
                pos = struct.unpack("<3f", p.read(pawn + 0x54, 12))
                if pawn not in positions:
                    positions[pawn] = pos
                    if len(positions) == 1:
                        print(game.objects.class_name(c), game.objects.class_name(pawn), hex(p.u32(b.pri + 0x2e4)),
                              [game.objects.class_name(x) for x in p.tarray(c + 0x3c4, 64)],
                              game.objects.class_name(p.u32(c + 0x3d4)))
                elif sum((a - b) ** 2 for a, b in zip(positions[pawn], pos)) > 200 ** 2:
                    moved = True
        elapsed = time.monotonic() - start
        print("pawns", len(positions), "moved", moved, "cpu", p.cpu_seconds() - cpu, "elapsed", elapsed,
              "ticks/s", (game.engine.ticks() - ticks) / elapsed)
        if mode == "OS" or count == 0:
            if game._bots:
                self.assertEqual(p.u32(game._bots.state + 20), 0, "unexpected possession")
            if mode == "OS":
                self.assertEqual(s.game, "FoxGameMP_OS")
                print("largest Onslaught wave", wave_size)
                if not positions and not wave_size:
                    self.skipTest("no Onslaught enemies in the empty lobby")
            else:
                self.assertFalse(positions)
            return
        self.assertTrue(moved)
        if preset != "stock":
            stats = struct.unpack("<13I", p.read(game._bots.state + 16, 52))
            self.assertGreater(stats[1], 0, "no possessions recognized")
            self.assertGreater(stats[2], 0, "no decisions")
            extra = struct.unpack("<14I", p.read(game._bots.state + 68, 56))
            print("final bot counters", stats, extra)
            self.assertEqual(extra[3], 0, "warning side changed during an engagement")
            self.assertGreater(extra[7], 0, "no player starts evaluated for bots")
            if mode == "TDM" and os.getenv("BLR_BOTS_VERIFY_REACTIONS") == "1":
                self.assertGreater(extra[2], 0, "no paired warning shots")
                self.assertGreater(extra[4], 0, "no reaction holds")
                self.assertEqual(extra[5], 0, "round spent during a reaction hold")
            if mode == "TDM" and os.getenv("BLR_BOTS_PATH_PROBE") == "1":
                self.assertTrue(path_probe)
                self.assertGreater(extra[9], 0, "no recovery after path error")
            if mode == "CP":
                self.assertGreater(stats[8], 0, "no move orders")
            if mode == "PL":
                self.assertGreater(stats[11], 0, "no attackers issued escort orders")
                if swap:
                    self.assertTrue(sides.get(21) and sides.get(27))
                    self.assertTrue(sides[21].isdisjoint(sides[27]))
                    self.assertGreaterEqual(stats[12], 8, "missing per-side cleanup")
            self.assertTrue(game.end_round_to_intermission())
            for _ in range(40):
                if game.snapshot().game_status != 3:
                    break
                time.sleep(.25)
            self.assertNotEqual(game.snapshot().game_status, 3)
            if mode == "TDM" and os.getenv("BLR_BOTS_ROTATE") == "1":
                self.check_stream(game, stats, s.net_driver)
            self.assertEqual(game.set_bot_difficulty("stock"), "stock")
            self.assertEqual(p.u32(game.engine.base + 0x10), 0)
            after = struct.unpack("<13I", p.read(game._bots.state + 16, 52))
            self.assertEqual(after[1], after[12])
            self.assertEqual(game.set_bot_difficulty("easy"), "easy")
            self.assertEqual(game.set_bot_difficulty("stock"), "stock")

    def check_stream(self, game, before, driver):
        world = game.engine.gworld()
        until = time.monotonic() + 50
        intermission = False
        while time.monotonic() < until:
            time.sleep(.25)
            self.assertTrue(game.alive())
            s = game.snapshot()
            self.assertFalse(s.occupied)
            self.assertEqual(s.net_driver, driver)
            self.assertEqual(game.engine.gworld(), world)
            if s.game_status == 1 and not intermission:
                print(game.steer_rotation("OffShore", "Metro", None, 0))
                flow = game._game_flow()
                self.assertEqual(game.objects.class_name(flow), "FoxIntermission")
                game.proc.write(flow + 0x3c, struct.pack("<i", 0))
                game.proc.write(flow + 0x60, struct.pack("<f", 1.0))
                game.proc.write(flow + 0x48, struct.pack("<f", 2.0))
                intermission = True
            elif intermission and s.game_status == 3:
                print("streamed", s.map, s.level, s.game, s.bots)
                self.assertEqual(s.level.lower(), "offshore")
                game.engine.call_on_game(game.objects.names.find({"StartMatchTimer"})["StartMatchTimer"],
                                         game.layout.off("WorldInfo", "Game"))
                time.sleep(3)
                after = struct.unpack("<13I", game.proc.read(game._bots.state + 16, 52))
                print("after stream", after)
                self.assertGreater(after[1], before[1])
                self.assertGreater(after[2], before[2])
                self.assertGreaterEqual(after[12], before[1])
                self.assertTrue(game.end_round_to_intermission())
                return
        self.fail("did not stream the second map")
