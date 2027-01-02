"""The bots of a server make room for players: `bots = 8` keeps 8 in the match, players and bots together.

The stock game reads `?NumBots=` as a number of bots on top of the players. A bot only leaves for a player when the
server is full, so 8 bots and 3 players are 11 in the match. This changes script functions of the game in memory:

- `CheckBotCount` now fills up to min(MaxBotCount, MaxPlayers) with players and bots together, and takes bots out above
  that, from the larger team first. During a match it also moves a bot when one team has at least two more than the
  other. It sets the timer that runs it every 5 seconds: the game does that in PostBeginPlay, but not here, where the
  world starts before it is a server.
- `Login` and `SwitchPlayerFromSpectateMode` run when a player starts to play. They call it instead of taking out a bot
  only above MaxPlayers, so a bot leaves at once.
- `CheckPendingTeamSwitches`, in the modes with teams, lets a player of the larger team change to the other one. The bots
  now keep the teams the same size, so nobody could. It no longer counts the bots of the other team: the player changes,
  and a bot goes the other way with the next check.

Spectators do not count. Turrets and depot assault bots are not counted or removed, as before. Onslaught has its own,
empty CheckBotCount and keeps its enemies.
"""
from __future__ import annotations

import struct

from .uobject import CLASS, NAME

NEXT, SUPER, CHILDREN, SCRIPT = 0x3C, 0x48, 0x4C, 0x54   # UField::Next, UStruct::SuperField, Children and Script
INNER = PROPERTY_CLASS = 0x70                            # UArrayProperty::Inner, UObjectProperty::PropertyClass
MAX_SCRIPT = 0x4000
CHECK_BOT_COUNT_SIZE = 527
EVERY_SECONDS = 5.0

# Script bytecode. A variable is an opcode and the address of its property, a call is an opcode and a name.
LET, JUMP, JUMP_IF_NOT, SKIP, END = b"\x0f", b"\x06", b"\x07", b"\x18", b"\x16"
RETURN, END_OF_SCRIPT = b"\x04\x0b", b"\x53"
ZERO, ONE, TRUE, NONE, DEFAULT = b"\x25", b"\x26", b"\x27", b"\x2a", b"\x4a"
FLOAT, NAME_CONST, SET_TIMER = b"\x1e", b"\x21", b"\x61\x18"
NOT, AND, ADD, SUB, LESS, MORE = b"\x81", b"\x82", b"\x92", b"\x93", b"\x96", b"\x97"
MIN, CLAMP, DECREMENT = b"\xf9", b"\xfb", b"\xa6"
ELEMENT, OF_OBJECT = b"\x10", b"\x19"


class Unexpected(ValueError):
    """The game's code is not the code this patch was made for."""


def _int(value: int) -> bytes:
    return b"\x2c" + bytes([value])


def _w(value: int) -> bytes:
    return struct.pack("<H", value)


def _if(before: bytes, condition: bytes, body: bytes) -> bytes:
    """`if (condition) body`, as the script that follows `before`."""
    return JUMP_IF_NOT + _w(len(before) + 3 + len(condition) + len(body)) + condition + body


class Script:
    """Names and addresses of FoxGame's functions and variables in one running game."""

    def __init__(self, proc, objects, game: int):
        self.proc, self.objects = proc, objects
        self.fox = self._class(proc.u32(game + CLASS), "FoxGame")
        self.info = self._class(self.fox, "GameInfo")

    def _class(self, cls: int, name: str) -> int:
        for _ in range(32):
            if not cls:
                break
            if self.objects.name(cls) == name:
                return cls
            cls = self.proc.u32(cls + SUPER)
        raise Unexpected(f"the game is not a {name}")

    def child(self, struct_: int, name: str, kind: str) -> int:
        """A function or variable that this class or function declares."""
        child = self.proc.u32(struct_ + CHILDREN)
        for _ in range(4096):
            if not child:
                break
            if self.objects.name(child) == name and self.objects.class_name(child) == kind:
                return child
            child = self.proc.u32(child + NEXT)
        raise Unexpected(f"no {kind} {name}")

    def function(self, name: str) -> int:
        return self.child(self.fox, name, "Function")

    def local(self, function: int, name: str) -> bytes:
        return b"\x00" + struct.pack("<Q", self.child(function, name, "IntProperty"))

    def member(self, cls: int, name: str) -> bytes:
        return b"\x01" + struct.pack("<Q", self.child(cls, name, "IntProperty"))

    def team_size(self, team: bytes, count: str = "ValidPlayerSize") -> bytes:
        """Teams[team].ValidPlayerSize: the players and bots in a team, as the game counts them. HumanSize: without bots."""
        teams = self.child(self.fox, "Teams", "ArrayProperty")
        info = self._class(self.proc.u32(self.proc.u32(teams + INNER) + PROPERTY_CLASS), "FoxTeamInfo")
        size = self.member(info, count)
        return OF_OBJECT + ELEMENT + team + b"\x01" + struct.pack("<Q", teams) + _w(len(size)) + size[1:] + b"\0" + size

    def fname(self, name: str) -> bytes:
        """The name of a function, as the script and the engine write it."""
        return self.proc.read(self.function(name) + NAME, 8)

    def call(self, name: str) -> bytes:
        return b"\x1b" + self.fname(name)

    def code(self, function: int) -> tuple[int, bytes]:
        data, size = struct.unpack("<Ii", self.proc.read(function + SCRIPT, 8))
        code = self.proc.read(data, size) if data and 0 < size <= MAX_SCRIPT else b""
        if not code or len(code) != size:
            raise Unexpected("a function without code")
        return data, code


def check_bot_count(s: Script) -> tuple[bytes, bytes]:
    """The start of the stock CheckBotCount, and the function that replaces all of it."""
    f = s.function("CheckBotCount")
    bots, players, needed = (s.local(f, name) for name in ("BotCount", "PlayerCount", "NeededBotCount"))
    wanted, seats = s.member(s.fox, "MaxBotCount"), s.member(s.info, "MaxPlayers")
    count = s.call("GetNumBotsAndPlayers") + bots + players + END
    spawn, kill, team = s.call("SpawnRandomBots"), s.call("KillRandomBot"), s.call("GetForcedTeam")

    # if (BotCount < MaxBotCount && BotCount + PlayerCount < MaxPlayers)
    #     SpawnRandomBots(NeededBotCount = Clamp(MaxBotCount - BotCount, 0, MaxPlayers - BotCount - PlayerCount));
    # else while (BotCount > MaxBotCount) { ... }   the rest of the function, which is not checked here
    stock = (count
             + JUMP_IF_NOT + _w(0xAD) + AND + LESS + bots + wanted + END
             + SKIP + _w(0x20) + LESS + ADD + bots + players + END + seats + END + END
             + LET + needed + CLAMP + SUB + wanted + bots + END + ZERO + SUB + SUB + seats + bots + END + players + END + END
             + spawn + needed + END
             + JUMP + _w(0x20C)
             + JUMP_IF_NOT + _w(0x20C) + MORE + bots + wanted + END)

    # SetTimer(5.0, true, 'CheckBotCount');
    # for (NeededBotCount = 64; ; ) {
    #     if (NeededBotCount-- > 48) { if (!IsInEntryMap()) KillRandomBot(255); continue; }
    #     BotCount = 0; PlayerCount = 0; GetNumBotsAndPlayers(BotCount, PlayerCount);
    #     PlayerCount = BotCount + PlayerCount - Min(MaxBotCount, MaxPlayers);
    #     if (PlayerCount < 0) { SpawnRandomBots(0 - PlayerCount); return; }
    #     if (NeededBotCount < 0) return;
    #     if (BotCount < 1) return;
    #     BotCount = GetForcedTeam(none, 0);
    #     if (PlayerCount > 0) {
    #         if (NeededBotCount < 16) { KillRandomBot(255); continue; }
    #         if (NeededBotCount < 32) { KillRandomBot(BotCount); continue; }
    #     } else {
    #         if (IsInEntryMap()) return;
    #         if (Teams[1 - BotCount].ValidPlayerSize - Teams[BotCount].ValidPlayerSize < 2) return;
    #         NeededBotCount = 0;
    #     }
    #     KillRandomBot(1 - BotCount);
    # }
    # GetForcedTeam(none, 0) is the smaller team, which the next bot joins, or 0 in a mode without teams. KillRandomBot(255)
    # takes a bot without a team, and KillRandomBot does nothing when there is no such bot.
    # Rounds 1 to 16: in the lobby (the entry map) new bots have no team, and the countdown gives them one. A bot that
    # comes after that, or any bot when the server does not balance teams, has none in the match and would never spawn. So
    # it leaves there, and the one that comes for it gets a team.
    # Then, above the number, up to 16 rounds take bots from the larger team, 16 from the other, and 16 those without a
    # team. If more are left, the next check goes on.
    # At the end the teams can still be two or more apart: the game gives out teams before a match by the order in which
    # everyone came, and players change teams. Then a bot of the larger team leaves, and the last round puts one in the
    # smaller team.
    smaller, in_lobby = team + NONE + ZERO + END, s.call("IsInEntryMap") + END
    new = SET_TIMER + FLOAT + struct.pack("<f", EVERY_SECONDS) + TRUE + NAME_CONST + s.fname("CheckBotCount") + DEFAULT + END
    new += LET + needed + _int(64)
    again = JUMP + _w(len(new))
    teamless, larger = kill + _int(255) + END, SUB + ONE + bots + END
    first = MORE + DECREMENT + needed + END + _int(48) + END
    inside = new + JUMP_IF_NOT + _w(0) + first
    new += _if(new, first, _if(inside, NOT + in_lobby + END, teamless) + again)
    new += LET + bots + ZERO + LET + players + ZERO + count
    new += LET + players + SUB + ADD + bots + players + END + MIN + wanted + seats + END + END
    new += _if(new, LESS + players + ZERO + END, spawn + SUB + ZERO + players + END + END + RETURN)
    new += _if(new, LESS + needed + ZERO + END, RETURN)
    new += _if(new, LESS + bots + ONE + END, RETURN)
    new += LET + bots + smaller
    above = MORE + players + ZERO + END
    inside = new + JUMP_IF_NOT + _w(0) + above
    body = _if(inside, LESS + needed + _int(16) + END, teamless + again)
    body += _if(inside + body, LESS + needed + _int(32) + END, kill + bots + END + again)
    new += JUMP_IF_NOT + _w(len(inside + body) + 3) + above + body
    even = new + JUMP + _w(0)
    even += _if(even, in_lobby, RETURN)
    even += _if(even, LESS + SUB + s.team_size(larger) + s.team_size(bots) + END + _int(2) + END, RETURN)
    even += LET + needed + ZERO
    new += JUMP + _w(len(even)) + even[len(new) + 3:] + kill + larger + END + again
    return stock, new


def _pad(code: bytes, size: int) -> bytes:
    """`code` as a script of `size` bytes: the game keeps the size of the function."""
    if len(code) + 1 > size:
        raise Unexpected(f"the function has room for {size} bytes, not for {len(code) + 1}")
    return code + b"\x0b" * (size - len(code) - 1) + END_OF_SCRIPT


def player_starts(s: Script, name: str) -> tuple[bytes, bytes]:
    """The part of Login or SwitchPlayerFromSpectateMode that takes a bot out, and what replaces it."""
    f = s.function(name)
    bots, players = s.local(f, "BotCount"), s.local(f, "PlayerCount")

    # if (BotCount > 0 && BotCount + PlayerCount > MaxPlayers) KillRandomBot(...);
    some_bots = MORE + bots + ZERO + END
    stock = (AND + some_bots + SKIP + _w(0x20) + MORE + ADD + bots + players + END + s.member(s.info, "MaxPlayers")
             + END + END + s.call("KillRandomBot"))
    # if (BotCount > 0) CheckBotCount();
    return stock, some_bots + s.call("CheckBotCount") + END


def team_changes(s: Script) -> list[tuple[bytes, bytes]]:
    """The two conditions in CheckPendingTeamSwitches that let a player of the larger team change, and what replaces them."""
    # Teams[a].ValidPlayerSize > Teams[b].ValidPlayerSize becomes Teams[a].ValidPlayerSize > Teams[b].HumanSize
    return [(MORE + s.team_size(a) + s.team_size(b) + END, MORE + s.team_size(a) + s.team_size(b, "HumanSize") + END)
            for a, b in ((ZERO, ONE), (ONE, ZERO))]


def plan(proc, objects, game: int, team_game: int) -> list[tuple[int, bytes]]:
    """What to write where, for the game object `game` and the class FoxGameMP_TDM. Empty when it is done already. Raises
    `Unexpected` for code that is not the stock code, before anything is written."""
    s = Script(proc, objects, game)
    writes = []
    at, code = s.code(s.function("CheckBotCount"))
    stock, new = check_bot_count(s)
    new = _pad(new, len(code))
    if code != new:
        if not code.startswith(stock) or len(code) != CHECK_BOT_COUNT_SIZE:
            raise Unexpected("CheckBotCount has other code")
        writes.append((at, new))
    for name in ("Login", "SwitchPlayerFromSpectateMode"):
        at, code = s.code(s.function(name))
        stock, new = player_starts(s, name)
        if new in code:
            continue
        start = code.find(stock)   # of the condition, after JUMP_IF_NOT and where that goes: the end of the `if`
        if start < 3 or code.count(stock) != 1 or code[start - 3:start - 2] != JUMP_IF_NOT:
            raise Unexpected(f"{name} has other code")
        end = struct.unpack_from("<H", code, start - 2)[0]
        new += JUMP + _w(end)
        if not start + len(new) <= end < len(code):
            raise Unexpected(f"{name} has other code")
        writes.append((at + start, new))
    at, code = s.code(s.child(team_game, "CheckPendingTeamSwitches", "Function"))
    for stock, new in team_changes(s):
        if new in code:
            continue
        if code.count(stock) != 1:
            raise Unexpected("CheckPendingTeamSwitches has other code")
        writes.append((at + code.index(stock), new))
    return writes


def patch(engine, objects, game_offset: int, team_game: int) -> bool:
    """Puts the change into the running game, whose WorldInfo has the game object at `game_offset`, and starts the
    timer. `team_game` is the class FoxGameMP_TDM, which the modes with teams extend: this match can have no teams and the
    next one can. False when the change is there already."""
    game = engine.proc.u32(engine.world_info() + game_offset)
    writes = plan(engine.proc, objects, game, team_game)
    if not writes:
        return False
    engine.write_all(writes)
    engine.call_on_game(struct.unpack("<II", Script(engine.proc, objects, game).fname("CheckBotCount"))[0], game_offset)
    return True
