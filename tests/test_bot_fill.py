"""Bots make room for players: the change of FoxGame.CheckBotCount, run on a small model of the game."""
import random
import struct
import unittest
from types import SimpleNamespace
from unittest import mock

from blr_node.game import bot_fill
from blr_node.game.process import GameProcess
from blr_node.game.uobject import CLASS, NAME

# The game's own code around the change, with the names of one run of BLR.exe 1.40.
COUNT, SPAWN, KILL, LOBBY = 0xC19F, 0xDE8F, 0xC86B, 0xC73D
TEAMS, TEAM_SIZE, TEAM_HUMANS = 0x1487D500, 0x1489C010, 0x1489BFA0
STOCK_CHECK = bytes.fromhex(
    "1b9fc10000000000000050b089140000000000e0af8914000000001607ad0082960050b089140000000001402f6212000000001618200096"
    "920050b089140000000000e0af891400000000160120dfa5140000000016160f00c0b0891400000000fb9301402f6212000000000050b089"
    "1400000000162593930120dfa514000000000050b08914000000001600e0af89140000000016161b8fde00000000000000c0b08914000000"
    "0016060c02070c02970050b089140000000001402f62120000000016")
STOCK_LOGIN = bytes.fromhex(
    "1b9fc100000000000000d01962120000000000601962120000000016072d02829700d0196212000000002516182000979200d01962120000"
    "0000006019621200000000160120dfa5140000000016161b6bc800000000000019191900000c671200000000090000182c12000000000001"
    "00182c12000000000900804c2f12000000000001804c2f12000000000900808130120000000000018081301200000000160400000c671200"
    "000000043a800a67120000000053")
STOCK_SPECTATOR = bytes.fromhex(
    "1b9fc10000000000000080c089140000000000f0c089140000000016077e0182970080c0891400000000251618200097920080c089140000"
    "000000f0c0891400000000160120dfa5140000000016161b6bc8000000000000191919000058871400000000090000182c12000000000001"
    "00182c12000000000900804c2f12000000000001804c2f1200000000090080813012000000000001808130120000000016a501704d460e00"
    "00000016a60120d8a51400000000161b6e8e00000000000016040b53")
STOCK_TEAM_CHANGE = bytes.fromhex(
    "0f00004ecf36000000001bd7c000000000000025160f00804ecf36000000001bd7c00000000000002616070a0182971910250100d5871400"
    "000000090010c0891400000000000110c08914000000001910260100d5871400000000090010c0891400000000000110c089140000000016"
    "180d007700004ecf36000000002a1616142d00004fcf36000000001b6cd200000000000000004ecf3600000000262716070701822d00004f"
    "cf3600000000182200771900004ecf3600000000090000112a1200000000000100112a12000000002a1616191900004ecf36000000000900"
    "00112a1200000000000100112a12000000000a000000000000000000001b39800000000000001606010307ea0182971910260100d5871400"
    "000000090010c0891400000000000110c08914000000001910250100d5871400000000090010c0891400000000000110c089140000000016")
SIZES = {"CheckBotCount": 527, "Login": 578, "SwitchPlayerFromSpectateMode": 417, "CheckPendingTeamSwitches": 808}
WORLD_INFO, GAME_OFFSET, GAME = 0x8000, 4, 0x9000


class Memory:
    """A game with the classes, functions and variables that the patch looks for."""

    def __init__(self, mode="FoxGameMP_TDM"):
        self.bytes, self.names, self.kinds, self.next_free = {}, {}, {}, 0x10000
        info, fox, dm, tdm = (self.object(name, "Class") for name in ("GameInfo", "FoxGame", "FoxGameMP_DM", "FoxGameMP_TDM"))
        for cls, extends in (tdm, dm), (dm, fox), (fox, info):
            self.word(cls + bot_fill.SUPER, extends)
        self.word(GAME + CLASS, tdm if mode == "FoxGameMP_TDM" else dm)
        self.team_game = tdm
        self.word(WORLD_INFO + GAME_OFFSET, GAME)
        self.checks = []
        self.code = {}
        integer = lambda name, at: self.object(name, "IntProperty", at)
        functions = [self.object(name, "Function", index=index) for name, index in (
            ("GetForcedTeam", 0x77), ("GetNumBotsAndPlayers", COUNT), ("SpawnRandomBots", SPAWN), ("KillRandomBot", KILL),
            ("IsInEntryMap", LOBBY))]
        for name, tail, variables in (
                ("CheckBotCount", STOCK_CHECK, {"BotCount": 0x1489B050, "PlayerCount": 0x1489AFE0, "NeededBotCount": 0x1489B0C0}),
                ("Login", STOCK_LOGIN, {"PlayerCount": 0x12621960, "BotCount": 0x126219D0}),
                ("SwitchPlayerFromSpectateMode", STOCK_SPECTATOR, {"BotCount": 0x1489C080, "PlayerCount": 0x1489C0F0}),
                ("CheckPendingTeamSwitches", STOCK_TEAM_CHANGE, {})):
            function = self.object(name, "Function", index=0x55)
            self.children(function, [integer(*item) for item in variables.items()])
            code = tail.ljust(SIZES[name], b"\x0b") if name.startswith("Check") else tail.rjust(SIZES[name], b"\x0b")
            self.code[name] = self.allot(len(code))
            self.write(self.code[name], code)
            self.write(function + bot_fill.SCRIPT, struct.pack("<Ii", self.code[name], len(code)))
            functions.append(function)
        teams, team, team_info = self.object("Teams", "ArrayProperty", TEAMS), self.object("Teams", "ObjectProperty"), self.object("FoxTeamInfo", "Class")
        self.word(teams + bot_fill.INNER, team)
        self.word(team + bot_fill.PROPERTY_CLASS, team_info)
        self.children(team_info, [integer("ValidPlayerSize", TEAM_SIZE), integer("HumanSize", TEAM_HUMANS)])
        self.children(tdm, [functions.pop()])
        self.children(fox, [self.object("MaxBotCount", "FloatProperty"), integer("MaxBotCount", 0x12622F40), teams, *functions])
        self.children(info, [integer("MaxPlayers", 0x14A5DF20)])

    def allot(self, size):
        at, self.next_free = self.next_free, self.next_free + size + 0x100
        return at

    def object(self, name, kind, at=None, index=0):
        at = at or self.allot(0x200)
        self.names[at], self.kinds[at] = name, kind
        self.write(at + NAME, struct.pack("<II", index, 0))
        return at

    def children(self, owner, members):
        for link, member in zip([owner + bot_fill.CHILDREN] + [m + bot_fill.NEXT for m in members], members):
            self.word(link, member)

    def word(self, at, value):
        self.write(at, struct.pack("<I", value))

    def write(self, at, data):
        self.bytes.update(enumerate(data, at))

    def read(self, at, size):
        return bytes(self.bytes.get(i, 0) for i in range(at, at + size))

    def u32(self, at):
        return struct.unpack("<I", self.read(at, 4))[0]

    def script(self, name):
        return self.read(self.code[name], SIZES[name])

    # what the patch uses of Objects and Engine
    def name(self, obj):
        return self.names.get(obj, "")

    def class_name(self, obj):
        return self.kinds.get(obj, "")

    @property
    def proc(self):
        return self

    def world_info(self):
        return WORLD_INFO

    def call_on_game(self, name, offset):
        self.checks.append((name, offset))

    def write_all(self, writes):
        for at, data in writes:
            self.write(at, data)


class World:
    """What CheckBotCount sees of a match. `bots` and `players` are the teams, 255 for none."""

    def __init__(self, memory, wanted, seats=16, bots=(), players=(), mode="teams"):
        self.memory, self.bots, self.players, self.mode = memory, list(bots), list(players), mode
        self.values, self.killed = {0x12622F40: wanted, 0x14A5DF20: seats}, 0

    def smaller_team(self):
        if self.mode == "alone":
            return 0
        everyone = self.bots + self.players
        return 0 if everyone.count(1) > everyone.count(0) else 1

    def call(self, name, arguments):
        if name == COUNT:
            for (variable, _), group in zip(arguments, (self.bots, self.players)):
                self.values[variable] += len(group)
        elif name == SPAWN:
            for _ in range(arguments[0][1]):
                self.bots.append(255 if self.mode == "lobby" else self.smaller_team())
        elif name == KILL:
            if arguments[0][1] in self.bots:
                self.killed += 1
                self.bots.remove(arguments[0][1])
        elif name == LOBBY:
            assert not arguments
            return self.mode == "lobby"
        else:
            assert name == 0x77 and [value for _, value in arguments] == [None, 0]
            return self.smaller_team()

    def check(self):
        """Runs the patched CheckBotCount as the game does. Returns what is left: (bots of team 0, of team 1, others)."""
        code, self.at = self.memory.script("CheckBotCount"), 0
        for _ in range(3000):
            if code[self.at] == 0x04:
                assert code[self.at + 1] == 0x0B
                return self.bots.count(0), self.bots.count(1), sum(team > 1 for team in self.bots)
            self.step(code)
        raise AssertionError("CheckBotCount does not end")

    def word(self, code):
        self.at += 2
        return struct.unpack_from("<H", code, self.at - 2)[0]

    def step(self, code):
        """One statement or expression: (variable or None, value)."""
        op, self.at = code[self.at], self.at + 1
        if op in (0x00, 0x01):
            variable = struct.unpack_from("<Q", code, self.at)[0]
            self.at += 8
            return variable, self.values.get(variable, 0xBAD)
        if op == 0x61:
            self.timer, self.at = code[self.at:self.at + 18], self.at + 18
        elif op in (0x25, 0x26, 0x2A, 0x2C):
            self.at += op == 0x2C
            return None, {0x25: 0, 0x26: 1, 0x2A: None}.get(op, code[self.at - 1])
        elif op == 0x19:   # Teams[index].ValidPlayerSize, as in GetTeamIndexToJoinForBot
            assert code[self.at] == 0x10
            self.at += 1
            team = self.step(code)[1]
            size = struct.pack("<Q", TEAM_SIZE)
            rest = b"\x01" + struct.pack("<Q", TEAMS) + b"\x09\0" + size + b"\0\x01" + size
            assert team in (0, 1) and code[self.at:self.at + len(rest)] == rest
            self.at += len(rest)
            return None, (self.bots + self.players).count(team)
        elif op == 0x81:
            value = self.step(code)[1]
            self.end(code)
            return None, not value
        elif op == 0x0F:
            variable = self.step(code)[0]
            self.values[variable] = self.step(code)[1]
        elif op == 0x06:
            self.at = self.word(code)
        elif op == 0x07:
            target = self.word(code)
            if not self.step(code)[1]:
                self.at = target
        elif op == 0x82:
            left = self.step(code)[1]
            assert code[self.at] == 0x18
            self.at += 1
            end = self.word(code) + self.at
            right = self.step(code)[1] if left else False
            if left:
                self.end(code)
                assert self.at == end
            self.at = end
            return None, right
        elif op == 0xA6:
            variable, value = self.step(code)
            self.values[variable] -= 1
            self.end(code)
            return None, value
        elif op in (0x92, 0x93, 0x96, 0x97, 0xF9):
            left, right = self.step(code)[1], self.step(code)[1]
            self.end(code)
            return None, {0x92: left + right, 0x93: left - right, 0x96: left < right, 0x97: left > right,
                          0xF9: min(left, right)}[op]
        elif op == 0x1B:
            name, self.at = struct.unpack_from("<Q", code, self.at)[0], self.at + 8
            arguments = []
            while code[self.at] != 0x16:
                arguments.append(self.step(code))
            self.end(code)
            return None, self.call(name, arguments)
        else:
            raise AssertionError(f"opcode {op:#x} at {self.at - 1:#x}")

    def end(self, code):
        assert code[self.at] == 0x16
        self.at += 1


class BotFillTests(unittest.TestCase):
    def patched(self):
        memory = Memory()
        self.assertTrue(bot_fill.patch(memory, memory, GAME_OFFSET, memory.team_game))
        return memory

    def test_players_and_bots_together_fill_up_to_the_number(self):
        memory = self.patched()
        for players, left in ((), (4, 4, 0)), ((0,), (3, 4, 0)), ((0, 1), (3, 3, 0)), ((0, 1) * 4, (0, 0, 0)), ((0, 1) * 6, (0, 0, 0)):
            self.assertEqual(World(memory, 8, players=players).check(), left, players)
            self.assertEqual(World(memory, 8, players=players, bots=(0, 1) * 4).check(), left, players)
        self.assertEqual(World(memory, 0, bots=(0, 1)).check(), (0, 0, 0))
        self.assertEqual(World(memory, 16, seats=10, players=(0,)).check(), (4, 5, 0), "never more than the server has room for")

    def test_bots_leave_the_larger_team_first(self):
        memory = self.patched()
        self.assertEqual(World(memory, 8, players=(0,), bots=(1, 1, 1, 1, 0, 0, 0, 0)).check(), (3, 4, 0))
        self.assertEqual(World(memory, 4, players=(1, 1), bots=(0, 0, 0, 0, 0, 1)).check(), (2, 0, 0))
        self.assertEqual(World(memory, 4, players=(0,) * 4, bots=(1, 1)).check(), (0, 0, 0), "no bot in the larger team")

    def test_lobby_and_modes_without_teams(self):
        memory = self.patched()
        self.assertEqual(World(memory, 8, players=(0, 1, 0), bots=(255,) * 8, mode="lobby").check(), (0, 0, 5))
        after_a_match = World(memory, 8, players=(0, 1, 0), bots=(0, 1) * 4, mode="lobby")
        self.assertEqual(after_a_match.check(), (2, 3, 0), "bots keep their team after a match")
        self.assertEqual(World(memory, 8, players=(0, 1) * 4, bots=(0, 1, 0, 1, 255, 255), mode="lobby").check(), (0, 0, 0))
        self.assertEqual(World(memory, 8, players=(0,), bots=(0,) * 8, mode="alone").check(), (7, 0, 0))
        everyone_there = World(memory, 8, players=(0,), bots=(0,) * 7, mode="alone")
        self.assertEqual((everyone_there.check(), everyone_there.killed), ((7, 0, 0), 0))

    def test_bots_without_a_team_get_one_in_the_match(self):
        memory = self.patched()
        for bots in (0, 1, 0, 1, 0, 255), (0, 1, 0, 255, 255, 255), (255,) * 6:
            match = World(memory, 8, players=(0, 1), bots=bots)
            self.assertEqual((match.check(), match.killed), ((3, 3, 0), bots.count(255)))
            self.assertEqual((match.check(), match.killed), ((3, 3, 0), bots.count(255)), "and stays so")
        self.assertEqual(World(memory, 8, players=(0, 1), bots=(0, 1, 0, 1, 0, 1, 255, 255)).check(), (3, 3, 0))
        match = World(memory, 24, seats=32, bots=(255,) * 24)
        self.assertEqual([match.check() for _ in range(2)], [(8, 8, 8), (12, 12, 0)], "16 each time")

    def test_teams_two_apart_are_evened_out(self):
        memory = self.patched()
        match = World(memory, 4, players=(0, 1, 1), bots=(1,))
        self.assertEqual(match.check(), (1, 0, 0), "1 v 3 becomes 2 v 2")
        self.assertEqual((match.check(), match.killed), ((1, 0, 0), 1), "and stays so")
        match = World(memory, 8, players=(0, 1, 0, 1, 1), bots=(0, 1, 1))
        self.assertEqual(match.check(), (2, 1, 0), "3 v 5 becomes 4 v 4")
        self.assertEqual(World(memory, 7, players=(0, 1, 1), bots=(0, 0, 1, 1)).check(), (2, 2, 0), "3 v 4 is even enough")
        self.assertEqual(World(memory, 6, players=(1, 1, 1, 1), bots=(0, 0)).check(), (2, 0, 0), "no bot in the larger team")
        self.assertEqual(World(memory, 2, players=(1, 1, 1)).check(), (0, 0, 0))
        self.assertEqual(World(memory, 4, players=(0, 1, 1), bots=(1,), mode="lobby").check(), (0, 1, 0), "the countdown does it")

    def test_it_settles(self):
        memory, numbers = self.patched(), random.Random(7)
        for _ in range(300):
            mode = numbers.choice(("teams", "teams", "alone", "lobby"))
            teams = (0,) if mode == "alone" else (0, 1, 255) if mode == "lobby" else (0, 1)
            wanted, seats = numbers.randrange(17), numbers.randrange(2, 17)
            players = [numbers.choice(teams) for _ in range(numbers.randrange(seats + 1))]
            bots = [numbers.choice((*teams, 255)) for _ in range(numbers.randrange(17))]
            world = World(memory, wanted, seats, bots, players, mode)
            said = f"{mode} {wanted}/{seats} players {players} bots {bots}"
            for _ in range(8):
                left = world.check()
            killed = world.killed
            self.assertEqual((world.check(), world.killed), (left, killed), said)
            self.assertEqual(sum(left), max(0, min(wanted, seats) - len(players)), said)
            if mode == "teams":
                sizes = [left[team] + players.count(team) for team in (0, 1)]
                self.assertTrue(abs(sizes[0] - sizes[1]) < 2 or not left[sizes[1] > sizes[0]], said)

    def test_a_bot_that_does_not_come(self):
        match = World(self.patched(), 8, players=(0, 1), bots=(0, 1, 255))
        match.smaller_team = lambda: 255   # the next bot has no team either
        self.assertEqual((match.check(), match.killed), ((1, 1, 4), 1), "no second try before the next check")

    def test_a_player_can_change_teams(self):
        memory = Memory()
        before = memory.script("CheckPendingTeamSwitches")
        self.assertTrue(bot_fill.patch(memory, memory, GAME_OFFSET, memory.team_game))
        # Teams[1] of the first condition and Teams[0] of the second: the address stands there twice
        size, humans = struct.pack("<Q", TEAM_SIZE), struct.pack("<Q", TEAM_HUMANS)
        parts = before.split(size)
        self.assertEqual(len(parts), 9)
        self.assertEqual(memory.script("CheckPendingTeamSwitches"), b"".join(
            part + after for part, after in zip(parts, [size, size, humans, humans] * 2 + [b""])))

    def test_team_changes_also_work_when_the_first_mode_has_no_teams(self):
        teams, alone = self.patched(), Memory("FoxGameMP_DM")
        self.assertTrue(bot_fill.patch(alone, alone, GAME_OFFSET, alone.team_game))
        for name in SIZES:
            self.assertEqual(alone.script(name), teams.script(name))

    def test_a_join_runs_the_check(self):
        memory = Memory()
        before = {name: memory.script(name) for name in SIZES}
        self.assertTrue(bot_fill.patch(memory, memory, GAME_OFFSET, memory.team_game))
        for name, bots in ("Login", 0x126219D0), ("SwitchPlayerFromSpectateMode", 0x1489C080):
            old, new = before[name], memory.script(name)
            at = old.index(b"\x82\x97\x00")   # the condition of the `if`, after JUMP_IF_NOT and the end of the `if`
            end = struct.unpack("<H", old[at - 2:at])[0]
            call = struct.pack("<BBQBB", 0x97, 0, bots, 0x25, 0x16) + struct.pack("<BQBBH", 0x1B, 0x55, 0x16, 0x06, end)
            self.assertEqual(new, old[:at] + call + old[at + len(call):])
            self.assertLess(at + len(call), end)

    def test_it_runs_every_five_seconds_from_the_start(self):
        memory = self.patched()
        self.assertEqual(memory.checks, [(0x55, GAME_OFFSET)])
        world = World(memory, 8)
        world.check()
        # SetTimer(5.0, true, 'CheckBotCount'), native 0x118
        self.assertEqual(world.timer, b"\x18\x1e" + struct.pack("<f", 5) + b"\x27\x21" + struct.pack("<Q", 0x55) + b"\x4a\x16")

    def test_it_is_done_once(self):
        memory = self.patched()
        once = {name: memory.script(name) for name in SIZES}
        self.assertFalse(bot_fill.patch(memory, memory, GAME_OFFSET, memory.team_game))
        self.assertEqual({name: memory.script(name) for name in SIZES}, once)

    def test_other_code_is_left_alone(self):
        for name, offset in (("CheckBotCount", 40), ("Login", 440), ("SwitchPlayerFromSpectateMode", 260),
                             ("CheckPendingTeamSwitches", 300)):
            memory = Memory()
            memory.write(memory.code[name] + offset, b"\xee")
            before = dict(memory.bytes)
            with self.assertRaisesRegex(bot_fill.Unexpected, name):
                bot_fill.patch(memory, memory, GAME_OFFSET, memory.team_game)
            self.assertEqual(memory.bytes, before)

    def test_a_game_it_does_not_fit_keeps_running(self):
        memory = Memory()
        game = GameProcess.__new__(GameProcess)
        game.proc = game.engine = game.objects = memory
        game.port, game.layout = 7777, SimpleNamespace(off=lambda *_: GAME_OFFSET)
        game._classes = {"FoxGameMP_TDM": memory.team_game}
        with self.assertLogs("blr_node", "INFO") as logs:
            self.assertTrue(game._patch_bot_fill())
        self.assertIn("make room", logs.output[0])
        memory.write(memory.code["Login"], bytes(SIZES["Login"]))
        with self.assertLogs("blr_node", "WARNING"):
            self.assertFalse(game._patch_bot_fill())

    def test_write_all_copies_on_the_game_thread(self):
        from blr_node.game.engine import JOB_DATA, Engine
        engine = Engine(mock.Mock())
        engine.base, engine.run = 0x100000, mock.Mock()
        engine.write_all([(0x5000, b"abc"), (0x6000, b"de")])
        code, data = engine.run.call_args.args
        self.assertEqual(data, b"abcde")
        copy = lambda source, to, size: struct.pack("<BIBIBI", 0xBE, source, 0xBF, to, 0xB9, size) + b"\xf3\xa4"
        self.assertEqual(code, b"\x56\x57\xfc" + copy(0x100000 + JOB_DATA, 0x5000, 3)
                         + copy(0x100003 + JOB_DATA, 0x6000, 2) + b"\x5f\x5e\xc3")


if __name__ == "__main__":
    unittest.main()
