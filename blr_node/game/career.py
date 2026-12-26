"""Harvest FoxPRI career counters for match reports.

FoxPRI keeps a FoxStatsManager (ZeStatsManager.StatsArray) of ZeOnlineStatsWrite groups:
weapon use, game type, and depot. Each group stores SettingsProperty rows (native stride 0x14).
The career page labels names such as kills_ar_pri_gen; in-memory weapon groups store ShortName
prefixes like pri_rif_aut_ar plus counters named kills / headshots / roundsfired.
"""
from __future__ import annotations

import logging
import struct
from typing import Any

logger = logging.getLogger("blr_node")

# Native SettingsProperty: PropertyId +0, SettingsData +4 (Type +0, Value1 +4, Value2 +8),
# AdvertisementType +0x10, padded to 0x14. Confirmed live on Default__FoxOnlineStatsWrite* CDOs
# and by UOnlineStatsWrite::SetStringStat walking Properties with add ecx, 0x14.
SETTINGS_PROPERTY_STRIDE = 0x14
# The game adds a FoxOnlineStatsWriteFatalityBase group for every kill and every death, so this has to hold a long match.
STATS_GROUP_LIMIT = 4096
# Classes worth reading out of those groups.
_GROUP_CLASSES = ("WeaponUse", "HardsuitUse", "TurretUse", "Depot", "GameType")
PROPERTY_LIMIT = 128
MAPPING_LIMIT = 128
CLASS_DEFAULT_OBJECT = 0x154  # UClass.ClassDefaultObject

SDT_INT32 = 1
SDT_STRING = 4
SDT_FLOAT = 5

# FoxOnlineStatsWriteWeaponUse property ids (v1.40 defaultproperties + AddProperty).
WPN_IDS = {
    0x20000021: "assists",
    0x20000031: "roundsfired",
    0x20000032: "roundsfired",  # ADS rounds count toward shots fired
    0x20000041: "roundshit",
    0x20000042: "roundshit",
    0x20000051: "headshots",
    0x20000052: "headshots",
    0x20000061: "damagedealt",
    0x20000062: "damagedealt",
    0x200000B1: "destroyedequipment",  # grenades and mines
    0x200000B2: "destroyedturrets",
    0x100000C4: "repairs",       # one per repair tick, not an amount
    0x200000D4: "healedamount",  # health points given by the Heal Injector, self heals included
    0x200000D5: "revivals",      # Revival Injectors used on a downed teammate
    0x20000109: "kills",
    0x20000111: "killsbot",      # AI without a scoreboard slot (Onslaught). `kills` leaves these out
    0x20000112: "statprefix",
    0x20000113: "timeplayed",  # TimeUsed seconds
    0x20000114: "deaths",
}

# Game-type and depot ids that the career page already labels.
GENERAL_IDS = {
    0x20000101: "captures",       # CP / CTF
    0x20000102: "timecapturing",  # CP
    0x20000104: "tagscollected",  # KC (same id as CP defensekills; only emitted for gt_kc)
    0x20001000: "depotuses",      # numdepotuses 536875264
    0x20001026: "healthbuys",     # 536875302
    0x20001027: "healthrefill",
    0x20001028: "ammobuys",
    0x20001029: "heavyammobuys",
    0x21000014: "timeplayed",     # GameType TimePlayed 553648148
    0x21000011: "streak",         # kstreak 553648145
    0x21000005: "earnedcp",       # fund_earned_cp 553648133
}

DEPOT_CP_IDS = (0x20001021, 0x20001022, 0x20001023, 0x20001024, 0x20001025)  # slotone..five cp

# ShortName prefix -> career SWF category suffix. Token is the last underscore field
# (pri_rif_aut_ar -> ar + _pri_gen -> kills_ar_pri_gen).
_PREFIX_CATEGORY = {
    "pri": "pri_gen",
    "sec": "sec_gen",
    "gear": "gear_gen",
    "mel": "mel_gen",
    "tac": "tac_gen",
    "dpt": "dpt_gen",
}
_SPECIAL_SHORT = {
    "shotgunpistol": ("sg", "sec_gen"),
    "turret": ("turr", "dpt_gen"),
    "beacon": ("beac", "tac_gen"),
}

_WEAPON_COUNTERS = ("kills", "killsbot", "deaths", "assists", "headshots", "roundsfired", "roundshit", "timeplayed")
# Weapon-group counters that are also reported as one total. The support ones have no per-weapon row.
_SUPPORT_COUNTERS = ("healedamount", "revivals", "repairs", "damagedealt", "destroyedequipment", "destroyedturrets")
_TOTALS = ("headshots", "roundsfired", "roundshit", "killsbot", *_SUPPORT_COUNTERS)
# Game-type counter -> reported name.
_OBJECTIVE_COUNTERS = {
    "attackkills": "attackkills", "defensekills": "defensekills",                      # Domination, King of the Hill
    "grabs": "grabs", "carrierkills": "carrierkills", "returns": "returns",            # Capture the Flag
    "plants": "plants", "def_succ": "defuses",                                         # Search and Destroy
}
_STAT_NAME = __import__("re").compile(r"[a-z][a-z0-9_]{0,63}")


def merge_career(left: dict[str, int] | None, right: dict[str, int] | None) -> dict[str, int]:
    """Keep the larger value of each counter. Match stats only increase."""
    out: dict[str, int] = {}
    for src in (left, right):
        if not src:
            continue
        for key, raw in src.items():
            name = str(key)
            if not _STAT_NAME.fullmatch(name):
                continue
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value > out.get(name, 0):
                out[name] = value
    return out


def weapon_career_suffix(short_name: str) -> str | None:
    """Map FoxWeapon.ShortName / statprefix onto the career SWF suffix (ar_pri_gen)."""
    text = (short_name or "").strip().lower()
    if not text:
        return None
    special = _SPECIAL_SHORT.get(text)
    if special:
        return f"{special[0]}_{special[1]}"
    parts = [p for p in text.split("_") if p]
    if len(parts) < 2:
        return None
    category = _PREFIX_CATEGORY.get(parts[0])
    token = parts[-1]
    if not category or not token.isalnum():
        return None
    return f"{token}_{category}"


def career_from_groups(groups: list[dict[str, Any]], pri_fallback: dict[str, int] | None = None) -> dict[str, int]:
    """Turn harvested stat groups into the career dict Main already accepts."""
    career: dict[str, int] = {}
    sums = dict.fromkeys(_TOTALS, 0)

    def add(name: str, value: int) -> None:
        if value <= 0 or not _STAT_NAME.fullmatch(name):
            return
        career[name] = career.get(name, 0) + value

    for group in groups:
        kind = str(group.get("kind") or "")
        stats: dict[str, Any] = group.get("stats") or {}
        prefix = str(stats.get("statprefix") or group.get("statprefix") or "")
        if kind == "weapon" or (prefix and kind != "gametype"):
            suffix = weapon_career_suffix(prefix)
            for counter in (*_WEAPON_COUNTERS, *_SUPPORT_COUNTERS):
                amount = _as_int(stats.get(counter))
                if amount <= 0:
                    continue
                if counter in sums:
                    sums[counter] += amount
                if suffix and counter in _WEAPON_COUNTERS:
                    add(f"{counter}_{suffix}", amount)
            continue
        if kind == "depot":
            add("depotuses", _as_int(stats.get("depotuses") or stats.get("numdepotuses")))
            for key in ("healthbuys", "healthrefill", "ammobuys", "heavyammobuys"):
                add(key, _as_int(stats.get(key)))
            spent = _as_int(stats.get("cpspent"))
            if spent <= 0:
                spent = sum(_as_int(stats.get(k)) for k in (
                    "slotonecp", "slottwocp", "slotthreecp", "slotfourcp", "slotfivecp"))
            add("cpspent", spent)
            continue
        if kind == "gametype":
            add("streak", _as_int(stats.get("streak") or stats.get("kstreak")))
            add("captures", _as_int(stats.get("captures")))
            add("timecapturing", _as_int(stats.get("timecapturing")))
            for key, name in _OBJECTIVE_COUNTERS.items():
                add(name, _as_int(stats.get(key)))
            mode = prefix or str(stats.get("GameTypeName") or "")
            if mode.startswith("gt_kc") or mode == "gt_kc":
                add("tagscollected", _as_int(stats.get("tagscollected")))
            continue

    for key, value in sums.items():
        if value:
            career[key] = max(career.get(key, 0), value)
    if pri_fallback:
        career = merge_career(career, pri_fallback)
    return {k: v for k, v in career.items() if v}


def harvest_pri_career(proc, layout, objects, pri: int) -> dict[str, int]:
    """Read one FoxPRI's stats managers. Returns {} when the PRI has no authority stats."""
    if not pri or proc is None or layout is None:
        return {}
    try:
        groups = _read_groups(proc, layout, objects, pri)
        fallback = _pri_fallback(proc, layout, pri)
        return career_from_groups(groups, fallback)
    except Exception as exc:
        logger.debug("career harvest failed for PRI %#x: %s", pri, exc)
        return {}


def harvest_weapon_kills(proc, layout, objects, pri: int) -> dict[str, int]:
    """Kills per career suffix. The game picks the weapon from the damage type, so a grenade or a poison dart keeps
    its kill after the player switched weapons."""
    out: dict[str, int] = {}
    for group in _read_groups(proc, layout, objects, pri):
        suffix = weapon_career_suffix(group["statprefix"]) if group["kind"] == "weapon" else None
        kills = _as_int(group["stats"].get("kills"))
        if suffix and kills > 0:
            out[suffix] = out.get(suffix, 0) + kills
    return out


def _as_int(value: Any) -> int:
    if value is None or value is False:
        return 0
    if isinstance(value, float):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _off(layout, cls: str, prop: str, fallback: int | None = None) -> int | None:
    if layout is None:
        return fallback
    found = layout.off(cls, prop)
    return found if found is not None else fallback


def _pri_fallback(proc, layout, pri: int) -> dict[str, int]:
    out: dict[str, int] = {}
    streak_off = _off(layout, "FoxPRI", "KillStreak", 0x2A4)
    if streak_off is not None:
        streak = proc.i32(pri + streak_off)
        if streak > 0:
            out["streak"] = streak
    captures = 0
    for prop, fallback in (("NumGameCaptures", 0x2B6), ("NumFlagCaptures", 0x2B0), ("NumPointCaptures", 0x2B1)):
        off = _off(layout, "FoxPRI", prop, fallback)
        if off is None:
            continue
        raw = proc.read(pri + off, 1)
        if raw:
            captures = max(captures, raw[0])
    if captures:
        out["captures"] = captures
    tags_off = _off(layout, "FoxPRI", "NumGamesTagCollected", 0x2B9)
    if tags_off is not None:
        raw = proc.read(pri + tags_off, 1)
        if raw and raw[0]:
            out["tagscollected"] = raw[0]
    return out


def _read_groups(proc, layout, objects, pri: int) -> list[dict[str, Any]]:
    mgr_off = _off(layout, "FoxPRI", "PlayerStatsManager", 0x290)
    if mgr_off is None:
        return []
    manager = proc.u32(pri + mgr_off)
    if not manager:
        return []
    array_off = _off(layout, "ZeStatsManager", "StatsArray", 0x3C)
    if array_off is None:
        return []
    groups = []
    for group in proc.tarray(manager + array_off, STATS_GROUP_LIMIT):
        if not group:
            continue
        parsed = _read_group(proc, layout, objects, group)
        if parsed:
            groups.append(parsed)
    return groups


def _read_group(proc, layout, objects, group: int) -> dict[str, Any] | None:
    class_name = objects.class_name(group) if objects is not None else ""
    if class_name and not any(part in class_name for part in _GROUP_CLASSES):
        return None
    stats = _read_properties(proc, layout, objects, group)
    kind = "other"
    prefix = str(stats.get("statprefix") or "")
    if "WeaponUse" in class_name or "HardsuitUse" in class_name or "TurretUse" in class_name:
        kind = "weapon"
        if not prefix:
            prefix = _weapon_class_short_name(proc, layout, group)
            if prefix:
                stats["statprefix"] = prefix
    elif "Depot" in class_name:
        kind = "depot"
    elif "GameType" in class_name:
        kind = "gametype"
        name_off = _off(layout, "FoxOnlineStatsWriteGameTypeBase", "GameTypeName", 0xA4)
        if name_off is not None and not prefix:
            prefix = proc.fstring(group + name_off)
            stats["statprefix"] = prefix
    elif prefix:
        kind = "weapon"
    return {"kind": kind, "class": class_name, "statprefix": prefix, "stats": stats}


def _weapon_class_short_name(proc, layout, group: int) -> str:
    class_off = _off(layout, "FoxOnlineStatsWriteWeaponUse", "WeaponClass", 0xA8)
    short_off = _off(layout, "FoxWeapon", "ShortName", 0x330)
    if class_off is None or short_off is None:
        return ""
    weapon_class = proc.u32(group + class_off)
    if not weapon_class:
        return ""
    cdo = proc.u32(weapon_class + CLASS_DEFAULT_OBJECT)
    if not cdo:
        return ""
    return proc.fstring(cdo + short_off)


def _read_properties(proc, layout, objects, group: int) -> dict[str, Any]:
    props_off = _off(layout, "OnlineStatsWrite", "Properties", 0x54)
    map_off = _off(layout, "OnlineStatsWrite", "StatNameToStatIdMapping", 0x84)
    names_by_id = _read_mapping(proc, objects, group + map_off) if map_off is not None else {}
    names_by_id.update({pid: name for pid, name in WPN_IDS.items() if pid not in names_by_id})
    stats: dict[str, Any] = {}
    if props_off is None:
        return stats
    head = proc.read(group + props_off, 8)
    if len(head) < 8:
        return stats
    data, num = struct.unpack("<Ii", head)
    if not data or not 0 < num <= PROPERTY_LIMIT:
        return stats
    raw = proc.read(data, num * SETTINGS_PROPERTY_STRIDE)
    if len(raw) < num * SETTINGS_PROPERTY_STRIDE:
        return stats
    depot_cp = 0
    for i in range(num):
        base = i * SETTINGS_PROPERTY_STRIDE
        prop_id = struct.unpack_from("<i", raw, base)[0]
        typ = raw[base + 4]
        value1 = struct.unpack_from("<i", raw, base + 8)[0]
        value2 = struct.unpack_from("<I", raw, base + 12)[0]
        name = names_by_id.get(prop_id) or GENERAL_IDS.get(prop_id) or WPN_IDS.get(prop_id)
        if prop_id in DEPOT_CP_IDS:
            depot_cp += max(0, value1)
        if not name:
            continue
        if typ == SDT_STRING:
            stats[name] = _read_tchar(proc, value2, value1)
        elif typ == SDT_FLOAT:
            stats[name] = _as_int(stats.get(name)) + int(struct.unpack_from("<f", raw, base + 8)[0])
        elif typ == SDT_INT32:
            stats[name] = _as_int(stats.get(name)) + value1
    if depot_cp:
        stats["cpspent"] = depot_cp
    # Canonical depot / gametype names from the mapping table.
    if "numdepotuses" in stats and "depotuses" not in stats:
        stats["depotuses"] = stats["numdepotuses"]
    if "kstreak" in stats and "streak" not in stats:
        stats["streak"] = stats["kstreak"]
    if "TimeUsed" in stats and "timeplayed" not in stats:
        stats["timeplayed"] = stats["TimeUsed"]
    if "TimePlayed" in stats and "timeplayed" not in stats:
        stats["timeplayed"] = stats["TimePlayed"]
    for ads, base in (("roundsfiredads", "roundsfired"), ("roundshitads", "roundshit"),
                      ("headshotsads", "headshots"), ("damagedealtads", "damagedealt")):
        extra = _as_int(stats.get(ads))
        if extra:
            stats[base] = _as_int(stats.get(base)) + extra
    return stats


def _read_mapping(proc, objects, address: int) -> dict[int, str]:
    head = proc.read(address, 8)
    if len(head) < 8:
        return {}
    data, num = struct.unpack("<Ii", head)
    if not data or not 0 < num <= MAPPING_LIMIT:
        return {}
    raw = proc.read(data, num * 12)
    out: dict[int, str] = {}
    for i in range(num):
        index, _number, stat_id = struct.unpack_from("<iii", raw, i * 12)
        label = ""
        if objects is not None:
            label = objects.names[index] or ""
        if label:
            out[stat_id] = label.lower() if label != "TimeUsed" else "timeplayed"
            if label == "TimePlayed":
                out[stat_id] = "timeplayed"
            elif label == "numdepotuses":
                out[stat_id] = "depotuses"
            elif label == "kstreak":
                out[stat_id] = "streak"
            elif label == "statprefix":
                out[stat_id] = "statprefix"
    return out


def _read_tchar(proc, ptr: int, length: int) -> str:
    if not ptr:
        return ""
    chars = length if 0 < length <= 256 else 64
    raw = proc.read(ptr, (chars + 1) * 2)
    if not raw:
        return ""
    return raw.decode("utf-16-le", "replace").split("\0")[0]
