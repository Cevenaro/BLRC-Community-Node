"""Reading UE3 objects out of a BLR.exe process.

UObject: Outer +0x28, Name index +0x2C, Class +0x34. UProperty: Offset +0x60; UBoolProperty: BitMask +0x70.
Property offsets are the same for every process of this exe, so they are resolved once by scanning GObjects and
cached in a JSON file.
"""
from __future__ import annotations

import json
import struct
from pathlib import Path

from .engine import GNAMES, GOBJECTS
from .mutators import PROPERTIES as MUTATOR_PROPERTIES
from .win32 import Process

OUTER, NAME, CLASS = 0x28, 0x2C, 0x34
PROPERTY_OFFSET, BOOL_MASK = 0x60, 0x70

# (owner class, property, required) the agent reads.
PROPERTIES = [
    ("WorldInfo", "Game", True), ("WorldInfo", "GRI", True),
    # Dedicated ProcessServerTravel leaves this alone, so the map never actually changes and the client
    # is told to travel into a server that is still on the finished match.
    ("WorldInfo", "NextSwitchCountdown", False),
    ("WorldInfo", "bTournamentMode", False),
    ("GameInfo", "AccessControl", True), ("GameInfo", "MaxPlayers", True), ("GameInfo", "OnlineSub", True),
    ("FoxGame", "bGameEnded", False),
    ("FoxGame", "bForceTournamentMode", False),
    ("GameReplicationInfo", "PRIArray", True), ("GameReplicationInfo", "bMatchIsOver", True),
    ("GameReplicationInfo", "Winner", True), ("GameReplicationInfo", "ElapsedTime", True),
    ("GameReplicationInfo", "RemainingTime", True), ("GameReplicationInfo", "TimeLimit", True),
    ("GameReplicationInfo", "GoalScore", True), ("GameReplicationInfo", "bMatchHasBegun", False),
    ("PlayerReplicationInfo", "PlayerName", True), ("PlayerReplicationInfo", "UniqueId", True),
    ("PlayerReplicationInfo", "PlayerID", True),
    ("PlayerReplicationInfo", "Score", True), ("PlayerReplicationInfo", "Deaths", True),
    ("PlayerReplicationInfo", "Kills", True), ("PlayerReplicationInfo", "Team", True),
    ("PlayerReplicationInfo", "bBot", True), ("PlayerReplicationInfo", "bOnlySpectator", False),
    ("PlayerReplicationInfo", "bIsInactive", False),
    ("PlayerReplicationInfo", "StartTime", False),
    ("FoxPRI", "Assists", False),
    ("FoxPRI", "TotalExperienceGainedThroughRounds", False),
    ("FoxPRI", "MatchEndExperience", False),
    ("FoxPRI", "BonusExperience", False),
    ("FoxPRI", "CurrentGamePoints", False),
    ("FoxPRI", "BonusGP", False),
    ("FoxPRI", "bOnWinningTeam", False),
    ("FoxPRI", "ScorePlacement", False),
    ("FoxPRI", "TotalKills", False),
    ("FoxPRI", "TotalDeaths", False),
    ("FoxPRI", "Suicides", False),
    ("FoxPRI", "PlayerStatsManager", False),
    ("FoxPRI", "WeaponUsageStats", False),
    ("FoxPRI", "GameTypeStats", False),
    ("FoxPRI", "DepotUsageStats", False),
    ("FoxPRI", "KillStreak", False),
    ("FoxPRI", "NumFlagCaptures", False),
    ("FoxPRI", "NumPointCaptures", False),
    ("FoxPRI", "NumGameCaptures", False),
    ("FoxPRI", "NumGamesTagCollected", False),
    ("ZeStatsManager", "StatsArray", False),
    ("OnlineStatsWrite", "Properties", False),
    ("OnlineStatsWrite", "StatNameToStatIdMapping", False),
    ("ZeOnlineStatsWrite", "bIsActive", False),
    ("FoxOnlineStatsWriteWeaponUse", "WeaponClass", False),
    ("FoxOnlineStatsWriteGameTypeBase", "GameTypeName", False),
    ("FoxWeapon", "ShortName", False),
    ("FoxGRI", "FirstPlaceID", False),
    ("FoxGRI", "SecondPlaceID", False),
    ("FoxGRI", "ThirdPlaceID", False),
    ("FoxGRI", "PrivateMatchXPModifier", False),
    ("FoxGRI", "AntiCheatDisabledXPModifier", False),
    ("FoxGameMP_TDM", "WinningTeamIndex", False),
    ("Actor", "Owner", True),
    ("Controller", "Pawn", False),
    ("Pawn", "Health", False),
    ("Pawn", "LastHitBy", False),
    ("GamePawn", "bLastHitWasHeadShot", False),
    ("FoxPawn", "MyFoxWeapon", False),
    # Client connections. A finished match's scoreboard can mark every PRI inactive while the player is
    # still connected; reloading then ("Match has ended") dumps them to the lobby.
    ("NetDriver", "ClientConnections", False),
    ("TeamInfo", "TeamIndex", True),
    # Intermission countdown the scoreboard draws, and the two maps it says are next.
    # GameStatus / GameFlow are the persistent-world state machine (1 intermission, 2 pregame,
    # 3 playing, 4 round end). NextGameClass is the class ChangeGameType spawns.
    ("FoxGRI", "MenuTimeRemaining", False),
    ("FoxGRI", "NextMapIndex", False),
    ("FoxGRI", "NextNextMapIndex", False),
    ("FoxGRI", "GameStatus", False),
    ("FoxGRI", "GameFlow", False),
    ("FoxGRI", "NextGameClass", False),
    ("FoxGRI", "MenuItemsDataStore", False),
    ("FoxDataStore_MenuItems", "MapProviders", False),
    ("FoxDataProvider_MapInfo", "MapName", False),
    ("WorldInfo", "StreamingLevels", False),
    ("LevelStreaming", "PackageName", False),
    ("FoxIntermission", "MinRequiredPlayersToStart", False),
    ("FoxIntermission", "PlayerWaitTimer", False),
    ("FoxIntermission", "bMatchCountdownStarted", False),
    ("Actor", "bNetDirty", False),
    *((owner, prop, False) for owner, prop in MUTATOR_PROPERTIES),
]
FUNCTIONS = [
    "RefreshDLC",
    "KickPlayer",
    "ReadBasicProfileForPlayer",
    "ProcessServerTravel",
    "DelayedBeginRoundEnd",
    "StartMatch",
    "EndGameLobby",
]


class Names:
    def __init__(self, proc: Process):
        self.proc = proc
        self._cache: dict[int, str | None] = {}
        self._table: bytes = b""

    def _load(self) -> None:
        data, num = struct.unpack("<II", self.proc.read(GNAMES, 8))
        self._table = self.proc.read(data, num * 4)

    def __getitem__(self, index: int) -> str | None:
        if index in self._cache:
            return self._cache[index]
        if not 0 <= index < len(self._table) // 4:
            self._load()
            if not 0 <= index < len(self._table) // 4:
                return None
        entry = struct.unpack_from("<I", self._table, index * 4)[0]
        name = None
        if entry:
            raw = self.proc.read(entry, 0x50)
            if len(raw) >= 0x10:
                flags = struct.unpack_from("<i", raw, 8)[0]
                body = raw[0x10:]
                name = body.decode("utf-16-le", "ignore").split("\0")[0] if flags & 1 else \
                    body.split(b"\0")[0].decode("latin-1")
        self._cache[index] = name
        return name

    def find(self, wanted: set[str]) -> dict[str, int]:
        self._load()
        found = {}
        for i in range(len(self._table) // 4):
            n = self[i]
            if n in wanted and n not in found:
                found[n] = i
                if len(found) == len(wanted):
                    break
        return found


class Objects:
    def __init__(self, proc: Process):
        self.proc = proc
        self.names = Names(proc)

    def name(self, obj: int) -> str:
        return (self.names[self.proc.i32(obj + NAME)] or "") if obj else ""

    def class_name(self, obj: int) -> str:
        return self.name(self.proc.u32(obj + CLASS)) if obj else ""

    def outer_name(self, obj: int) -> str:
        return self.name(self.proc.u32(obj + OUTER)) if obj else ""

    def all(self) -> list[int]:
        data, num = struct.unpack("<II", self.proc.read(GOBJECTS, 8))
        raw = self.proc.read(data, num * 4)
        return [p for p in struct.unpack(f"<{len(raw) // 4}I", raw) if p]


class Layout:
    """Property offsets / bool masks by (class, property) and FName indices of the functions the jobs call."""

    def __init__(self, offsets: dict[str, list[int]], names: dict[str, int]):
        self.offsets = offsets
        self.names = names

    def off(self, cls: str, prop: str) -> int | None:
        entry = self.offsets.get(f"{cls}.{prop}")
        return entry[0] if entry else None

    def mask(self, cls: str, prop: str) -> int:
        entry = self.offsets.get(f"{cls}.{prop}")
        return entry[1] if entry else 0

    @classmethod
    def resolve(cls, proc: Process, cache: Path) -> "Layout":
        if cache.exists():
            raw = json.loads(cache.read_text(encoding="utf-8"))
            # `searched` = every property the scan that wrote the cache looked for. A cache from before a property
            # was added to PROPERTIES (e.g. bIsInactive) never contains it, so it must be rescanned.
            current = sorted(f"{c}.{p}" for c, p, _ in PROPERTIES)
            if (raw.get("searched") == current
                    and all(f"{c}.{p}" in raw["offsets"] for c, p, required in PROPERTIES if required)):
                # Property offsets are fixed by the binary, but FName indices are not: they differ between boots
                # (calling a stale index crashed the server), so the names are always looked up fresh.
                names = Objects(proc).names.find(set(FUNCTIONS))
                if len(names) == len(FUNCTIONS):
                    return cls(raw["offsets"], names)
        objects = Objects(proc)
        wanted = objects.names.find({p for _, p, _ in PROPERTIES})
        by_index = {i: n for n, i in wanted.items()}
        pairs = {(c, p) for c, p, _ in PROPERTIES}
        owners = {}
        for obj in objects.all():
            n = by_index.get(proc.i32(obj + NAME))
            if n is None:
                continue
            owner = objects.outer_name(obj)
            if (owner, n) in pairs:
                kind = objects.class_name(obj)
                mask = proc.u32(obj + BOOL_MASK) if kind == "BoolProperty" else 0
                owners[f"{owner}.{n}"] = [proc.u32(obj + PROPERTY_OFFSET), mask]
        missing = [f"{c}.{p}" for c, p, required in PROPERTIES if required and f"{c}.{p}" not in owners]
        if missing:
            raise RuntimeError(f"properties not found: {', '.join(missing)}")
        names = objects.names.find(set(FUNCTIONS))
        if len(names) != len(FUNCTIONS):
            raise RuntimeError(f"names not found: {set(FUNCTIONS) - set(names)}")
        from ..fsutil import atomic_write
        atomic_write(cache, json.dumps({"offsets": owners, "names": names,
                                        "searched": sorted(f"{c}.{p}" for c, p, _ in PROPERTIES)}, indent=1))
        return cls(owners, names)
