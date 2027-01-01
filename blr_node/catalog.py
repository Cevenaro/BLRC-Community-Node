"""Map and game mode tables as the v1.40 client indexes them, with verified sublevel/actor compatibility.

The server browser turns MapIndex / GameIndex into names through FoxDataStore_MenuItems.MapProviders and
GameModeProviders, whose order was read from a running client (DLC map providers included).
Map x GameMode compatibility was verified against FoxDataStore_MenuItems.GetGameTypeLevelStreamNames in
FoxGame.upk and all cooked map/sublevel .upk packages in Live/FoxGame/.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import gcd

STANDARD_PVP_MODES: tuple[str, ...] = ("DM", "TDM", "CTDM", "KC", "CP", "TKOTH", "CTF", "SND", "LTS", "LMS")
NETWAR_PVP_MODES: tuple[str, ...] = (*STANDARD_PVP_MODES, "EOTS")
NO_SND_PVP_MODES: tuple[str, ...] = ("DM", "TDM", "CTDM", "KC", "CP", "TKOTH", "CTF", "LTS", "LMS")
NO_KOTH_PVP_MODES: tuple[str, ...] = ("DM", "TDM", "CTDM", "KC", "CP", "CTF", "SND", "LTS", "LMS")
OBJECTIVE_LIGHT_PVP_MODES: tuple[str, ...] = ("DM", "TDM", "CTDM", "KC", "CP", "TKOTH", "LTS", "LMS")


@dataclass(frozen=True)
class MapInfo:
    index: int
    provider: str
    package: str  # FoxDataProvider_MapInfo.MapName: the level package the server loads
    name: str
    supported_modes: tuple[str, ...] = STANDARD_PVP_MODES
    category: str = "core"  # core, competitive, siege, coop, variant, ported
    filtered: bool = False  # True if listed in PCConsole-FoxGame.ini FilteredMapProviders
    note: str = ""


@dataclass(frozen=True)
class GameMode:
    index: int
    provider: str
    game_class: str
    abbreviation: str
    display_name: str = ""
    default_goal_score: int = 0
    default_time_limit: int = 10
    recommended_max_players: int = 16
    recommended_bots: int = 0
    description: str = ""


MAPS = [MapInfo(*m) for m in (
    (0, "Offshore", "OffShore", "OffShore", NETWAR_PVP_MODES, "core", False, "Supports NetWar (Offshore_Netwar.upk)"),
    (1, "Deadlock", "Deadlock", "Deadlock", STANDARD_PVP_MODES, "core", False, ""),
    (2, "Piledriver", "Piledriver1", "Piledriver", STANDARD_PVP_MODES, "core", False, ""),
    (3, "COMP_Piledriver", "COMP_Piledriver", "Competitive Piledriver", STANDARD_PVP_MODES, "competitive", True, "4v4 competitive layout"),
    (4, "HeavyMetal", "HeavyMetal", "Heavy Metal", STANDARD_PVP_MODES, "core", False, ""),
    (5, "COMP_HeavyMetal", "COMP_HeavyMetal", "Competitive Heavy Metal", STANDARD_PVP_MODES, "competitive", True, "4v4 competitive layout"),
    (6, "Vertigo", "Vertigo", "Vertigo", STANDARD_PVP_MODES, "core", False, ""),
    (7, "Containment", "Containment", "Containment", NETWAR_PVP_MODES, "core", False, "Supports NetWar (Containment_EOS.upk)"),
    (8, "Vortex", "Vortex", "Vortex", STANDARD_PVP_MODES, "core", False, ""),
    (9, "HeloDeck", "HeloDeck", "HeloDeck", STANDARD_PVP_MODES, "core", False, ""),
    (10, "SeaPort", "SeaPort", "SeaPort", STANDARD_PVP_MODES, "core", False, ""),
    (11, "Nuken", "Nuken", "Nuken", ("PL",), "siege", False, "Siege / Payload exclusive (Scorpion Tank)"),
    (12, "COMP_Nuken", "COMP_Nuken", "Competitive Nuken", NO_SND_PVP_MODES, "competitive", True, "4v4 layout; no Search & Destroy sublevel"),
    (13, "Decay", "Decay", "Decay", STANDARD_PVP_MODES, "core", False, ""),
    (14, "Evac", "Evac", "Evac", STANDARD_PVP_MODES, "core", False, ""),
    (15, "Trench", "Trench", "Trench", STANDARD_PVP_MODES, "core", False, ""),
    (16, "Metro", "Metro", "Metro", STANDARD_PVP_MODES, "core", False, ""),
    (17, "Centre", "Centre", "Centre", ("OS",), "coop", False, "4-player Onslaught co-op exclusive"),
    (18, "Shelter", "Shelter", "Shelter", ("OS",), "coop", True, "Dev-filtered Onslaught co-op map"),
    (19, "Safehold", "Safehold", "Safehold", STANDARD_PVP_MODES, "core", False, ""),
    (20, "Deadlock_D", "Deadlock_dest", "Deadlock D", STANDARD_PVP_MODES, "variant", True, "Destroyed visual variant"),
    (21, "Piledriver_Dest", "Piledriver1_Dest", "Piledriver Destroyed", STANDARD_PVP_MODES, "variant", True, "Destroyed visual variant"),
    (22, "Dropzone", "Dropzone2", "Dropzone", STANDARD_PVP_MODES, "core", False, ""),
    (23, "Slumlord", "Slumlord", "Slumlord", STANDARD_PVP_MODES, "core", False, ""),
    (24, "Outpost", "Outpost", "Outpost", NO_KOTH_PVP_MODES, "ported", False, "Ported from 3.02. No King of the Hill sublevel."),
    (25, "Convoy", "Convoy", "Convoy", STANDARD_PVP_MODES, "ported", False, "Ported from 3.02"),
    (26, "Rig", "Rig", "Rig", NO_SND_PVP_MODES, "ported", False, "Ported from 3.02. No Search & Destroy sublevel."),
    (27, "Crashsite", "Crashsite", "Crashsite", OBJECTIVE_LIGHT_PVP_MODES, "ported", False, "Ported from 3.02. No CTF or Search & Destroy sublevel."),
    (28, "DeathMetal", "DeathMetal", "DeathMetal", ("OS",), "coop", False, "Ported from 3.02. Onslaught co-op."),
    (29, "Lockdown", "Lockdown", "Lockdown", ("OS",), "coop", False, "Ported from 3.02. Onslaught co-op."),
    (30, "Terminus", "Terminus", "Terminus", ("OS",), "coop", False, "Ported from 3.02. Onslaught co-op."),
)]

MODES = [GameMode(*m) for m in (
    (0, "DeathMatch", "FoxGame.FoxGameMP_DM", "DM", "Deathmatch", 4000, 10, 12, 0, "Free-for-all; first to 4,000 XP"),
    (1, "TeamDeathMatch", "FoxGame.FoxGameMP_TDM", "TDM", "Team Deathmatch", 75, 10, 16, 0, "Two teams; kills score points"),
    (2, "ControlPoint", "FoxGame.FoxGameMP_CP", "CP", "Domination", 1000, 15, 16, 0, "Capture and hold control nodes"),
    (3, "KingOfTheHill", "FoxGame.FoxGameMP_TKOTH", "TKOTH", "King of the Hill", 250, 15, 16, 0, "Capture rotating active hills"),
    (4, "CaptureTheFlag", "FoxGame.FoxGameMP_CTF", "CTF", "Capture the Flag", 3, 10, 16, 0, "2-round flag capture with team swap"),
    (5, "CompetitiveTDM", "FoxGame.FoxGameMP_CTDM", "CTDM", "Competitive TDM", 75, 10, 8, 0, "Clan / 4v4 Team Deathmatch"),
    (6, "EyeOfTheStorm", "FoxGame.FoxGameMP_EOTS", "EOTS", "NetWar", 1000, 15, 16, 0, "4 data nodes + central flag (OffShore & Containment)"),
    (7, "Payload", "FoxGame.FoxGameMP_PL", "PL", "Siege (Payload)", 0, 10, 16, 0, "2-round Scorpion Tank escort (Nuken only)"),
    (8, "KillConfirmed", "FoxGame.FoxGameMP_KC", "KC", "Kill Confirmed", 50, 10, 16, 0, "Collect enemy dog tags to confirm kills"),
    (9, "Onslaught", "FoxGame.FoxGameMP_OS", "OS", "Onslaught (Co-op)", 10, 0, 4, 0, "4-player 10-wave AI co-op survival (Centre / Shelter)"),
    (10, "SearchAndDestroy", "FoxGame.FoxGameMP_SND", "SND", "Search & Destroy", 4, 2, 16, 0, "Single-life bomb plant & defuse rounds"),
    (11, "LastTeamStanding", "FoxGame.FoxGameMP_LTS", "LTS", "Last Team Standing", 4, 3, 16, 0, "Single-life team elimination rounds"),
    (12, "LastManStanding", "FoxGame.FoxGameMP_LMS", "LMS", "Last Man Standing", 10, 5, 12, 0, "Single-life free-for-all elimination"),
)]

# Maps found in FoxGame/DLC/PCConsole, filled by custom_maps. The live index of one comes from the running game.
CUSTOM_MAPS: list[MapInfo] = []

CORE_PVP_PACKAGES: list[str] = [m.package for m in MAPS if m.category == "core"]

# Exact [Section FoxDataProvider_Playlist] names present inside v1.40 FoxPlaylists.ini.
STOCK_PLAYLISTS: tuple[str, ...] = (
    "DM", "TDM", "DOM", "KOTH", "CTF", "Netwar", "Siege",
    "DM_BigMaps", "TDM_Noob", "TDM_Veteran", "TDM_Elite", "TDM_Extended",
    "DOM_Extended", "SmallTDM", "BigTDM",
)

ROTATION_PRESETS: tuple[dict, ...] = (
    {
        "id": "tdm_core",
        "label": "Standard TDM",
        "kind": "single",
        "mode": "TDM",
        "maps": CORE_PVP_PACKAGES,
        "max_players": 16,
        "bots": 0,
    },
    {
        "id": "dm_pure",
        "label": "Pure DM",
        "kind": "single",
        "mode": "DM",
        "maps": ["HeloDeck", "Deadlock", "Piledriver1", "HeavyMetal", "Vertigo", "Containment", "SeaPort", "Metro", "Dropzone2", "Slumlord"],
        "max_players": 12,
        "bots": 0,
    },
    {
        "id": "kc_core",
        "label": "Kill Confirmed",
        "kind": "single",
        "mode": "KC",
        "maps": ["HeloDeck", "Metro", "Safehold", "Deadlock", "Vertigo", "Containment", "Trench", "Dropzone2", "Slumlord"],
        "max_players": 16,
        "bots": 0,
    },
    {
        "id": "dom_core",
        "label": "Domination",
        "kind": "single",
        "mode": "CP",
        "maps": ["Deadlock", "Piledriver1", "HeavyMetal", "Vertigo", "Containment", "Vortex", "HeloDeck", "SeaPort", "Metro", "Trench"],
        "max_players": 16,
        "bots": 0,
    },
    {
        "id": "koth_core",
        "label": "King of the Hill",
        "kind": "single",
        "mode": "TKOTH",
        "maps": ["HeloDeck", "Metro", "Vertigo", "Deadlock", "Containment", "Decay", "Evac", "Safehold", "Dropzone2"],
        "max_players": 16,
        "bots": 0,
    },
    {
        "id": "ctf_core",
        "label": "Capture the Flag",
        "kind": "single",
        "mode": "CTF",
        "maps": ["HeloDeck", "Deadlock", "HeavyMetal", "Vertigo", "Containment", "Vortex", "SeaPort", "Metro", "Safehold"],
        "max_players": 16,
        "bots": 0,
    },
    {
        "id": "snd_tactical",
        "label": "Search & Destroy",
        "kind": "single",
        "mode": "SND",
        "maps": ["Dropzone2", "Metro", "Safehold", "Slumlord", "Deadlock", "HeloDeck", "Vertigo", "Decay", "Evac"],
        "max_players": 16,
        "bots": 0,
    },
    {
        "id": "netwar",
        "label": "NetWar",
        "kind": "single",
        "mode": "EOTS",
        "maps": ["OffShore", "Containment"],
        "max_players": 16,
        "bots": 0,
    },
    {
        "id": "siege",
        "label": "Siege (Payload)",
        "kind": "single",
        "mode": "PL",
        "maps": ["Nuken"],
        "max_players": 16,
        "bots": 0,
    },
    {
        "id": "onslaught",
        "label": "Onslaught Co-op",
        "kind": "single",
        "mode": "OS",
        "maps": ["Centre"],
        "max_players": 4,
        "min_players": 1,
        "bots": 0,
    },
    {
        "id": "comp_4v4",
        "label": "Competitive 4v4",
        "kind": "single",
        "mode": "CTDM",
        "maps": ["COMP_Piledriver", "COMP_HeavyMetal", "COMP_Nuken"],
        "max_players": 8,
        "bots": 0,
    },
    {
        "id": "objective_mix",
        "label": "Objective Variety (Mixed)",
        "kind": "queue",
        "maps": ["OffShore", "HeloDeck", "Metro", "Safehold", "Containment", "Nuken", "Vertigo", "Dropzone2"],
        "modes": ["EOTS", "TKOTH", "CP", "KC", "EOTS", "PL", "CTF", "SND"],
        "max_players": 16,
        "bots": 0,
    },
)

MODE_ALIASES = {
    "dom": "CP",
    "domination": "CP",
    "koth": "TKOTH",
    "netwar": "EOTS",
    "nw": "EOTS",
    "eos": "EOTS",
    "siege": "PL",
    "s&d": "SND",
    "s+d": "SND",
}


def all_maps() -> list[MapInfo]:
    """The maps of the game first: a custom map never hides one of them."""
    return [*MAPS, *CUSTOM_MAPS]


def map_by_index(index: int | None) -> MapInfo | None:
    if index is None:
        return None
    return next((m for m in MAPS if m.index == int(index)), None)


def find_map(name: str) -> MapInfo | None:
    """By level package, provider or display name, case-insensitive."""
    lowered = (name or "").strip().lower()
    if not lowered:
        return None
    return next((m for m in all_maps() if lowered in (m.package.lower(), m.provider.lower(), m.name.lower())), None)


def find_mode(name: str) -> GameMode | None:
    """By abbreviation (TDM), alias (DOM/NetWar/Siege), provider, display name, or game class."""
    lowered = (name or "").strip().lower()
    if not lowered:
        return None
    if lowered in MODE_ALIASES:
        lowered = MODE_ALIASES[lowered].lower()
    return next(
        (g for g in MODES if lowered in (
            g.abbreviation.lower(),
            g.provider.lower(),
            g.display_name.lower(),
            g.game_class.lower(),
            g.game_class.split(".")[-1].lower(),
        )),
        None,
    )


def is_compatible(map_name: str, mode_name: str) -> bool:
    """True when `map_name` contains the sublevels/objective actors required by `mode_name`."""
    m, g = find_map(map_name), find_mode(mode_name)
    if m is None or g is None:
        return False
    return g.abbreviation in m.supported_modes


def compatible_maps_for_mode(mode_name: str, *, include_filtered: bool = True) -> list[MapInfo]:
    g = find_mode(mode_name)
    if g is None:
        return []
    return [m for m in all_maps() if g.abbreviation in m.supported_modes and (include_filtered or not m.filtered)]


def compatible_modes_for_map(map_name: str) -> list[GameMode]:
    m = find_map(map_name)
    if m is None:
        return []
    return [g for g in MODES if g.abbreviation in m.supported_modes]


def validate_rotation(
    maps: list[str],
    modes: list[str],
    playlist: str = "",
    *,
    repeat_maps: bool = True,
    repeat_modes: bool = True,
) -> None:
    """Raises ValueError if any map/mode is unknown or if the rotation visits an incompatible (map, mode) pair."""
    if not maps:
        raise ValueError("at least one map is required")
    if not modes:
        raise ValueError("at least one game mode is required")
    resolved_maps: list[MapInfo] = []
    for name in maps:
        m = find_map(name)
        if m is None:
            raise ValueError(f"unknown map {name!r}")
        resolved_maps.append(m)
    resolved_modes: list[GameMode] = []
    for name in modes:
        g = find_mode(name)
        if g is None:
            raise ValueError(f"unknown game mode {name!r}")
        resolved_modes.append(g)

    if (playlist or "").strip():
        # Engine playlist controls subsequent rotation; still verify initial boot pair is compatible.
        m0, g0 = resolved_maps[0], resolved_modes[0]
        if g0.abbreviation not in m0.supported_modes:
            allowed = ", ".join(m0.supported_modes)
            raise ValueError(
                f"{m0.name} does not support {g0.display_name or g0.abbreviation} ({g0.abbreviation}); "
                f"compatible modes for {m0.name}: {allowed}"
            )
        return

    # Walk all reachable pairs in the rotation cycle.
    n_m, n_g = len(resolved_maps), len(resolved_modes)
    lcm_steps = (n_m * n_g) // gcd(n_m, n_g)
    max_steps = max(lcm_steps, n_m, n_g)
    mi, gi = 0, 0
    seen: set[tuple[int, int]] = set()
    for _ in range(max_steps + 1):
        if (mi, gi) in seen:
            break
        seen.add((mi, gi))
        m_cur, g_cur = resolved_maps[mi], resolved_modes[gi]
        if g_cur.abbreviation not in m_cur.supported_modes:
            valid_maps = ", ".join(x.name for x in compatible_maps_for_mode(g_cur.abbreviation, include_filtered=False)[:6])
            raise ValueError(
                f"{m_cur.name} is not compatible with {g_cur.display_name or g_cur.abbreviation} ({g_cur.abbreviation}). "
                f"Compatible maps for {g_cur.abbreviation}: {valid_maps or 'none'}"
            )
        if n_m > 1:
            mi = 0 if (mi + 1 >= n_m and repeat_maps) else min(mi + 1, n_m - 1)
        if n_g > 1:
            gi = 0 if (gi + 1 >= n_g and repeat_modes) else min(gi + 1, n_g - 1)


def catalog_payload() -> dict:
    """JSON-serializable catalog payload for the node panel and Main Server."""
    return {
        "maps": [
            {
                "package": m.package,
                "name": m.name,
                "provider": m.provider,
                "index": m.index,
                "supported_modes": list(m.supported_modes),
                "category": m.category,
                "filtered": m.filtered,
                "note": m.note,
                **({"approved": m.approved, "folder": m.folder, "reason": m.reason} if m.category == "custom" else {}),
            }
            for m in all_maps()
        ],
        "modes": [
            {
                "value": g.abbreviation,
                "label": g.display_name or g.provider,
                "provider": g.provider,
                "index": g.index,
                "default_goal_score": g.default_goal_score,
                "default_time_limit": g.default_time_limit,
                "recommended_max_players": g.recommended_max_players,
                "recommended_bots": g.recommended_bots,
                "description": g.description,
                "compatible_map_count": len(compatible_maps_for_mode(g.abbreviation)),
            }
            for g in MODES
        ],
        "presets": [dict(p) for p in ROTATION_PRESETS],
        "playlists": list(STOCK_PLAYLISTS),
    }


def _option(value: object) -> str:
    return "".join(c for c in str(value) if c not in "? \"")


ENTRY_MAP = "FoxEntry"


def same_map(a: str, b: str) -> bool:
    """True when two catalog names (package, provider or display) are the same map."""
    left, right = find_map(a), find_map(b)
    if left and right:
        return left.package.lower() == right.package.lower()
    return a.lower() == b.lower()


def launch_options_key(spec) -> tuple:
    """Options baked into the FoxEntry URL that cannot be changed purely via FoxGRI memory steering."""
    return (
        int(spec.max_players),
        int(spec.bots),
        int(spec.goal_score or 0),
        int(spec.time_limit or 0),
        _option(spec.password) if spec.password else "",
        int(getattr(spec, "min_level", 0) or 0),
        int(getattr(spec, "max_level", 0) or 0),
        _option(getattr(spec, "playlist", "") or ""),
    )


def launch_url(spec) -> str:
    """Travel URL for a ServerSpec. The world is always FoxEntry; `spec.map` is the first streamed map."""
    game_map, mode = find_map(spec.map), find_mode(spec.mode)
    if game_map is None:
        raise ValueError(f"unknown map {spec.map!r}")
    if mode is None:
        raise ValueError(f"unknown game mode {spec.mode!r}")
    url = f"{ENTRY_MAP}?Game={mode.game_class}?MaxPlayers={int(spec.max_players)}?NumBots={int(spec.bots)}"
    playlist = getattr(spec, "playlist", "") or ""
    if playlist:
        url += f"?Playlist={_option(playlist)}"
    if spec.goal_score:
        url += f"?GoalScore={int(spec.goal_score)}"
    if spec.time_limit:
        url += f"?TimeLimit={int(spec.time_limit)}"
    if spec.password:
        url += f"?GamePassword={_option(spec.password)}"
    if getattr(spec, "min_level", 0):
        url += f"?MinPlayerLevel={int(spec.min_level)}"
    if getattr(spec, "max_level", 0):
        url += f"?MaxPlayerLevel={int(spec.max_level)}"
    return url
