"""Runtime UE3 CDO balance patcher for non-CPF_Config projectile and pawn overrides.

Reads `<Live>/FoxGame/DLC/PCConsole/ZZ_WeaponBalance/.blr-balance-cdo.txt` and applies
validated float32, int32, and bool-bitmask overrides directly onto live Class Default
Objects (CDOs) in BLR.exe dedicated server memory.
"""
from __future__ import annotations

import logging
import math
import re
import struct
from dataclasses import dataclass
from pathlib import Path

from ..dlc import live_root_from_exe
from .uobject import BOOL_MASK, CLASS, NAME, PROPERTY_OFFSET

log = logging.getLogger("blr_node")

BALANCE_CDO_REL_PATH = Path("FoxGame") / "DLC" / "PCConsole" / "ZZ_WeaponBalance" / ".blr-balance-cdo.txt"
MAX_CDO_FILE_BYTES = 256 * 1024
MAX_CDO_NAME_LEN = 96

# UE3 reflection offsets verified for BLR.exe v1.40 (project-sdk-library chapter 01).
UOBJECT_FLAGS_LOW = 0x08
UOBJECT_FLAGS_HIGH = 0x0C
RF_DESTROYED_LOW_MASK = 0x00018000      # RF_BeginDestroyed (0x8000) | RF_FinishDestroyed (0x10000)
RF_PENDING_KILL_HIGH_MASK = 0x20000400  # RF_PendingKill bits

UFIELD_NEXT = 0x3C
USTRUCT_SUPERFIELD = 0x48
USTRUCT_CHILDREN = 0x4C
USTRUCT_PROPERTIES_SIZE = 0x50
UPROPERTY_ARRAY_DIM = 0x40

MAX_SUPER_DEPTH = 64
MAX_CHILDREN_WALK = 4096

INT32_MIN = -(1 << 31)
INT32_MAX = (1 << 31) - 1

_CDO_NAME_RE = re.compile(r"^(?:Default__FoxProjectile_|Default__FoxPawn_)[A-Za-z0-9_]+$")
_FOXGRI_CDO_NAME = "Default__FoxGRI"
_FOXGRI_ALLOWED_PROPS = frozenset({"GameXPModifier", "GameGPModifier"})
_FOXGRI_MODIFIER_MIN = 0.1
_FOXGRI_MODIFIER_MAX = 20.0
_PROP_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
# Helmets, armour and gear are data provider objects, not CDOs: `FoxDataProvider_Gear_Helmet:Helmet_002|PawnMods.Health|i|-8`.
_GEAR_NAME_RE = re.compile(r"^(?:FoxDataProvider_Gear_(?:Helmet|UpperBody|LowerBody|Tactical|Attachment)"
                           r"|FoxDataProvider_Avatar):[A-Za-z0-9_]+$")
_PAWN_MODS = "PawnMods"
# FoxTypes.FoxPawnModInfo members, all int32
_PAWN_MOD_OFFSETS = {
    "SwitchWeaponSpeed": 0x00, "Health": 0x08, "MovementSpeed": 0x10, "Stamina": 0x14, "HRVDuration": 0x18,
    "HRVRechargeRate": 0x1C, "HelmetDamageReduction": 0x24, "BodyDamageReduction": 0x28, "LegsDamageReduction": 0x2C,
    "ToxicProtection": 0x34, "IncendiaryProtection": 0x38, "ExplosiveProtection": 0x3C, "ElectroProtection": 0x40,
    "MeleeProtection": 0x44,
}
_GEAR_PROPS = frozenset(f"{_PAWN_MODS}.{member}" for member in _PAWN_MOD_OFFSETS)
_GEAR_VALUE_LIMIT = 1000
_INT_RE = re.compile(r"^[+-]?[0-9]+$")

_KIND_TO_UE3_CLASS = {
    "f": "FloatProperty",
    "i": "IntProperty",
    "b": "BoolProperty",
}


@dataclass(frozen=True)
class BalanceCdoEntry:
    cdo_name: str
    prop_name: str
    kind: str  # "f", "i", or "b"
    value: float | int | bool


def balance_cdo_path_for_exe(exe: str | Path) -> Path | None:
    """Resolve `<Live>/FoxGame/DLC/PCConsole/ZZ_WeaponBalance/.blr-balance-cdo.txt` from `BLR.exe` path."""
    live_root = live_root_from_exe(exe)
    if live_root is None:
        return None
    return live_root / BALANCE_CDO_REL_PATH


def parse_balance_cdo_file(path: Path) -> list[BalanceCdoEntry]:
    """Parse and strictly validate `.blr-balance-cdo.txt`.

    Malformed, disallowed, NaN/Inf, or out-of-range lines are logged and skipped so
    bad input can never crash the dedicated server.
    """
    if not path or not path.is_file():
        return []
    try:
        raw = path.read_bytes()
    except OSError as exc:
        log.warning(f"balance CDO: could not read {path}: {exc}")
        return []
    if len(raw) > MAX_CDO_FILE_BYTES:
        log.warning(f"balance CDO: {path} exceeds {MAX_CDO_FILE_BYTES} bytes ({len(raw)}); ignoring")
        return []

    dedup: dict[tuple[str, str], BalanceCdoEntry] = {}
    for lineno, raw_line in enumerate(raw.splitlines(), start=1):
        try:
            line = raw_line.decode("ascii")
        except UnicodeDecodeError:
            log.warning(f"balance CDO: {path}:{lineno}: non-ASCII line ignored")
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split("|")
        if len(parts) != 4:
            log.warning(f"balance CDO: {path}:{lineno}: expected 4 '|'-separated fields, got {len(parts)}")
            continue
        cdo_name, prop_name, kind, val_str = parts
        is_foxgri = cdo_name == _FOXGRI_CDO_NAME
        is_gear = ":" in cdo_name
        if is_gear:
            if len(cdo_name) > MAX_CDO_NAME_LEN or not _GEAR_NAME_RE.fullmatch(cdo_name) or prop_name not in _GEAR_PROPS \
                    or kind != "i":
                log.warning(f"balance CDO: {path}:{lineno}: invalid gear line {stripped!r}")
                continue
        elif not is_foxgri and (len(cdo_name) > MAX_CDO_NAME_LEN or not _CDO_NAME_RE.fullmatch(cdo_name)):
            log.warning(f"balance CDO: {path}:{lineno}: disallowed CDO name {cdo_name!r}")
            continue
        if not is_gear and not _PROP_NAME_RE.fullmatch(prop_name):
            log.warning(f"balance CDO: {path}:{lineno}: invalid property name {prop_name!r}")
            continue
        if is_foxgri and prop_name not in _FOXGRI_ALLOWED_PROPS:
            log.warning(f"balance CDO: {path}:{lineno}: disallowed property {prop_name!r} on {_FOXGRI_CDO_NAME}")
            continue
        if kind not in _KIND_TO_UE3_CLASS:
            log.warning(f"balance CDO: {path}:{lineno}: invalid type {kind!r} (expected f, i, or b)")
            continue
        if is_foxgri and kind != "f":
            log.warning(
                f"balance CDO: {path}:{lineno}: {_FOXGRI_CDO_NAME}.{prop_name} requires type 'f', got {kind!r}"
            )
            continue
        if not val_str or val_str != val_str.strip():
            log.warning(f"balance CDO: {path}:{lineno}: invalid value {val_str!r}")
            continue

        value: float | int | bool
        if kind == "f":
            try:
                fval = float(val_str)
            except ValueError:
                log.warning(f"balance CDO: {path}:{lineno}: invalid float {val_str!r}")
                continue
            if not math.isfinite(fval):
                log.warning(f"balance CDO: {path}:{lineno}: non-finite float {val_str!r}")
                continue
            try:
                packed = struct.pack("<f", fval)
            except OverflowError:
                log.warning(f"balance CDO: {path}:{lineno}: float32 overflow {val_str!r}")
                continue
            if not math.isfinite(struct.unpack("<f", packed)[0]):
                log.warning(f"balance CDO: {path}:{lineno}: float32 overflow to non-finite {val_str!r}")
                continue
            if is_foxgri and not (_FOXGRI_MODIFIER_MIN <= fval <= _FOXGRI_MODIFIER_MAX):
                log.warning(
                    f"balance CDO: {path}:{lineno}: {_FOXGRI_CDO_NAME}.{prop_name} value {fval} "
                    f"out of range [{_FOXGRI_MODIFIER_MIN}, {_FOXGRI_MODIFIER_MAX}]"
                )
                continue
            value = fval
        elif kind == "i":
            if not _INT_RE.fullmatch(val_str):
                log.warning(f"balance CDO: {path}:{lineno}: invalid int32 {val_str!r}")
                continue
            ival = int(val_str, 10)
            if not (INT32_MIN <= ival <= INT32_MAX):
                log.warning(f"balance CDO: {path}:{lineno}: int32 out of range {val_str!r}")
                continue
            if is_gear and abs(ival) > _GEAR_VALUE_LIMIT:
                log.warning(f"balance CDO: {path}:{lineno}: gear value out of range {val_str!r}")
                continue
            value = ival
        else:
            if val_str not in ("0", "1"):
                log.warning(f"balance CDO: {path}:{lineno}: invalid bool {val_str!r} (expected 0 or 1)")
                continue
            value = val_str == "1"

        dedup[(cdo_name, prop_name)] = BalanceCdoEntry(
            cdo_name=cdo_name,
            prop_name=prop_name,
            kind=kind,
            value=value,
        )
    return list(dedup.values())


def resolve_property_on_class(objects, cls_addr: int, prop_name: str) -> tuple[int, str, int] | None:
    """Resolve `(offset, prop_class_name, bool_mask)` by walking `UClass -> SuperField -> Children -> Next`."""
    if not cls_addr or not prop_name:
        return None
    proc = objects.proc
    target_lower = prop_name.lower()
    visited_classes: set[int] = set()
    cur_cls = cls_addr

    for _ in range(MAX_SUPER_DEPTH):
        if not cur_cls or cur_cls in visited_classes:
            break
        visited_classes.add(cur_cls)
        field = proc.u32(cur_cls + USTRUCT_CHILDREN)
        visited_fields: set[int] = set()
        for _ in range(MAX_CHILDREN_WALK):
            if not field or field in visited_fields:
                break
            visited_fields.add(field)
            fname = objects.name(field)
            if fname and fname.lower() == target_lower:
                prop_cls = objects.class_name(field)
                if prop_cls.endswith("Property"):
                    offset = proc.i32(field + PROPERTY_OFFSET)
                    if offset < 0:
                        return None
                    array_dim = proc.i32(field + UPROPERTY_ARRAY_DIM)
                    if array_dim > 1:
                        return None
                    bool_mask = proc.u32(field + BOOL_MASK) if prop_cls == "BoolProperty" else 0
                    return (offset, prop_cls, bool_mask)
            field = proc.u32(field + UFIELD_NEXT)
        cur_cls = proc.u32(cur_cls + USTRUCT_SUPERFIELD)
    return None


def _find_cdo_objects(proc, objects, wanted_names: set[str]) -> dict[str, int]:
    """Find live CDO object addresses in `GObjects` by exact `Default__*` name in a single scan."""
    if not wanted_names:
        return {}
    by_index: dict[int, str] | None = None
    names_table = getattr(objects, "names", None)
    if names_table is not None and hasattr(names_table, "find"):
        found_indices = names_table.find(wanted_names)
        if not found_indices:
            return {}
        by_index = {idx: name for name, idx in found_indices.items()}

    found: dict[str, int] = {}
    for obj in objects.all():
        if not obj:
            continue
        if by_index is not None:
            cdo_name = by_index.get(proc.i32(obj + NAME))
            if cdo_name is None:
                continue
            if proc.i32(obj + NAME + 4) != 0:
                continue
        else:
            cdo_name = objects.name(obj)
            if cdo_name not in wanted_names:
                continue
        if (proc.u32(obj + UOBJECT_FLAGS_LOW) & RF_DESTROYED_LOW_MASK) or (
            proc.u32(obj + UOBJECT_FLAGS_HIGH) & RF_PENDING_KILL_HIGH_MASK
        ):
            continue
        found[cdo_name] = obj
        if len(found) == len(wanted_names):
            break
    return found


def _object_name(proc, objects, obj: int) -> str:
    """Name with the FName number the way the config writes it: (`HeavySniper`, 2) is `HeavySniper_1`."""
    number = proc.i32(obj + NAME + 4)
    return f"{objects.name(obj)}_{number - 1}" if number > 0 else objects.name(obj)


def _apply_gear_entries(proc, objects, entries: list[BalanceCdoEntry], applied_cache: dict[tuple[str, str], int],
                        invalid_cache: set[tuple[str, str]] | None) -> int:
    pending = [e for e in entries if (e.cdo_name, e.prop_name) not in applied_cache
               and (invalid_cache is None or (e.cdo_name, e.prop_name) not in invalid_cache)]
    if not pending:
        return 0
    wanted_classes = {e.cdo_name.split(":", 1)[0] for e in pending}
    class_names: dict[int, str] = {}
    found: dict[str, int] = {}
    loaded: set[str] = set()
    for obj in objects.all():
        cls = proc.u32(obj + CLASS)
        if cls not in class_names:
            class_names[cls] = objects.name(cls)
        cls_name = class_names[cls]
        if cls_name not in wanted_classes:
            continue
        name = _object_name(proc, objects, obj)
        if name.startswith("Default__") or (proc.u32(obj + UOBJECT_FLAGS_LOW) & RF_DESTROYED_LOW_MASK) or (
                proc.u32(obj + UOBJECT_FLAGS_HIGH) & RF_PENDING_KILL_HIGH_MASK):
            continue
        loaded.add(cls_name)
        found[f"{cls_name}:{name}"] = obj

    patched = 0
    for entry in pending:
        key = (entry.cdo_name, entry.prop_name)
        cls_name = entry.cdo_name.split(":", 1)[0]
        obj = found.get(entry.cdo_name)
        if obj is None:
            # The game creates every item of a class together, so a missing one belongs to a DLC this node lacks.
            if cls_name in loaded and invalid_cache is not None:
                log.warning(f"balance CDO: {entry.cdo_name} is not in this game; skipping")
                invalid_cache.add(key)
            continue
        resolved = resolve_property_on_class(objects, proc.u32(obj + CLASS), _PAWN_MODS)
        if resolved is None or resolved[1] != "StructProperty":
            log.warning(f"balance CDO: {entry.cdo_name} has no {_PAWN_MODS}; skipping")
            if invalid_cache is not None:
                invalid_cache.add(key)
            continue
        proc.write(obj + resolved[0] + _PAWN_MOD_OFFSETS[entry.prop_name.split(".", 1)[1]],
                   struct.pack("<i", int(entry.value)))
        applied_cache[key] = obj
        patched += 1
    return patched


def apply_balance_cdo_entries(
    proc,
    objects,
    entries: list[BalanceCdoEntry],
    applied_cache: dict[tuple[str, str], int],
    *,
    invalid_cache: set[tuple[str, str]] | None = None,
) -> int:
    """Apply CDO balance entries into process RAM.

    Returns the number of properties newly written during this call. Entries whose CDO is
    already recorded in `applied_cache` at the same address are skipped; lazily loaded CDOs
    or CDOs reloaded at a new address are patched immediately.
    """
    if not entries:
        return 0
    gear = [e for e in entries if ":" in e.cdo_name]
    patched = _apply_gear_entries(proc, objects, gear, applied_cache, invalid_cache) if gear else 0

    by_cdo: dict[str, list[BalanceCdoEntry]] = {}
    for entry in entries:
        if ":" not in entry.cdo_name:
            by_cdo.setdefault(entry.cdo_name, []).append(entry)

    found_cdos = _find_cdo_objects(proc, objects, set(by_cdo.keys()))
    if not found_cdos:
        return patched

    for cdo_name, cdo_entries in by_cdo.items():
        cdo_addr = found_cdos.get(cdo_name)
        if not cdo_addr:
            continue
        pending = [
            e
            for e in cdo_entries
            if applied_cache.get((e.cdo_name, e.prop_name)) != cdo_addr
            and (invalid_cache is None or (e.cdo_name, e.prop_name) not in invalid_cache)
        ]
        if not pending:
            continue

        cls_addr = proc.u32(cdo_addr + CLASS)
        if not cls_addr:
            log.warning(f"balance CDO: {cdo_name} at {cdo_addr:#x} has null Class pointer; skipping")
            continue
        props_size = proc.i32(cls_addr + USTRUCT_PROPERTIES_SIZE)

        for entry in pending:
            key = (entry.cdo_name, entry.prop_name)
            resolved = resolve_property_on_class(objects, cls_addr, entry.prop_name)
            if resolved is None:
                log.warning(f"balance CDO: property {entry.prop_name} not found on {entry.cdo_name}; skipping")
                if invalid_cache is not None:
                    invalid_cache.add(key)
                continue

            offset, prop_cls, bool_mask = resolved
            expected_cls = _KIND_TO_UE3_CLASS.get(entry.kind)
            if prop_cls != expected_cls:
                log.warning(
                    f"balance CDO: {entry.cdo_name}.{entry.prop_name} is {prop_cls}, "
                    f"expected {expected_cls}; skipping"
                )
                if invalid_cache is not None:
                    invalid_cache.add(key)
                continue

            if props_size > 0 and offset + 4 > props_size:
                log.warning(
                    f"balance CDO: {entry.cdo_name}.{entry.prop_name} offset {offset:#x} "
                    f"exceeds PropertiesSize {props_size:#x}; skipping"
                )
                if invalid_cache is not None:
                    invalid_cache.add(key)
                continue

            if entry.kind == "f":
                proc.write(cdo_addr + offset, struct.pack("<f", float(entry.value)))
            elif entry.kind == "i":
                proc.write(cdo_addr + offset, struct.pack("<i", int(entry.value)))
            elif entry.kind == "b":
                if not bool_mask:
                    log.warning(f"balance CDO: {entry.cdo_name}.{entry.prop_name} has zero BitMask; skipping")
                    if invalid_cache is not None:
                        invalid_cache.add(key)
                    continue
                cur = proc.u32(cdo_addr + offset)
                new_val = (cur | bool_mask) if entry.value else (cur & ~bool_mask & 0xFFFFFFFF)
                proc.write(cdo_addr + offset, struct.pack("<I", new_val))

            applied_cache[key] = cdo_addr
            patched += 1

    return patched
