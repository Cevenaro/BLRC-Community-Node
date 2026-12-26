"""Dedicated BLR v1.40 only. One game-thread AI job and private state per GameProcess."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import struct
import textwrap
import tomllib

from ..fsutil import atomic_write
from .bots import bundle as _bot_bundle
from .engine import BOT_ENABLED, BOT_LOG, BOT_STATE, BOT_TICK, Engine, _p
from .uobject import Objects


PRESETS = ("stock", "easy", "normal", "hard", "veteran")
_ABI = 0x140BB001
_CHECKS = {
    1: "job ABI or preset mismatch", 2: "not a dedicated world", 50: "missing NavigationHandle default",
    51: "unsupported Idler aim interface", 52: "unsupported multiplayer start-rating interface",
    53: "unsupported fight action interface",
    **dict(enumerate(("CanSeePawn", "EvaluateBehaviors", "LookAt", "StopLookAt", "ProcessBehaviorEvent",
                      "Abort", "StartFire", "StopFire", "SetLocation", "StaticGetValidatedAnchorPosition",
                      "FindPylon", "EncompassesPoint", "FastTrace", "GetAllPolyCentersWithinBounds",
                      "SetPawnRunning", "LocalSetSprint", "DoJump", "ToggleCrouch", "StartReload", "StartMelee",
                      "SetCurrentWeapon", "CopyMovePointsFromPathCache", "Trace", "GetGrenadeTossLocation",
                      "SetPlayerName"), 10)),
}
# Bits of the job's Feature enum, in its order.
FEATURES = ("stride", "travel", "sidestep", "duel_crouch", "sprint", "noise", "relocate", "grenades", "knife",
            "retreat", "swap", "turning", "flashed", "dodge", "duel_jump")
DEFAULT_FEATURES = FEATURES
DEFAULT_RANGE = 5000.0
# name: (default, lowest, highest), in the order of the job's Log struct
TUNING = {"fight_range": (DEFAULT_RANGE, 1000.0, 7000.0), "accuracy": (1.0, 0.2, 10.0), "damage": (1.0, 0.0, 10.0),
          "health": (1.0, 0.1, 20.0), "reaction": (1.0, 0.0, 5.0), "turn": (1.0, 0.2, 5.0), "chase": (1.0, 0.0, 5.0),
          "sidestep": (1.0, 0.0, 2.0)}
# Distances that bound close, middle and long range, and the factors that each of the three has
RANGES = {"close": (1000.0, 200.0, 5000.0), "long": (2500.0, 500.0, 20000.0)}
SPANS = ("close_range", "mid_range", "long_range")
SPAN = {"reaction": (1.0, 0.2, 5.0), "turn": (1.0, 0.2, 5.0), "accuracy": (1.0, 0.2, 5.0)}
# The assault bots of the depot, in the order of the job's Log.bought
DEPOT_BOTS = ("mk1", "mk2")
# How close one stays to its owner, how far from the owner it goes after enemies and helps against them
FOLLOW = {"follow": (450.0, 150.0, 2000.0), "area": (1800.0, 500.0, 20000.0), "help_owner": (2500.0, 0.0, 10000.0)}
CP_PER_KILL = (25, 0, 1000)
# The guns that one can carry, by the name of the game's weapon preset. The first is the gun that the game gives it.
WEAPONS = {"smg": "WpnPreset_SMG_2", "tactical_smg": "WpnPreset_SMG2_1", "burst_smg": "WpnPreset_SMGi_2",
           "assault_rifle": "WpnPreset_ASS_2", "heavy_assault_rifle": "WpnPreset_AR2_3", "ak470": "WpnPreset_AK47_1",
           "m4x": "WpnPreset_M4_1", "bullpup": "WpnPreset_BLP2_1", "burst_rifle": "WpnPreset_BLP_5",
           "lmg": "WpnPreset_BKT_3", "lmg_r": "WpnPreset_RBKT_0", "combat_rifle": "WpnPreset_SNI_0",
           "bolt_action": "WpnPreset_BAS_4", "amr": "WpnPreset_HSR_1", "shotgun": "WpnPreset_SHO_2",
           "auto_shotgun": "WpnPreset_ASHO_0"}
_TEXT_SIZE = 64  # bytes for one text in the memory of the game
_NAME = re.compile(r'[^"\\<>\x00-\x1f\U00010000-\U0010ffff]{1,31}')

SETTINGS_TEXT = """\
# Better Bots settings. Save the file and the running server uses the new values within seconds, also during a match.
# The difficulty of the server (easy, normal, hard, veteran) sets the base. These values change it.

[tuning]
accuracy = 1.0       # 2.0 halves the aim error
damage = 1.0         # damage of bot shots at players. Bots against bots stay the same.
health = 1.0         # health of the bots, from their next spawn
reaction = 1.0       # 0.7 makes the first shot 30 % faster, 1.5 makes it 50 % slower
turn = 1.0           # speed of turning towards an enemy
chase = 1.0          # time a bot goes after an enemy it lost
sidestep = 1.0       # how often a bot moves while it fights, 0 stands still
fight_range = 5000   # distance at which the rifle bots open fire

# The same by distance. Every level reacts and turns slower at close range already. These values multiply those of the
# level and those above, and change gradually from one range to the next.
[ranges]
close = 1000         # up to this distance an enemy is close, 100 is about one metre
long = 2500          # from this distance on an enemy is far
[close_range]
reaction = 1.0       # 2.0 takes twice as long to the first shot
turn = 1.0           # 0.5 turns half as fast
accuracy = 1.0       # 0.5 doubles the aim error
[mid_range]
reaction = 1.0
turn = 1.0
accuracy = 1.0
[long_range]
reaction = 1.0
turn = 1.0
accuracy = 1.0

[behavior]
{features}
# The assault bots that players buy at the depot. [tuning] and [behavior] do not change them, and these parts change no other bot.
[depot_bot.mk1]
enabled = false      # false: the game's own AI plays the MK1 Assault Bot. true: as the MK2, with the values given here.
name = "MK1.{{owner}}"  # sets the bot's name, {{owner}} is the name of the buyer

# The MK2 needs its item in the depot list of the game. Values that are missing here are those of a normal bot.
[depot_bot.mk2]
enabled = true       # it fights like the other bots and stays with its owner
name = "MK2.{{owner}}"  # sets the bot's name, {{owner}} is the name of the buyer
difficulty = "same"  # its own level: easy, normal, hard or veteran. "same" is the level of the server.
weapon = "assault_rifle"  # sets the bot's weapon, applies next buy. All weapons are in the list below.
accuracy = 1.0
damage = 1.25        # sets the damage per shot
health = 1.5         # sets the bot's health, applies next buy
reaction = 1.0
turn = 1.0
chase = 1.0
sidestep = 1.0
fight_range = 5000
follow = 450         # sets how close the bot stays to its owner, 100 is about one metre
area = 1800          # sets how far from its owner the bot chases enemies
help_owner = 2500    # sets the range in which the bot helps its owner, 0 is off
cp_per_kill = 50     # sets the owner's reward per kill, the game still shows 25
{weapons}
# Parts [depot_bot.mk2.behavior], [depot_bot.mk2.ranges] and [depot_bot.mk2.close_range] take the names of those above.

[log]
decisions = false    # true writes every decision of every bot to a text file in the folder of this file
"""
_HELP = {"stride": "keep the speed at path corners", "travel": "far goals, chase lost enemies, no random wandering",
         "sidestep": "move while fighting", "duel_crouch": "crouch sometimes in a close face-to-face fight",
         "sprint": "sprint across the map when nobody is near", "noise": "go and look where shots were fired",
         "relocate": "leave a spot where a wall stops the bullets", "grenades": "throw grenades",
         "knife": "knife an enemy that is already in reach", "retreat": "break away to reload or recover",
         "swap": "take the weapon that fits the distance", "turning": "turn like a person and fire only when facing the enemy",
         "flashed": "a flash grenade blinds bots too, as it does players",
         "dodge": "run from a live grenade",
         "duel_jump": "jump sometimes while it sidesteps in a close fight"}


def _numbers(given: dict, limits: dict) -> tuple[float, ...]:
    return tuple(min(high, max(low, float(given.get(name, default)))) for name, (default, low, high) in limits.items())


def _spans(given: dict) -> tuple[float, ...]:
    """Both distances and the factors of the three ranges, in the order of the job's Tuning struct."""
    unknown = set(given.get("ranges", {})) - set(RANGES)
    unknown |= {f"{name}.{key}" for name in SPANS for key in set(given.get(name, {})) - set(SPAN)}
    if unknown:
        raise ValueError(f"unknown setting {', '.join(sorted(unknown))}")
    close, far = _numbers(given.get("ranges", {}), RANGES)
    return (close, max(far, close + 100), *(v for name in SPANS for v in _numbers(given.get(name, {}), SPAN)))


def _chosen(given: dict) -> tuple[str, ...]:
    return tuple(name for name in FEATURES if given.get(name, name in DEFAULT_FEATURES))


@dataclass(frozen=True)
class DepotBot:
    enabled: bool = False
    difficulty: str = "same"
    features: tuple[str, ...] = DEFAULT_FEATURES
    tuning: tuple[float, ...] = _numbers({}, TUNING)
    spans: tuple[float, ...] = _spans({})
    follow: tuple[float, ...] = _numbers({}, FOLLOW)
    cp_per_kill: int = CP_PER_KILL[0]
    weapon: str = "smg"
    name: str = ""

    @classmethod
    def read(cls, name: str, given: dict) -> "DepotBot":
        behavior = given.get("behavior", {})
        unknown = ((set(given) - {"enabled", "name", "difficulty", "weapon", "behavior", "cp_per_kill", "ranges", *SPANS, *TUNING, *FOLLOW})
                   | (set(behavior) - set(FEATURES)))
        difficulty = str(given.get("difficulty", "same")).lower()
        if unknown:
            raise ValueError(f"unknown setting {', '.join(sorted(unknown))} in [depot_bot.{name}]")
        if difficulty not in ("same", *PRESETS[1:]):
            raise ValueError(f"unknown difficulty {difficulty} in [depot_bot.{name}]")
        weapon = str(given.get("weapon", "smg")).lower()
        if weapon not in WEAPONS:
            raise ValueError(f"unknown weapon {weapon} in [depot_bot.{name}]")
        title = given.get("name", f"{name.upper()}.{{owner}}")
        if not isinstance(title, str) or not title.strip() or not _NAME.fullmatch(title):
            raise ValueError(f"the name in [depot_bot.{name}] needs 1 to 31 characters without quotes, \\, <, > and emoji")
        normal, low, high = CP_PER_KILL
        return cls(bool(given.get("enabled", False)), difficulty, _chosen(behavior), _numbers(given, TUNING),
                   _spans(given), _numbers(given, FOLLOW), min(high, max(low, int(given.get("cp_per_kill", normal)))),
                   weapon, title)

    def values(self) -> dict:
        """Every setting by its name in bots.toml, as the job uses it."""
        spans = iter(self.spans)
        tables = {name: {key: next(spans) for key in keys}
                  for name, keys in (("ranges", RANGES), *((name, SPAN) for name in SPANS))}
        return {"enabled": self.enabled, "name": self.name, "difficulty": self.difficulty, "weapon": self.weapon,
                **dict(zip(TUNING, self.tuning)), **dict(zip(FOLLOW, self.follow)), "cp_per_kill": self.cp_per_kill, **tables,
                "behavior": {name: name in self.features for name in FEATURES}}

    def text(self) -> str:
        """The name as the job reads it, with character 1 in the place of the owner."""
        return self.name.replace("{owner}", "\1")

    def pack(self, guns: dict[str, int] | None = None, name_at: int = 0) -> bytes:
        """A Profile of the job. The top bit keeps it on when every behavior is off. `guns` has the address of each weapon's
        name, `name_at` is the one of text()."""
        mask = sum(1 << FEATURES.index(name) for name in self.features) | 1 << 31
        level = 0 if self.difficulty == "same" else PRESETS.index(self.difficulty)
        values = (*self.tuning, *self.spans, *self.follow)
        gun = (guns or {}).get(self.weapon, 0) if self.weapon != "smg" else 0
        size = len(WEAPONS[self.weapon]) + 1 if gun else 0
        letters = len(self.text()) + 1 if name_at else 0
        return struct.pack(f"<2I{len(values)}fi6I4x", mask if self.enabled else 0, level, *values, self.cp_per_kill,
                           gun, size, size, name_at, letters, letters)


@dataclass(frozen=True)
class Settings:
    trace: bool = False
    features: tuple[str, ...] = DEFAULT_FEATURES
    tuning: tuple[float, ...] = _numbers({}, TUNING)
    spans: tuple[float, ...] = _spans({})
    depot_bots: tuple[DepotBot, ...] = tuple(DepotBot.read(name, {}) for name in DEPOT_BOTS)

    @classmethod
    def load(cls, path: Path) -> "Settings":
        """Raises ValueError for a file that is not valid. Missing keys keep their default."""
        return cls.parse(path.read_text(encoding="utf-8"))

    @classmethod
    def parse(cls, text: str) -> "Settings":
        try:
            raw = tomllib.loads(text)
        except tomllib.TOMLDecodeError as ex:
            raise ValueError(f"bots.toml is not valid: {ex}") from ex
        given = raw.get("tuning", {})
        depot = raw.get("depot_bot", {})
        unknown = set(given) - set(TUNING) | set(raw.get("behavior", {})) - set(FEATURES) | set(depot) - set(DEPOT_BOTS)
        if unknown:
            raise ValueError(f"unknown setting {', '.join(sorted(unknown))}")
        return cls(bool(raw.get("log", {}).get("decisions", False)), _chosen(raw.get("behavior", {})),
                   _numbers(given, TUNING), _spans(raw), tuple(DepotBot.read(name, depot.get(name, {})) for name in DEPOT_BOTS))


def _wide(text: str) -> bytes:
    return f"{text}\0".encode("utf-16-le").ljust(_TEXT_SIZE, b"\0")


def default_settings() -> str:
    lines = "".join(f"{name + ' = ' + str(name in DEFAULT_FEATURES).lower():<21}# {_HELP[name]}\n" for name in FEATURES)
    weapons = textwrap.fill("# Weapons: " + ", ".join(WEAPONS), 100, subsequent_indent="#          ")
    return SETTINGS_TEXT.format(features=lines, weapons=weapons)


def write_default_settings(path: Path) -> None:
    path.write_text(default_settings(), encoding="utf-8")


def _settings_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else default_settings()


def describe_depot_bots(path: Path) -> dict:
    """The settings of the depot assault bots in use, with the default and the limits of each."""
    limits = {**TUNING, **FOLLOW, "cp_per_kill": CP_PER_KILL}
    named = lambda text: {name: bot.values() for name, bot in zip(DEPOT_BOTS, Settings.parse(text).depot_bots)}
    return {"bots": named(_settings_text(path)), "defaults": named(default_settings()),
            "limits": {**{name: [low, high] for name, (_, low, high) in limits.items()},
                       **{table: {name: [low, high] for name, (_, low, high) in keys.items()}
                          for table, keys in (("ranges", RANGES), *((name, SPAN) for name in SPANS))}},
            "difficulties": ["same", *PRESETS[1:]], "weapons": list(WEAPONS)}


_TABLE = re.compile(r"\s*\[\s*([\w.]+)\s*\]")


def _toml(value) -> str:
    return f"{value:g}" if isinstance(value, float) else json.dumps(value, ensure_ascii=False)


def _set_table(lines: list[str], table: str, values: dict) -> None:
    """Changes the given keys of one table and adds those that are missing. All other text stays as it is."""
    heads = [(i, found[1]) for i, line in enumerate(lines) if (found := _TABLE.match(line))]
    start = next((i for i, name in heads if name == table), None)
    if start is None:
        lines += ["", f"[{table}]"]
        start, end = len(lines) - 1, len(lines)
    else:
        end = next((i for i, _ in heads if i > start), len(lines))
    last = start
    missing = dict(values)
    for i in range(start + 1, end):
        if found := re.match(r'(\s*(\w+)\s*=\s*)("[^"]*"|\'[^\']*\'|[^\s#]+)(\s*)(.*)', lines[i]):
            last = i
            value = missing.pop(found[2], None)
            if value is not None and tomllib.loads(f"v = {found[3]}")["v"] != value:
                room = len(found[3] + found[4])
                lines[i] = found[1] + (f"{_toml(value)} ".ljust(room) + found[5] if found[5] else _toml(value))
    lines[last + 1:last + 1] = [f"{name} = {_toml(value)}" for name, value in missing.items()]


def save_depot_bot(path: Path, name: str, given: dict) -> None:
    """Writes settings of one depot assault bot to bots.toml. Raises ValueError, and writes nothing, for invalid ones."""
    if name not in DEPOT_BOTS:
        raise ValueError(f"unknown depot bot {name}")
    DepotBot.read(name, given)
    lines = _settings_text(path).splitlines()
    _set_table(lines, f"depot_bot.{name}", {key: value for key, value in given.items() if not isinstance(value, dict)})
    for table, values in given.items():
        if isinstance(values, dict):
            _set_table(lines, f"depot_bot.{name}.{table}", values)
    text = "\n".join(lines) + "\n"
    Settings.parse(text)
    atomic_write(path, text)


_NOTE = struct.Struct("<fBBhi2f3hhi")
_NOTE_COUNT = 2037
_LOG_RIVAL = 12 + 4 * (len(TUNING) + len(_spans({})))
_LOG_FRAG = _LOG_RIVAL + 4
_LOG_BOUGHT = 96
_LOG_HEAD = 352
_PLANS = ("none", "roam", "hunt", "search", "investigate", "advance", "retreat", "escort")
_WHERE = "({0.x} {0.y} {0.z})"
_DOING = ("new", "nothing", "game's wander", "walk order", "fight") + ("?",) * 11


def _plan(n) -> str:
    return _PLANS[n.code] if n.code < len(_PLANS) else str(n.code)


@dataclass(frozen=True)
class Note:
    """One decision of a bot, as the job wrote it."""
    time: float
    kind: int
    code: int
    other: int
    player: int
    a: float
    b: float
    x: int
    y: int
    z: int
    c: int


# Text of each note kind of trace.h. `o` is the name of the other player.
_TEXT = {
    1: lambda n, o: f"map surveyed: {n.a:.0f} floor pieces, {n.c} places to go",
    2: lambda n, o: (f"spawned in team {n.code} at {_WHERE.format(n)}, skill {n.a:.0f}, health {n.c}"
                     + (f", {DEPOT_BOTS[int(n.b) - 1].upper()} bought by {o}" if n.b else "")),
    3: lambda n, o: f"left or died near {_WHERE.format(n)}",
    4: lambda n, o: (f"sees {o} at {n.a:.0f}{', face to face' if n.code else ''}: fires in {n.b * 1000:.0f} ms, "
                     f"{n.c} warning shots"),
    5: lambda n, o: f"lost sight of {o}",
    6: lambda n, o: f"forgets {o}, out of sight for {n.a:.1f} s",
    7: lambda n, o: (f"hit by {o} for {n.code} from {n.a:.0f}"
                     f"{', turns to the attacker' if n.c else ''}"),
    9: lambda n, o: f"warning shot, aimed {n.a / 182.04:+.1f} degrees beside the target",
    10: lambda n, o: f"opens fire {n.a * 1000:.0f} ms after the sighting",
    11: lambda n, o: (f"walks to {_WHERE.format(n)}, {n.a:.0f} away: {_plan(n)}"
                      + {1: f" to place {n.c}", 2: f", lost the enemy {n.b:.1f} s ago" if n.b >= 0 else ", hit from there",
                         4: f", heard shots {n.b:.0f} away", 7: f", owner {n.b:.0f} away"}.get(n.code, "")),
    12: lambda n, o: f"reached the {_plan(n)} goal after {n.a:.1f} s",
    13: lambda n, o: f"gives up the {_plan(n)} goal {_WHERE.format(n)}, {n.a:.0f} left after {n.b:.1f} s",
    14: lambda n, o: f"no path to the {_plan(n)} goal {_WHERE.format(n)}, {n.a:.0f} away",
    15: lambda n, o: f"stuck at {_WHERE.format(n)}, step {n.code}",
    16: lambda n, o: f"walked {n.a:.0f} without getting further than {n.b:.0f} from {_WHERE.format(n)} ({_plan(n)})",
    17: lambda n, o: (f"{'passes a known snag to' if n.code else 'could not walk, placed at'} {_WHERE.format(n)}, "
                      f"{n.a:.0f} away"),
    18: lambda n, o: "reached the game's limit of path errors",
    19: lambda n, o: (f"steps around a corner by {_WHERE.format(n)}" if n.code > 1 else
                      f"sidesteps to {_WHERE.format(n)}, enemy at {n.a:.0f}"),
    20: lambda n, o: f"holds {'crouched' if n.code else 'standing'} for {n.b:.1f} s, enemy at {n.a:.0f}",
    21: lambda n, o: "crouches" if n.code else "stands up",
    22: lambda n, o: (f"a wall stops the bullets at {o}, {n.a:.0f} away: "
                      + (f"moves to {_WHERE.format(n)}" if n.code else "no better spot, walks there")),
    23: lambda n, o: f"reloads, {n.c} rounds left",
    24: lambda n, o: f"switches weapon to slot {n.code}, enemy at {n.a:.0f}",
    25: lambda n, o: (f"throws the {'frag' if n.c else 'flash'}, {n.a:.0f} away, should go off at {_WHERE.format(n)}, "
                      f"{n.b:.0f} beside the spot" if n.code == 1 else "finds no throw" if n.code else f"takes a {'frag' if n.b else 'flash'}"
                     + f" for {_WHERE.format(n)}, {n.a:.0f} away"
                     + ("", ": the enemy went around a corner", ": the enemy hides there", ": a group",
                        ": enemies on the point", ": about to enter, an enemy may wait there",
                        ": about to enter the middle of the map")[min(n.c, 6)]),
    26: lambda n, o: f"knifes {o} at {n.a:.0f}",
    27: lambda n, o: f"cannot reach {o} at {n.a:.0f}: stands and fires bursts",
    28: lambda n, o: f"objective: {('leaves', 'goes to', 'arrived at', 'defends', 'gives up')[min(n.code, 4)]} {_WHERE.format(n)}",
    29: lambda n, o: f"{'starts' if n.code else 'stops'} sprinting, stamina {n.a:.0f}",
    30: lambda n, o: f"jumps in a close fight, enemy at {n.a:.0f}" if n.code else "jumps over an obstacle",
    31: lambda n, o: (f"behavior {_DOING[n.code & 15]} -> {_DOING[n.code >> 4]}, {n.a:.2f} s after the last order, "
                      f"path errors {n.b:.0f}, walk flags {n.c & 255:#04x}, move state {n.c >> 8}"),
    34: lambda n, o: "blinded by a flash grenade" if n.code else "sees again",
    35: lambda n, o: f"runs from a grenade {n.a:.0f} away to {_WHERE.format(n)}",
    36: lambda n, o: f"stands guard {n.a:.0f} from its owner",
    37: lambda n, o: f"helps its owner against {o}, {n.a:.0f} away",
}



def _tick(base: int) -> bytes:
    payload = _bot_bundle.load_package()
    count, = struct.unpack_from("<H", payload)
    refs = struct.unpack_from(f"<{count}H", payload, 2)
    job = bytearray(payload[2 + 2 * count:])
    if not 16 < len(job) <= BOT_STATE - BOT_TICK or job[0] != 0xe9:
        raise ValueError("invalid Better Bots tick build")
    for pos in refs:
        offset, = struct.unpack_from("<I", job, pos)
        if not 16 <= offset < len(job):
            raise ValueError("invalid Better Bots literal")
        struct.pack_into("<I", job, pos, base + BOT_TICK + offset)
    return bytes(job)


class BetterBots:
    def __init__(self, engine: Engine, exe: Path):
        from ..clientpack import KNOWN_EXE_SHA256, sha256

        if not engine.bot_slot:
            raise RuntimeError("no dedicated bot slot")
        if sha256(exe) != KNOWN_EXE_SHA256:
            raise RuntimeError("Better Bots requires the stock v1.40 dedicated executable")
        self.engine = engine
        self.state = engine.base + BOT_STATE
        engine.proc.write(engine.base + BOT_TICK, _tick(engine.base))
        engine.proc.write(self.state, struct.pack("<4I", _ABI, 0, 0, 0))
        self._read = 0
        frag, self._guns = self._unlockables()
        self._names = engine.proc.alloc(_TEXT_SIZE * len(DEPOT_BOTS))
        self.configure()
        engine.proc.write(engine.base + BOT_LOG + _LOG_FRAG, struct.pack("<I", frag + 1))

    def _unlockables(self) -> tuple[int, dict[str, int]]:
        """Place of FragGear in FoxDataStore_Unlockables.AttachmentProviderArray, which a loadout stores as a byte, and the
        address of the name of each weapon that this game has."""
        proc = self.engine.proc
        objects = Objects(proc)
        store = next((item for item in objects.all() if objects.class_name(item) == "FoxDataStore_Unlockables"
                      and not objects.name(item).startswith("Default__")), 0)
        if not store:
            return -1, {}
        frag = next((index for index, gear in enumerate(proc.tarray(store + 0xF0, 255))
                     if gear and objects.name(gear) == "FragGear"), -1)
        known = {f"{objects.name(item)}_{proc.i32(item + 0x30) - 1}"
                 for presets in (0x144, 0x150) for item in proc.tarray(store + presets, 1000) if item}
        page = proc.alloc(_TEXT_SIZE * len(WEAPONS))
        proc.write(page, b"".join(map(_wide, WEAPONS.values())))
        return frag, {weapon: page + i * _TEXT_SIZE for i, (weapon, name) in enumerate(WEAPONS.items()) if name in known}

    def configure(self, settings: Settings = Settings()) -> None:
        """Takes effect for a bot's behavior values at its next spawn, for everything else at once."""
        mask = sum(1 << FEATURES.index(name) for name in settings.features)
        log = self.engine.base + BOT_LOG
        self.engine.proc.write(log + 8, struct.pack(f"<I{len(settings.tuning + settings.spans)}f", mask,
                                                       *settings.tuning, *settings.spans))
        self.engine.proc.write(self._names, b"".join(_wide(bot.text()) for bot in settings.depot_bots))
        self.engine.proc.write(log + _LOG_BOUGHT, b"".join(
            bot.pack(self._guns, self._names + i * _TEXT_SIZE) for i, bot in enumerate(settings.depot_bots)))
        self.engine.proc.write(log, struct.pack("<I", int(settings.trace)))

    def compare(self, rival=()) -> None:
        """Gives team 1 another set of features, so that one match shows which set plays better. Empty ends it."""
        mask = sum(1 << FEATURES.index(name) for name in rival)
        self.engine.proc.write(self.engine.base + BOT_LOG + _LOG_RIVAL, struct.pack("<I", mask))

    def notes(self) -> list[Note]:
        """Notes written since the last call. The ring holds the last 2037."""
        proc, log = self.engine.proc, self.engine.base + BOT_LOG
        with proc.strict_reads():
            written = proc.u32(log + 4)
            count = min((written - self._read) & 0xFFFFFFFF, _NOTE_COUNT)
            if not count:
                return []
            page = proc.read(log + _LOG_HEAD, _NOTE.size * _NOTE_COUNT)
        self._read = written
        out = []
        for i in range(written - count, written):
            t, kind, code, other, player, a, b, x, y, z, _, c = _NOTE.unpack_from(page, i % _NOTE_COUNT * _NOTE.size)
            out.append(Note(t, kind, code, other, player, a, b, x, y, z, c))
        return out

    @staticmethod
    def text(note: Note, names: dict[int, str]) -> str:
        """One log line. `names` maps PRI.PlayerID to the player name."""
        describe = _TEXT.get(note.kind)
        who = names.get(note.player, f"#{note.player}") if note.player >= 0 else "match"
        other = names.get(note.other, f"#{note.other}" if note.other >= 0 else "an enemy")
        return f"{note.time:9.2f}  {who:<12} {describe(note, other) if describe else f'note {note.kind}'}"

    def set_difficulty(self, difficulty: str) -> str:
        index = PRESETS.index(difficulty.lower())
        engine = self.engine
        # This is a normal mailbox job; it runs *before* the optional tick.
        # Commit the new preset, clean up the prior one and gate future ticks in one game frame.
        code = (b"\xc7\x05" + _p(self.state + 4) + _p(index)
                + b"\x68" + _p(self.state) + b"\xb8" + _p(engine.base + BOT_TICK)
                + b"\xff\xd0\x83\xc4\x04"
                + b"\xa1" + _p(self.state + 8) + b"\xa3" + _p(engine.base + BOT_ENABLED) + b"\xc3")
        engine.run(code, timeout=5)
        with engine.proc.strict_reads():
            abi, requested, active, error = struct.unpack("<4I", engine.proc.read(self.state, 16))
        if (abi, requested, active, error) != (_ABI, index, index, 0):
            reason = _CHECKS.get(error, "invalid game-thread acknowledgement")
            raise RuntimeError(f"v1.40 bot startup refused: check={error} ({reason}), "
                               f"requested={requested}, active={active}")
        return PRESETS[active]
