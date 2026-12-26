"""Per-server mutators: what a lobby may change, checked before it is saved. `game/mutators.py` applies them.

`ServerSpec.mutators` holds only what differs from a normal lobby. An empty dict is a stock server.
"""
from __future__ import annotations

import math

# EMutatorToggleType bits of FoxGRI.MutatorSetting, with the state a normal node server has.
# Left out: 5 TournamentMode (stops the FoxEntry intermission) and 16 PunkBuster (nothing on a node uses it).
TOGGLES: dict[str, tuple[int, bool]] = {
    "team_rebalance": (0, True), "sort_parties": (1, False), "sort_clans": (2, False),
    "allow_depots": (3, True), "allow_hrv": (4, True), "allow_datanodes": (6, True), "allow_headshots": (7, True),
    "default_loadout": (8, False), "allow_primaries": (9, True), "allow_secondaries": (10, True),
    "allow_gear": (11, True), "allow_tactical_gear": (12, True), "health_regen": (13, True),
    "allow_elemental_ammo": (14, True), "headshots_only": (15, False), "freeze_at_start": (17, False),
    "disable_change_teams": (18, False), "disable_join_in_progress": (19, False), "force_cp_reset": (20, False),
    "cosmetic_armor": (21, False), "cosmetic_weapons": (22, False),
}
# name: (lowest, highest, whole number)
NUMBERS: dict[str, tuple[float, float, bool]] = {
    "health_multiplier": (0.1, 10, False), "stamina_multiplier": (0.1, 10, False), "cp_multiplier": (0, 10, False),
    "starting_cp": (0, 10_000, True), "cp_cap": (0, 100_000, True), "ping_limit": (0, 999, True),
    "rounds": (1, 20, True), "team_spawn_tickets": (0, 1000, True), "personal_spawn_tickets": (0, 100, True),
    "gravity": (0.1, 3, False), "jump_height": (0.25, 10, False),
}
GEAR_SLOTS = ("helmet", "upper_body", "lower_body", "tactical")
MAX_ATTACHMENTS = 4
MAX_DEPOTS = 5
# In the per-slot lists (gear attachments, depots): the player's own item, and nothing in that slot.
OWN, DISABLED = 0, -1
# Receiver item id -> weapon class. The last three of the primaries come from DLC packs.
PRIMARIES = {
    40003: "FoxWeapon_AssaultRifle", 40010: "FoxWeapon_SMG", 40008: "FoxWeapon_SniperRifle",
    40007: "FoxWeapon_BASniper", 40009: "FoxWeapon_Bullpup", 40011: "FoxWeapon_BKT", 40017: "FoxWeapon_AR2",
    40014: "FoxWeapon_RBKT", 40013: "FoxWeapon_SMG2", 40018: "FoxWeapon_SMGi", 40019: "FoxWeapon_HeavySniper",
    40020: "FoxWeapon_Bullpup2", 40022: "FoxWeapon_M4", 40023: "FoxWeapon_AK47",
    40024: "FoxWeapon_CompoundBow", 40025: "FoxWeapon_AR3", 40026: "FoxWeapon_SniperRifle2",
}
SECONDARIES = {
    40001: "FoxWeapon_9mmPistol", 40000: "FoxWeapon_45Pistol", 40002: "FoxWeapon_Revolver",
    40004: "FoxWeapon_MachinePistol", 40006: "FoxWeapon_AutoPistol", 40005: "FoxWeapon_Shotgun",
    40016: "FoxWeapon_AutoShotgun", 40015: "FoxWeapon_DartGun", 40021: "FoxWeapon_SnubNose",
}
# Depot weapons sit in the secondary slot, so they can also be the secondary a player spawns with. 20050 is from a DLC.
DEPOT_SECONDARIES = {
    20003: "FoxWeapon_FlameThrower", 20011: "FoxWeapon_RocketLauncher_AV", 20002: "FoxWeapon_RocketLauncher",
    20007: "FoxWeapon_GrenadeLauncher", 20008: "FoxWeapon_MiniGun", 20005: "FoxWeapon_RailGun",
    20004: "FoxWeapon_HardSuitTargeter", 20006: "FoxWeapon_AirStrike", 20009: "FoxWeapon_DeployableTurretContent",
    20012: "FoxWeapon_Katana", 20013: "FoxWeapon_HSDecoy", 20014: "FoxWeapon_BotTargeter",
    20050: "FoxWeapon_BotTargeter",
}
# mutator -> (weapon classes, the toggle that takes that weapon away)
WEAPONS = {"primary": (PRIMARIES, "allow_primaries"),
           "secondary": ({**SECONDARIES, **DEPOT_SECONDARIES}, "allow_secondaries")}

CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_PREFIX = "BLR1"
SLOT_FIELDS = ("PrimaryPresetID", "PrimaryWeaponID", "PrimaryMuzzleID", "PrimaryBarrelID", "PrimaryMagazineID",
               "PrimaryScopeID", "PrimaryStockID", "PrimaryGripID", "PrimaryAmmoID", "PrimaryWeaponCamo",
               "SecondaryPresetID", "SecondaryWeaponID", "SecondaryMuzzleID", "SecondaryMagazineID",
               "SecondaryScopeID", "SecondaryBarrelID", "SecondaryStockID", "SecondaryGripID", "SecondaryAmmoID",
               "SecondaryWeaponCamo", "HangerID")


def _checksum(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1) & 0xFFFF
    return crc & 0x7FFF


def decode_loadout(code: str) -> dict[str, int]:
    """The weapons in an in-game share code, as FoxProfileSettings.RetrieveLoadoutSlot unpacks them."""
    text = "".join(c for c in str(code).upper() if c not in "- \t\r\n")
    if not text.startswith(CODE_PREFIX):
        raise ValueError("a loadout code starts with BLR1-")
    text = text[len(CODE_PREFIX):].replace("O", "0").replace("I", "1").replace("L", "1")
    if len(text) != 35 or any(c not in CODE_ALPHABET for c in text):
        raise ValueError("a loadout code has 35 characters after BLR1-")
    bits = 0
    for c in text:
        bits = bits << 5 | CODE_ALPHABET.index(c)
    data = (bits >> 15).to_bytes(20, "big")
    if _checksum(data) != bits & 0x7FFF:
        raise ValueError("the loadout code has a typing mistake (its checksum does not match)")
    d0, d1, d2, d3, d4 = (int.from_bytes(data[i:i + 4], "little") for i in range(0, 20, 4))
    return {
        "PrimaryScopeID": d0 & 63, "PrimaryMagazineID": d0 >> 6 & 255, "PrimaryBarrelID": d0 >> 14 & 63,
        "PrimaryMuzzleID": d0 >> 20 & 63, "PrimaryWeaponID": d0 >> 26 & 63,
        "SecondaryMagazineID": d1 >> 8 & 255, "SecondaryWeaponID": d1 >> 16 & 63, "PrimaryGripID": d1 >> 22 & 15,
        "PrimaryStockID": d1 >> 26 & 63,
        "SecondaryAmmoID": d2 & 15, "PrimaryAmmoID": d2 >> 4 & 15, "SecondaryStockID": d2 >> 8 & 63,
        "SecondaryScopeID": d2 >> 14 & 63, "SecondaryBarrelID": d2 >> 20 & 63, "SecondaryMuzzleID": d2 >> 26 & 63,
        # The game keeps the low byte of a 9-bit camo field.
        "PrimaryWeaponCamo": d3 & 255, "SecondaryWeaponCamo": d3 >> 9 & 255, "HangerID": d3 >> 18 & 1023,
        "SecondaryGripID": d3 >> 28 & 15,
        "SecondaryPresetID": d4 >> 16 & 255, "PrimaryPresetID": d4 >> 24 & 255,
    }


def pack_slot(slot: dict[str, int]) -> bytes:
    """ProfileLoadoutSlot (0x18 bytes): twenty part bytes, then the hanger as an int."""
    return bytes(slot[k] for k in SLOT_FIELDS[:-1]) + int(slot["HangerID"]).to_bytes(4, "little")


def _unlock_id(name: str, value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 1_000_000:
        raise ValueError(f"mutators.{name} must be an item id")
    return value


def _slots(name: str, raw, size: int) -> list[int]:
    """One entry per slot: an item id, OWN or DISABLED. Slots left out at the end are the player's own."""
    if not isinstance(raw, list) or len(raw) > size:
        raise ValueError(f"mutators.{name} is a list of up to {size} item ids (0: player's own, -1: disabled)")
    out = [OWN if v is None else v if v in (OWN, DISABLED) and type(v) is int else _unlock_id(name, v) for v in raw]
    while out and out[-1] == OWN:
        out.pop()
    return out


def _gear(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("mutators.gear must be an object")
    unknown = set(raw) - {*GEAR_SLOTS, "attachments"}
    if unknown:
        raise ValueError(f"unknown mutators.gear key: {', '.join(sorted(unknown))}")
    gear = {k: _unlock_id(f"gear.{k}", raw[k]) for k in GEAR_SLOTS if raw.get(k) not in (None, 0, "")}
    if attachments := _slots("gear.attachments", raw.get("attachments") or [], MAX_ATTACHMENTS):
        gear["attachments"] = attachments
    return gear


def clean(raw) -> dict:
    """Checked mutators without the entries that equal a normal server. ValueError names what is wrong."""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise ValueError("mutators must be an object")
    unknown = set(raw) - {*TOGGLES, *NUMBERS, "infinite_sprint", "loadout", "gear", "depots", *WEAPONS}
    if unknown:
        raise ValueError(f"unknown mutator: {', '.join(sorted(map(str, unknown)))}")
    out: dict = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key in TOGGLES or key == "infinite_sprint":
            if not isinstance(value, bool):
                raise ValueError(f"mutators.{key} must be true or false")
            if value != (TOGGLES[key][1] if key in TOGGLES else False):
                out[key] = value
        elif key in NUMBERS:
            low, high, whole = NUMBERS[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"mutators.{key} must be a number")
            if whole and value != int(value):
                raise ValueError(f"mutators.{key} must be a whole number")
            if not low <= value <= high:
                raise ValueError(f"mutators.{key} must be {low:g} to {high:g}")
            if not (key.endswith("_multiplier") or key in ("gravity", "jump_height")) or value != 1:
                out[key] = int(value) if whole else float(value)
        elif key == "loadout":
            code = str(value).strip()
            if code:
                decode_loadout(code)
                out[key] = code.upper()
        elif key in WEAPONS:
            if value in (0, ""):
                continue
            if _unlock_id(key, value) not in WEAPONS[key][0]:
                raise ValueError(f"mutators.{key}: {value} is not a {key} weapon")
            out[key] = value
        elif key == "depots":
            if depots := _slots(key, value or [], MAX_DEPOTS):
                out[key] = depots
        elif gear := _gear(value):
            out[key] = gear
    for key, (_items, toggle) in WEAPONS.items():
        if out.get(toggle) is False:
            out.pop(key, None)      # disabled wins
    if out.get("headshots_only") and out.get("allow_headshots") is False:
        raise ValueError("headshots_only needs headshots allowed, otherwise nobody can be hurt")
    if out.get("team_spawn_tickets") and out.get("personal_spawn_tickets"):
        raise ValueError("use team_spawn_tickets or personal_spawn_tickets, not both")
    return out


def mutator_setting(current: int, mutators: dict) -> int:
    for key, (bit, _default) in TOGGLES.items():
        if key in mutators:
            current = current | 1 << bit if mutators[key] else current & ~(1 << bit)
    return current & 0x7FFFFF
