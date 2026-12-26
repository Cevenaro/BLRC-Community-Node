"""Applies a server's mutators to a running BLR.exe.

The dedicated server has no game settings object, so nothing in the game copies these values itself. They are written
to the replicated fields the scripts already read, and written again when the game replaces the object or the value.
"""
from __future__ import annotations

import logging
import re
import struct
import threading
from dataclasses import dataclass

from ..mutators import DEPOT_SECONDARIES, DISABLED, OWN, SLOT_FIELDS, WEAPONS, decode_loadout, mutator_setting, pack_slot

log = logging.getLogger("blr_node")

CLASS_DEFAULT_OBJECT = 0x154
UNLOCK_ID = 0x68                 # FoxDataProvider_Unlockable.UnlockID
SLOT_SIZE, SLOTS = 0x18, 5       # FoxLoadoutInfo.WeaponLoadouts
GEAR_SIZE = 0x24                 # ProfileGearInfo
GEAR_BYTES = {"upper_body": (1, "UpperBodyProviderArray"), "lower_body": (2, "LowerBodyProviderArray"),
              "helmet": (3, "HelmetProviderArray"), "tactical": (0xC, "TacticalProviderArray")}
ATTACHMENT_BYTES = (8, 9, 0xA, 0xB)
NAME, CLASS = 0x2C, 0x34         # UObject, as in uobject.py, which imports this file
AVATAR_ID = slice(0x14, 0x18)    # inside ProfileGearInfo; SelectAvatarIndex rewrites it
EMPTY = 255                      # a gear byte with nothing in the slot
# FoxUnlockInfo.FoxWeaponPresetInfo and FoxDepotPresetInfo, which extends it.
PRESET_UNLOCK_ID, PRESET_NAME, PRESET_WPN, PRESET_MAG, PRESET_AMMO = 0, 0x8, 0x50, 0x80, 0xA4
PRESET_SIZE, DEPOT_SIZE, DEPOT_COST, DEPOTS = 0xB0, 0xCC, 0xC8, 5
PRESET_PARTS = {"MuzzleID": (0x5C, "MuzzleModNames"), "StockID": (0x68, "StockModNames"),
                "BarrelID": (0x74, "BarrelModNames"), "ScopeID": (0x8C, "ScopeModNames"),
                "GripID": (0x98, "GripModNames")}
# The depot menu refuses an item that costs more than the player has; the CP cap goes up to 100,000.
BLOCKED_COST = 999_999
CALLS = {"SelectAvatarIndex", "ChangeLoadoutIndex", "SetupDepotItemAtIndex", "GetDepotPresetClasses"}
# FoxWeaponConfigInfo: WeaponPreset, class, muzzle, stock, barrel, magazine, scope, hanger, grip, ammo, camo.
CONFIG_SIZE, CONFIG_CLASS, CONFIG_GRIP = 0x2C, 0x4, 0x20
PRESET_GRIP = PRESET_PARTS["GripID"][0]
INFINITE_STAMINA = 1000.0        # both sides multiply the stamina pool and its recovery by it at each spawn
PLAYER_LIMIT = 256

PROPERTIES = [
    ("FoxGRI", "MutatorSetting"), ("FoxGRI", "HealthModifier"), ("FoxGRI", "StaminaModifier"),
    ("FoxGRI", "GameCPModifier"), ("FoxGRI", "StartingCP"), ("FoxGRI", "MaxCP"), ("FoxGRI", "PingLimit"),
    ("FoxGRI", "NumRounds"), ("FoxGRI", "MaxTeamSpawnTickets"), ("FoxGRI", "MaxPersonalSpawnTickets"),
    ("FoxGRI", "SpawnTicketType"),
    ("FoxGame", "InitialCombatPoints"), ("FoxGame", "MaximumCP"), ("FoxGame", "MaximumPing"),
    ("FoxGame", "NumRounds"), ("FoxGame", "bAllowTeamChange"), ("FoxGame", "bAllowClanSorting"),
    ("FoxGame", "bAllowPartySorting"), ("FoxGame", "bFreezeAtStart"), ("FoxGame", "bAllowJoinInProgress"),
    ("FoxGame", "bResetCPBetweenRounds"),
    ("GameInfo", "DefaultPawnClass"),
    ("WorldInfo", "WorldGravityZ"), ("WorldInfo", "DefaultGravityZ"), ("WorldInfo", "GlobalGravityZ"),
    ("FoxPawn", "TargetJumpHeight"), ("FoxPawn", "FallDistanceMin"), ("FoxPawn", "FallDamageDistanceMax"),
    ("FoxPRI", "Loadout"),
    ("FoxLoadoutInfo", "WeaponLoadouts"), ("FoxLoadoutInfo", "GearInfo"), ("FoxLoadoutInfo", "AvatarIndex"),
    ("FoxLoadoutInfo", "CurrentLoadoutIndex"), ("FoxLoadoutInfo", "UnlockablesDataStore"),
    ("FoxLoadoutInfo", "DefaultPawnClass"), ("FoxLoadoutInfo", "DepotItems"), ("FoxLoadoutInfo", "DepotPresetNames"),
    ("FoxLoadoutInfo", "PrimaryWeaponNames"), ("FoxLoadoutInfo", "SecondaryWeaponNames"),
    ("FoxLoadoutInfo", "AmmoModNames"), ("FoxLoadoutInfo", "SecondaryWeaponInfo"),
    *(("FoxLoadoutInfo", name) for _, name in PRESET_PARTS.values()),
    ("FoxUnlockInfo", "DefaultWeaponPresets"), ("FoxUnlockInfo", "DepotPresets"),
    ("FoxDataStore_Unlockables", "MagazineProviderArray"),
    *(("FoxDataStore_Unlockables", name) for _, name in GEAR_BYTES.values()),
    ("FoxDataStore_Unlockables", "AttachmentProviderArray"),
]
# FoxGame flags the game derives from a mutator bit only when it has a settings object: key -> (flag, inverted).
GAME_FLAGS = {"sort_parties": ("bAllowPartySorting", False), "sort_clans": ("bAllowClanSorting", False),
              "freeze_at_start": ("bFreezeAtStart", False), "force_cp_reset": ("bResetCPBetweenRounds", False),
              "disable_change_teams": ("bAllowTeamChange", True),
              "disable_join_in_progress": ("bAllowJoinInProgress", True)}
GRI_NUMBERS = {"health_multiplier": ("HealthModifier", "f"), "cp_multiplier": ("GameCPModifier", "f"),
               "starting_cp": ("StartingCP", "i"), "cp_cap": ("MaxCP", "i"), "ping_limit": ("PingLimit", "i"),
               "rounds": ("NumRounds", "b"), "team_spawn_tickets": ("MaxTeamSpawnTickets", "i"),
               "personal_spawn_tickets": ("MaxPersonalSpawnTickets", "b")}
GAME_NUMBERS = {"starting_cp": "InitialCombatPoints", "cp_cap": "MaximumCP", "ping_limit": "MaximumPing",
                "rounds": "NumRounds"}


@dataclass
class _Player:
    """What a player chose, and what was last seen or written. A value that is no longer the written one came from
    the player: the client sends its loadout again after each visit to the armory."""
    own: list                       # weapon slots, gear, avatar
    written: list
    depots: list[str]               # NameID of the player's own depot items
    depots_written: list[tuple[str, bool]]      # NameID, blocked
    armed: bool = False             # the secondary is a depot weapon, which no slot byte can say


class MutatorRuntime:
    """One per game process. `apply` compares before it writes, so calling it often costs a few memory reads."""

    def __init__(self, game):
        self.game = game
        self._lock = threading.Lock()
        self._saved: dict[tuple[int, str, str], bytes] = {}     # value the game had before we changed it
        self._flags: dict[tuple[int, str], bool] = {}
        self._loadouts: dict[int, _Player] = {}
        self._parts: dict[tuple[str, int], dict[int, int] | None] = {}   # forced weapon -> slot byte -> value
        self._unlock_info = 0
        self._names: dict[str, int] = {}
        self._warned: set[str] = set()

    @property
    def idle(self) -> bool:
        return not (self._saved or self._flags or self._loadouts)

    def apply(self, mutators: dict) -> list[str]:
        """Writes `mutators`, and gives back everything set earlier that is no longer asked for. Returns the keys
        that are in effect."""
        with self._lock, self.game.proc.strict_reads():
            return self._apply(mutators)

    # one value
    def _off(self, cls: str, prop: str) -> int:
        off = self.game.layout.off(cls, prop)
        if off is None:
            raise LookupError(f"{cls}.{prop} is not in this build")
        return off

    def _put(self, wanted: dict, obj: int, cls: str, prop: str, data: bytes, dirty: int = 0) -> None:
        if obj:
            wanted[(obj, cls, prop)] = (data, dirty)

    def _original(self, obj: int, cls: str, prop: str, size: int = 4) -> bytes:
        key = (obj, cls, prop)
        return self._saved[key] if key in self._saved else self.game.proc.read(obj + self._off(cls, prop), size)

    def _original_f32(self, obj: int, cls: str, prop: str) -> float:
        return struct.unpack("<f", self._original(obj, cls, prop))[0]

    def _warn(self, text: str) -> None:
        if text not in self._warned:
            self._warned.add(text)
            log.warning("mutators on port %d: %s", self.game.port, text)

    def _apply(self, m: dict) -> list[str]:
        g, p = self.game, self.game.proc
        info = g.engine.world_info()
        gri = p.u32(info + self._off("WorldInfo", "GRI")) if info else 0
        game = p.u32(info + self._off("WorldInfo", "Game")) if info else 0
        if not gri or not game:
            raise LookupError("the world is not ready")   # the caller tries again, also to give values back
        # A replaced object starts with stock values, and its old address may hold something else by now. The pawn
        # class defaults live as long as the process.
        self._saved = {k: v for k, v in self._saved.items() if k[0] in (info, gri, game) or k[1] == "FoxPawn"}

        wanted: dict[tuple[int, str, str], tuple[bytes, int]] = {}
        active: list[str] = []
        try:
            self._collect(m, wanted, active, info, gri, game)
        except LookupError as ex:
            self._warn(str(ex))
        for key, original in list(self._saved.items()):
            if key not in wanted:
                obj, cls, prop = key
                p.write(obj + self._off(cls, prop), original)
                if cls in ("FoxGRI", "WorldInfo"):
                    g._mark_dirty(obj)
                del self._saved[key]
        for key, (data, dirty) in wanted.items():
            obj, cls, prop = key
            at = obj + self._off(cls, prop)
            current = p.read(at, len(data))
            if current == data:
                continue
            self._saved.setdefault(key, current)
            p.write(at, data)
            if dirty:
                g._mark_dirty(dirty)
        self._game_flags(m, game)
        active += self._players(m, gri)
        return sorted(active)

    def _game_flags(self, m: dict, game: int) -> None:
        """Single bits, because the game changes their neighbours in the same word."""
        p, lay = self.game.proc, self.game.layout
        self._flags = {k: v for k, v in self._flags.items() if k[0] == game}
        for key, (prop, inverted) in GAME_FLAGS.items():
            off, mask = lay.off("FoxGame", prop), lay.mask("FoxGame", prop)
            if off is None or not mask:
                continue
            saved = (game, prop)
            word = p.u32(game + off)
            if key in m:
                self._flags.setdefault(saved, bool(word & mask))
                want = m[key] != inverted
            elif saved in self._flags:
                want = self._flags.pop(saved)
            else:
                continue
            if bool(word & mask) != want:
                p.write(game + off, struct.pack("<I", word | mask if want else word & ~mask))

    def _collect(self, m: dict, wanted: dict, active: list, info: int, gri: int, game: int) -> None:
        g, p = self.game, self.game.proc
        flags = {k: v for k, v in m.items() if isinstance(v, bool) and k != "infinite_sprint"}
        if flags:
            bits = dict(flags)
            if bits.get("headshots_only"):
                bits["allow_headshots"] = True   # without it the game counts a head hit as a body hit
            setting = struct.unpack("<I", self._original(gri, "FoxGRI", "MutatorSetting"))[0]
            self._put(wanted, gri, "FoxGRI", "MutatorSetting", struct.pack("<I", mutator_setting(setting, bits)), gri)
            active += flags
        formats = {"f": lambda v: struct.pack("<f", v), "i": lambda v: struct.pack("<i", v), "b": lambda v: bytes([v])}
        for key, (prop, kind) in GRI_NUMBERS.items():
            if key in m:
                self._put(wanted, gri, "FoxGRI", prop, formats[kind](m[key]), gri)
                if key in GAME_NUMBERS:
                    self._put(wanted, game, "FoxGame", GAME_NUMBERS[key], struct.pack("<i", m[key]))
                active.append(key)
        # InitializeSpawnTickets derives this at the start of a match; a change in between needs it as well.
        if m.get("team_spawn_tickets") or m.get("personal_spawn_tickets"):
            self._put(wanted, gri, "FoxGRI", "SpawnTicketType", bytes([2 if m.get("team_spawn_tickets") else 1]), gri)
        stamina = INFINITE_STAMINA if m.get("infinite_sprint") else m.get("stamina_multiplier")
        if stamina is not None:
            self._put(wanted, gri, "FoxGRI", "StaminaModifier", struct.pack("<f", stamina), gri)
            active.append("infinite_sprint" if m.get("infinite_sprint") else "stamina_multiplier")

        if "gravity" in m:
            base = (self._original_f32(info, "WorldInfo", "WorldGravityZ")
                    or p.f32(info + self._off("WorldInfo", "GlobalGravityZ"))
                    or p.f32(info + self._off("WorldInfo", "DefaultGravityZ")))
            self._put(wanted, info, "WorldInfo", "WorldGravityZ", struct.pack("<f", base * m["gravity"]), info)
            active.append("gravity")
        if "jump_height" in m:
            # FoxGame.SetPlayerDefaults turns the height into JumpZ at each spawn, for the gravity of that moment.
            for pawn in self._pawn_defaults(gri, game):
                height = self._original_f32(pawn, "FoxPawn", "TargetJumpHeight")
                self._put(wanted, pawn, "FoxPawn", "TargetJumpHeight", struct.pack("<f", height * m["jump_height"]))
                extra = max(0.0, height * (m["jump_height"] - 1))
                for prop in ("FallDistanceMin", "FallDamageDistanceMax"):   # landing your own jump must not hurt
                    self._put(wanted, pawn, "FoxPawn", prop,
                              struct.pack("<f", self._original_f32(pawn, "FoxPawn", prop) + extra))
            active.append("jump_height")

    def _pawn_defaults(self, gri: int, game: int) -> set[int]:
        """Default objects of the pawn classes the game will spawn. A subclass (FoxPawn_BL2) has its own copy of
        every value, and the loadout names the class; the GameInfo's class is only the fallback."""
        p = self.game.proc
        classes = {p.u32(game + self._off("GameInfo", "DefaultPawnClass"))}
        for pri in p.tarray(gri + self._off("GameReplicationInfo", "PRIArray"), PLAYER_LIMIT):
            loadout = p.u32(pri + self._off("FoxPRI", "Loadout")) if pri else 0
            if loadout:
                classes.add(p.u32(loadout + self._off("FoxLoadoutInfo", "DefaultPawnClass")))
        return {p.u32(c + CLASS_DEFAULT_OBJECT) for c in classes if c} - {0}

    # players
    def _players(self, m: dict, gri: int) -> list[str]:
        code, gear, depots = m.get("loadout"), m.get("gear"), m.get("depots")
        weapons_asked = {k: m[k] for k in WEAPONS if k in m}
        dressed = bool(code or gear or weapons_asked)
        depot_weapon = weapons_asked.pop("secondary") if weapons_asked.get("secondary") in DEPOT_SECONDARIES else 0
        if not dressed and not depots and not self._loadouts:
            return []
        g, p, lay = self.game, self.game.proc, self.game.layout
        slots = pack_slot(decode_loadout(code)) * SLOTS if code else None
        bot_off, bot_mask = lay.off("PlayerReplicationInfo", "bBot"), lay.mask("PlayerReplicationInfo", "bBot")
        try:
            loadout_off = self._off("FoxPRI", "Loadout")
            weapons_off, gear_off, avatar_off = (self._off("FoxLoadoutInfo", n)
                                                 for n in ("WeaponLoadouts", "GearInfo", "AvatarIndex"))
        except LookupError as ex:
            self._warn(str(ex))
            return []
        present = set()
        for pri in p.tarray(gri + self._off("GameReplicationInfo", "PRIArray"), PLAYER_LIMIT):
            loadout = p.u32(pri + loadout_off) if pri else 0
            if not loadout or p.u32(pri + bot_off) & bot_mask:
                continue
            present.add(loadout)
            weapons = p.read(loadout + weapons_off, SLOT_SIZE * SLOTS)
            worn = p.read(loadout + gear_off, GEAR_SIZE)
            seen = [weapons, worn, p.i32(loadout + avatar_off)]
            state = self._loadouts.get(loadout)
            if state is None:
                state = self._loadouts[loadout] = _Player(list(seen), seen, [""] * DEPOTS, [("", False)] * DEPOTS)
            else:
                state.own = [own if now == last else now for own, last, now in zip(state.own, state.written, seen)]
                state.written = seen
            own_weapons, own_gear, own_avatar = state.own

            want_avatar = -1 if dressed else own_avatar     # a hero character brings its own weapons and armour
            if seen[2] != want_avatar:
                self._call(loadout, "SelectAvatarIndex", struct.pack("<i", want_avatar))
                seen[2] = want_avatar
                seen[1] = worn = p.read(loadout + gear_off, GEAR_SIZE)
            want_weapons = self._weapon_bytes(loadout, slots or own_weapons, weapons_asked)
            if weapons != want_weapons:
                p.write(loadout + weapons_off, want_weapons)
                seen[0] = want_weapons
                self._rebuild(loadout)
                g._mark_dirty(loadout)
            elif state.armed and not depot_weapon:
                self._rebuild(loadout)
            state.armed = bool(depot_weapon) and self._arm(loadout, depot_weapon)
            want_gear = bytearray(self._gear_bytes(loadout, own_gear, gear) if gear else own_gear)
            want_gear[AVATAR_ID] = worn[AVATAR_ID]
            if worn != want_gear:
                p.write(loadout + gear_off, bytes(want_gear))
                seen[1] = bytes(want_gear)
                g._mark_dirty(loadout)
            self._depots(loadout, state, depots or [])
        if not dressed and not depots:
            self._loadouts = {}
        else:
            self._loadouts = {k: v for k, v in self._loadouts.items() if k in present}
        return [k for k in ("loadout", *WEAPONS, "gear", "depots") if m.get(k)]

    def _rebuild(self, loadout: int) -> None:
        """Lets the game turn the weapon slots into the primary and secondary of the next spawn."""
        index = self.game.proc.read(loadout + self._off("FoxLoadoutInfo", "CurrentLoadoutIndex"), 1)[0]
        self._call(loadout, "ChangeLoadoutIndex", struct.pack("<I", index if index < SLOTS else 0))

    def _arm(self, loadout: int, item: int) -> bool:
        """Makes a depot weapon the secondary of the next spawn, as SpawnAIBotByProviderName does for bots. The game
        overwrites it when the player picks another loadout. Its classes are looked up for each write and never kept:
        the game may unload a class that nothing holds."""
        p = self.game.proc
        preset = next((at for at in self._structs(self._unlocks(), "DepotPresets", DEPOT_SIZE)
                       if p.i32(at + PRESET_UNLOCK_ID) == item), 0)
        if not preset:
            self._warn(f"depot weapon {item} is not on this server; secondary left as the player has it")
            return False
        at = loadout + self._off("FoxLoadoutInfo", "SecondaryWeaponInfo")
        name = self.game.objects.name
        # A class name comes without the number at its end, which is a separate field: FoxWeaponGrip_1.
        wanted = [re.sub(r"_\d+$", "", p.fstring(preset + part).lower()) for part in (PRESET_WPN, PRESET_GRIP)]
        if [name(p.u32(at + CONFIG_CLASS)).lower(), name(p.u32(at + CONFIG_GRIP)).lower()] == wanted:
            return True
        # Out: weapon, barrel, muzzle, scope, stock, magazine (a byte), grip, ammo.
        out = self._call(self._unlocks(), "GetDepotPresetClasses", p.read(preset, DEPOT_SIZE) + bytes(0x20))
        weapon, barrel, muzzle, scope, stock, magazine, grip, ammo = struct.unpack_from("<5IB3x2I", out, DEPOT_SIZE)
        if not weapon:
            self._warn(f"depot weapon {item} could not be loaded; secondary left as the player has it")
            return False
        p.write(at, struct.pack("<B3x4IB3xIi2Ii", 255, weapon, muzzle, stock, barrel, magazine, scope, 0, grip, ammo, 0))
        return True

    def _gear_bytes(self, loadout: int, own: bytes, gear: dict) -> bytes:
        """`own` with the forced pieces in it. A piece this server does not have is reported and skipped."""
        out = bytearray(own)
        store = self.game.proc.u32(loadout + self._off("FoxLoadoutInfo", "UnlockablesDataStore"))
        if not store:
            return own
        for key, (at, array) in GEAR_BYTES.items():
            if key in gear and (index := self._provider(store, array, gear[key])) is not None:
                out[at] = index
        for at, item in zip(ATTACHMENT_BYTES, gear.get("attachments", ())):
            if item == DISABLED:
                out[at] = EMPTY
            elif item != OWN and (index := self._provider(store, "AttachmentProviderArray", item)) is not None:
                out[at] = index
        return bytes(out)

    def _provider(self, store: int, array: str, item: int) -> int | None:
        p = self.game.proc
        for index, provider in enumerate(p.tarray(store + self._off("FoxDataStore_Unlockables", array), 255)):
            if provider and p.i32(provider + UNLOCK_ID) == item:
                return index
        self._warn(f"item {item} is not in {array}; left as the player has it")
        return None

    def _weapon_bytes(self, loadout: int, weapons: bytes, asked: dict[str, int]) -> bytes:
        """`weapons` with the asked receivers in all slots, each with the parts the game itself gives it."""
        out = bytearray(weapons)
        for side, item in asked.items():
            if (side, item) not in self._parts:
                self._parts[side, item] = self._weapon_parts(loadout, side, item)
            for at, value in (self._parts[side, item] or {}).items():
                for slot in range(0, len(out), SLOT_SIZE):
                    out[slot + at] = value
        return bytes(out)

    def _weapon_parts(self, loadout: int, side: str, item: int) -> dict[int, int] | None:
        """Slot bytes of a receiver's default preset, looked up like FoxLoadoutInfo.SetLoadoutToDefaults does."""
        p = self.game.proc
        weapon, prefix = WEAPONS[side][0][item], side.capitalize()
        defaults = p.u32(p.u32(loadout + CLASS) + CLASS_DEFAULT_OBJECT)
        receivers = self._strings(defaults, prefix + "WeaponNames")
        preset = next((at for at in self._structs(self._unlocks(), "DefaultWeaponPresets", PRESET_SIZE)
                       if p.fstring(at + PRESET_WPN).lower() == weapon.lower()), 0)
        if weapon.lower() not in receivers or not preset:
            self._warn(f"{weapon} ({item}) is not on this server; weapons left as the player has them")
            return None

        def index(names: list[str], name: str) -> int:
            return min(names.index(name.lower()), 255) if name.lower() in names else 255

        parts = {"PresetID": 255, "WeaponID": index(receivers, weapon)}
        for field, (at, array) in PRESET_PARTS.items():
            parts[field] = index(self._strings(defaults, array), p.fstring(preset + at))
        ammo = index(self._strings(defaults, "AmmoModNames"), p.fstring(preset + PRESET_AMMO))
        parts["AmmoID"] = 0 if ammo == 255 else ammo
        store = p.u32(loadout + self._off("FoxLoadoutInfo", "UnlockablesDataStore"))
        magazines = p.tarray(store + self._off("FoxDataStore_Unlockables", "MagazineProviderArray"), 255) if store else []
        magazine = p.fstring(preset + PRESET_MAG)       # the anti-materiel rifle has none, and 255 is right for it
        parts["MagazineID"] = index([self._object_name(o).lower() for o in magazines], magazine)
        if magazine and parts["MagazineID"] == 255:
            self._warn(f"{weapon} ({item}) has no magazine on this server; weapons left as the player has them")
            return None
        return {SLOT_FIELDS.index(prefix + field): value for field, value in parts.items()}

    # depots
    def _depots(self, loadout: int, state: _Player, asked: list[int]) -> None:
        """Forced and blocked depot items. The server only sells what is in these five slots, and the replicated price
        is what the depot menu compares with the player's CP."""
        p = self.game.proc
        if not asked and not any(state.depots):
            return
        base = loadout + self._off("FoxLoadoutInfo", "DepotItems")
        for i in range(DEPOTS):
            at = base + i * DEPOT_SIZE
            now = (p.fstring(at + PRESET_NAME), p.i32(at + DEPOT_COST) == BLOCKED_COST)
            if now != state.depots_written[i]:
                state.depots[i] = now[0]
            state.depots_written[i] = now
            item = asked[i] if i < len(asked) else OWN
            want = (state.depots[i], item == DISABLED)
            if item > 0 and (name := self._depot_name(item)):
                want = (name, False)
            if not want[0] or now == want:
                continue        # no name: the client has not sent its loadout yet
            if now[0] != want[0] or now[1]:
                names = self._strings(loadout, "DepotPresetNames")
                if want[0].lower() not in names:
                    self._warn(f"depot item {want[0]} is not on this server; left as the player has it")
                    continue
                self._call(loadout, "SetupDepotItemAtIndex", struct.pack("<ii", i, names.index(want[0].lower())))
            if want[1]:
                p.write(at + DEPOT_COST, struct.pack("<i", BLOCKED_COST))
                p.write(at + PRESET_WPN + 4, bytes(4))      # an empty string that keeps its buffer
            state.depots_written[i] = want
            self.game._mark_dirty(loadout)

    def _depot_name(self, item: int) -> str:
        p = self.game.proc
        for at in self._structs(self._unlocks(), "DepotPresets", DEPOT_SIZE):
            if p.i32(at + PRESET_UNLOCK_ID) == item:
                return p.fstring(at + PRESET_NAME)
        self._warn(f"depot item {item} is not on this server; left as the player has it")
        return ""

    # game data
    def _unlocks(self) -> int:
        """Default object of FoxUnlockInfo, which holds the weapon and depot presets."""
        if not self._unlock_info:
            objects, p = self.game.objects, self.game.proc
            index = objects.names.find({"Default__FoxUnlockInfo"}).get("Default__FoxUnlockInfo")
            self._unlock_info = next((o for o in objects.all() if p.i32(o + NAME) == index), 0) if index else 0
            if not self._unlock_info:
                raise LookupError("FoxUnlockInfo is not loaded")
        return self._unlock_info

    def _structs(self, obj: int, prop: str, size: int, cls: str = "FoxUnlockInfo") -> range:
        """Addresses of the elements of a TArray of structs."""
        data, num = struct.unpack("<Ii", self.game.proc.read(obj + self._off(cls, prop), 8))
        return range(data, data + num * size, size) if data and 0 < num <= 1024 else range(0)

    def _strings(self, obj: int, prop: str) -> list[str]:
        return [self.game.proc.fstring(at).lower() for at in self._structs(obj, prop, 12, "FoxLoadoutInfo")]

    def _object_name(self, obj: int) -> str:
        number = self.game.proc.i32(obj + NAME + 4)
        return self.game.objects.name(obj) + (f"_{number - 1}" if number else "")

    def _call(self, obj: int, function: str, params: bytes) -> bytes:
        if function not in self._names:
            self._names.update(self.game.objects.names.find(CALLS))
        return self.game.engine.call_event(b"\xbe" + struct.pack("<I", obj), self._names[function], params)
