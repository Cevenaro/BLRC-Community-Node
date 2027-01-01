"""Unit tests for the runtime UE3 CDO balance patcher (blr_node.game.balance_cdo)."""
from __future__ import annotations

import hashlib
import io
import struct
import sys
import tempfile
import unittest
import unittest.mock
import zipfile
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node.dlc import DlcStore  # noqa: E402
from blr_node.game.balance_cdo import (  # noqa: E402
    BALANCE_CDO_REL_PATH,
    RF_DESTROYED_LOW_MASK,
    UFIELD_NEXT,
    UOBJECT_FLAGS_LOW,
    UPROPERTY_ARRAY_DIM,
    USTRUCT_CHILDREN,
    USTRUCT_PROPERTIES_SIZE,
    USTRUCT_SUPERFIELD,
    BalanceCdoEntry,
    apply_balance_cdo_entries,
    balance_cdo_path_for_exe,
    parse_balance_cdo_file,
    resolve_property_on_class,
)
from blr_node.game.engine import GNAMES, GOBJECTS  # noqa: E402
from blr_node.game.process import GameProcess, Snapshot  # noqa: E402
from blr_node.game.uobject import BOOL_MASK, CLASS, NAME, OUTER, PROPERTY_OFFSET, Objects  # noqa: E402


class FakeMemoryProcess:
    """In-memory 32-bit process image implementing the exact Process interface used by Objects and balance_cdo."""

    def __init__(self) -> None:
        self._mem = bytearray()
        self._chunks: dict[int, bytearray] = {}
        self._next_addr = 0x10000000
        self.writes: list[tuple[int, bytes]] = []
        self._strict = False

        # Reserve GNAMES and GOBJECTS global slots (8 bytes each: TArray Data*, Num)
        self._alloc_at(GNAMES, 8)
        self._alloc_at(GOBJECTS, 8)

        self._names: list[str] = []
        self._name_to_idx: dict[str, int] = {}
        self._name_table_addr = self._alloc(4 * 512)
        self._gobjects: list[int] = []
        self._gobjects_table_addr = self._alloc(4 * 512)

        self.intern_name("None")
        self._sync_tables()

    def _alloc_at(self, addr: int, size: int) -> int:
        self._chunks[addr] = bytearray(size)
        return addr

    def _alloc(self, size: int) -> int:
        addr = self._next_addr
        self._next_addr += (size + 0xFF) & ~0xFF
        self._chunks[addr] = bytearray(size)
        return addr

    def _find_chunk(self, address: int, size: int) -> tuple[bytearray, int] | None:
        for base, buf in self._chunks.items():
            if base <= address and address + size <= base + len(buf):
                return buf, address - base
        return None

    @contextmanager
    def strict_reads(self):
        prev = self._strict
        self._strict = True
        try:
            yield self
        finally:
            self._strict = prev

    def read(self, address: int, size: int) -> bytes:
        hit = self._find_chunk(address, size)
        if hit is not None:
            buf, off = hit
            return bytes(buf[off : off + size])
        # Support lenient partial read for FNameEntry (Names.__getitem__ reads 0x50 bytes)
        for base, buf in self._chunks.items():
            if base <= address < base + len(buf):
                off = address - base
                return bytes(buf[off : off + min(size, len(buf) - off)])
        return b""

    def write(self, address: int, data: bytes) -> None:
        hit = self._find_chunk(address, len(data))
        if hit is None:
            raise AssertionError(f"unmapped write at {address:#x} ({len(data)} bytes)")
        buf, off = hit
        buf[off : off + len(data)] = data
        self.writes.append((address, bytes(data)))

    def u32(self, address: int) -> int:
        raw = self.read(address, 4)
        return struct.unpack("<I", raw)[0] if len(raw) == 4 else 0

    def i32(self, address: int) -> int:
        raw = self.read(address, 4)
        return struct.unpack("<i", raw)[0] if len(raw) == 4 else 0

    def f32(self, address: int) -> float:
        raw = self.read(address, 4)
        return struct.unpack("<f", raw)[0] if len(raw) == 4 else 0.0

    # --- UE3 fixture helpers ---
    def _sync_tables(self) -> None:
        self._raw_put(GNAMES, struct.pack("<II", self._name_table_addr, len(self._names)))
        self._raw_put(GOBJECTS, struct.pack("<II", self._gobjects_table_addr, len(self._gobjects)))

    def _raw_put(self, address: int, data: bytes) -> None:
        hit = self._find_chunk(address, len(data))
        assert hit is not None, f"unmapped fixture write at {address:#x}"
        buf, off = hit
        buf[off : off + len(data)] = data

    def intern_name(self, text: str) -> int:
        if text in self._name_to_idx:
            return self._name_to_idx[text]
        idx = len(self._names)
        self._names.append(text)
        self._name_to_idx[text] = idx
        encoded = text.encode("latin-1") + b"\x00"
        entry_addr = self._alloc(max(0x50, 0x10 + len(encoded)))
        # FNameEntry: flags at +0x08 (0 = ANSI), string at +0x10
        self._raw_put(entry_addr + 0x08, struct.pack("<i", 0))
        self._raw_put(entry_addr + 0x10, encoded)
        self._raw_put(self._name_table_addr + idx * 4, struct.pack("<I", entry_addr))
        self._sync_tables()
        return idx

    def add_gobject(self, addr: int) -> None:
        idx = len(self._gobjects)
        self._gobjects.append(addr)
        self._raw_put(self._gobjects_table_addr + idx * 4, struct.pack("<I", addr))
        self._sync_tables()

    def make_uobject(self, name: str, cls_addr: int = 0, outer_addr: int = 0, size: int = 0x200,
                     name_number: int = 0, register: bool = True) -> int:
        addr = self._alloc(size)
        self._raw_put(addr + OUTER, struct.pack("<I", outer_addr))
        self._raw_put(addr + NAME, struct.pack("<ii", self.intern_name(name), name_number))
        self._raw_put(addr + CLASS, struct.pack("<I", cls_addr))
        if register:
            self.add_gobject(addr)
        return addr

    def make_class(self, name: str, super_cls: int = 0, props_size: int = 0x400, meta_cls: int = 0) -> int:
        addr = self.make_uobject(name, cls_addr=meta_cls, size=0x1D0)
        self._raw_put(addr + USTRUCT_SUPERFIELD, struct.pack("<I", super_cls))
        self._raw_put(addr + USTRUCT_PROPERTIES_SIZE, struct.pack("<i", props_size))
        return addr

    def add_field(self, owner_cls: int, field_name: str, field_cls: int, *,
                  offset: int = 0, bool_mask: int = 0, array_dim: int = 1) -> int:
        addr = self.make_uobject(field_name, cls_addr=field_cls, outer_addr=owner_cls, size=0x80)
        self._raw_put(addr + UPROPERTY_ARRAY_DIM, struct.pack("<i", array_dim))
        self._raw_put(addr + PROPERTY_OFFSET, struct.pack("<i", offset))
        self._raw_put(addr + BOOL_MASK, struct.pack("<I", bool_mask))
        # Prepend to owner_cls.Children linked list
        prev_head = self.u32(owner_cls + USTRUCT_CHILDREN)
        self._raw_put(addr + UFIELD_NEXT, struct.pack("<I", prev_head))
        self._raw_put(owner_cls + USTRUCT_CHILDREN, struct.pack("<I", addr))
        return addr


class ParseBalanceCdoTests(unittest.TestCase):
    def test_absent_file_returns_empty_list(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(parse_balance_cdo_file(Path(td) / "missing.txt"), [])

    def test_comment_only_tombstone_returns_empty_list_without_warnings(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / ".blr-balance-cdo.txt"
            p.write_bytes(b"# No active CDO overrides\n")
            with self.assertNoLogs("blr_node", level="WARNING"):
                self.assertEqual(parse_balance_cdo_file(p), [])

    def test_valid_lines_comments_crlf_and_dedup(self):
        content = (
            "# Balance overrides\r\n"
            "\r\n"
            "Default__FoxProjectile_FragGrenade|Damage|f|250\r\n"
            "Default__FoxProjectile_FragGrenade|DamageRadius|f|600.5\n"
            "Default__FoxProjectile_FragGrenade|bExplodeOnImpact|b|1\n"
            "Default__FoxProjectile_FragGrenade|bBounce|b|0\n"
            "Default__FoxProjectile_AirStrikeRocket|NumProjectiles|i|6\n"
            "Default__FoxPawn_Player|HealthMax|i|-10\n"
            "# Duplicate key: last value wins\n"
            "Default__FoxProjectile_FragGrenade|Damage|f|300\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / ".blr-balance-cdo.txt"
            p.write_bytes(content.encode("ascii"))
            entries = parse_balance_cdo_file(p)
        self.assertEqual(
            entries,
            [
                BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "Damage", "f", 300.0),
                BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "DamageRadius", "f", 600.5),
                BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "bExplodeOnImpact", "b", True),
                BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "bBounce", "b", False),
                BalanceCdoEntry("Default__FoxProjectile_AirStrikeRocket", "NumProjectiles", "i", 6),
                BalanceCdoEntry("Default__FoxPawn_Player", "HealthMax", "i", -10),
            ],
        )

    def test_rejects_malformed_disallowed_and_out_of_range_lines_gracefully(self):
        bad_lines = [
            b"Default__FoxWeapon_AssaultRifle|Damage|f|50",          # disallowed prefix
            b"FoxProjectile_FragGrenade|Damage|f|50",                # missing Default__ prefix
            b"Default__FoxProjectile_|Damage|f|50",                  # empty suffix
            b"Default__FoxProjectile_" + b"A" * 80 + b"|Damage|f|1", # > 96 chars
            b"Default__FoxProjectile_Frag|Bad-Prop|f|1",             # invalid prop char
            b"Default__FoxProjectile_Frag|" + b"P" * 65 + b"|f|1",   # prop > 64 chars
            b"Default__FoxProjectile_Frag|Damage|s|hello",           # invalid type
            b"Default__FoxProjectile_Frag|Damage|f",                 # too few fields
            b"Default__FoxProjectile_Frag|Damage|f|1|extra",         # too many fields
            b"Default__FoxProjectile_Frag|Damage|f|nan",             # NaN
            b"Default__FoxProjectile_Frag|Damage|f|inf",             # +Inf
            b"Default__FoxProjectile_Frag|Damage|f|-inf",            # -Inf
            b"Default__FoxProjectile_Frag|Damage|f|1e40",            # float32 overflow
            b"Default__FoxProjectile_Frag|Damage|f|notanumber",      # unparseable float
            b"Default__FoxProjectile_Frag|Num|i|2147483648",         # int32 > max
            b"Default__FoxProjectile_Frag|Num|i|-2147483649",        # int32 < min
            b"Default__FoxProjectile_Frag|Num|i|1.5",                # float for int
            b"Default__FoxProjectile_Frag|Num|i|0x10",               # hex for int
            b"Default__FoxProjectile_Frag|bFlag|b|2",                # invalid bool
            b"Default__FoxProjectile_Frag|bFlag|b|true",             # invalid bool
            b"Default__FoxProjectile_Frag|Damage|f|100 \xff",        # non-ASCII
            b"Default__FoxProjectile_Frag|Damage|f|123.25",          # valid sentinel
        ]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / ".blr-balance-cdo.txt"
            p.write_bytes(b"\n".join(bad_lines) + b"\n")
            with self.assertLogs("blr_node", level="WARNING"):
                entries = parse_balance_cdo_file(p)
        self.assertEqual(entries, [BalanceCdoEntry("Default__FoxProjectile_Frag", "Damage", "f", 123.25)])

    def test_foxgri_reward_modifiers_allowlist_and_bounds(self):
        lines = [
            b"Default__FoxGRI|GameXPModifier|f|2.0",
            b"Default__FoxGRI|GameGPModifier|f|1.5",
            b"Default__FoxGRI|GameCPModifier|f|2.0",           # disallowed prop on FoxGRI
            b"Default__FoxGRI|PrivateMatchXPModifier|f|1.0",   # disallowed prop on FoxGRI
            b"Default__FoxGRI|MaxPlayers|i|16",                # disallowed prop + int
            b"Default__FoxGRI|GameXPModifier|i|2",             # wrong type (int)
            b"Default__FoxGRI|GameGPModifier|b|1",             # wrong type (bool)
            b"Default__FoxGRI|GameXPModifier|f|0.09",          # below min 0.1
            b"Default__FoxGRI|GameXPModifier|f|0.0",           # zero
            b"Default__FoxGRI|GameXPModifier|f|-1.0",          # negative
            b"Default__FoxGRI|GameGPModifier|f|20.1",          # above max 20.0
            b"Default__FoxGRI_TDM|GameXPModifier|f|2.0",       # disallowed subclass CDO
        ]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / ".blr-balance-cdo.txt"
            p.write_bytes(b"\n".join(lines) + b"\n")
            with self.assertLogs("blr_node", level="WARNING"):
                entries = parse_balance_cdo_file(p)
        self.assertEqual(
            entries,
            [
                BalanceCdoEntry("Default__FoxGRI", "GameXPModifier", "f", 2.0),
                BalanceCdoEntry("Default__FoxGRI", "GameGPModifier", "f", 1.5),
            ],
        )

        # Exact boundary values 0.1 and 20.0 must be accepted without warnings
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / ".blr-balance-cdo.txt"
            p.write_bytes(
                b"Default__FoxGRI|GameXPModifier|f|0.1\n"
                b"Default__FoxGRI|GameGPModifier|f|20.0\n"
            )
            with self.assertNoLogs("blr_node", level="WARNING"):
                boundary = parse_balance_cdo_file(p)
        self.assertEqual(
            boundary,
            [
                BalanceCdoEntry("Default__FoxGRI", "GameXPModifier", "f", 0.1),
                BalanceCdoEntry("Default__FoxGRI", "GameGPModifier", "f", 20.0),
            ],
        )


class ApplyBalanceCdoMemoryTests(unittest.TestCase):
    def setUp(self):
        self.proc = FakeMemoryProcess()
        self.objects = Objects(self.proc)

        # Core reflection metaclasses
        self.cls_class = self.proc.make_class("Class", props_size=0x1C8)
        self.cls_float = self.proc.make_class("FloatProperty", meta_cls=self.cls_class)
        self.cls_int = self.proc.make_class("IntProperty", meta_cls=self.cls_class)
        self.cls_bool = self.proc.make_class("BoolProperty", meta_cls=self.cls_class)
        self.cls_func = self.proc.make_class("Function", meta_cls=self.cls_class)

        # Projectile class hierarchy:
        # Projectile -> FoxProjectile_GrenadeBase -> FoxProjectile_FragGrenade
        self.cls_projectile = self.proc.make_class("Projectile", props_size=0x300, meta_cls=self.cls_class)
        self.proc.add_field(self.cls_projectile, "Damage", self.cls_float, offset=0x180)
        self.proc.add_field(self.cls_projectile, "DamageRadius", self.cls_float, offset=0x184)

        self.cls_grenade_base = self.proc.make_class(
            "FoxProjectile_GrenadeBase", super_cls=self.cls_projectile, props_size=0x320, meta_cls=self.cls_class
        )
        # Three bools packed into the same 32-bit DWORD at +0x200
        self.proc.add_field(self.cls_grenade_base, "bBounce", self.cls_bool, offset=0x200, bool_mask=0x01)
        self.proc.add_field(self.cls_grenade_base, "bExplodeOnImpact", self.cls_bool, offset=0x200, bool_mask=0x04)
        self.proc.add_field(self.cls_grenade_base, "bCanStick", self.cls_bool, offset=0x200, bool_mask=0x10)
        # Static array property (must be rejected)
        self.proc.add_field(self.cls_grenade_base, "ArrayProp", self.cls_float, offset=0x210, array_dim=4)

        self.cls_frag = self.proc.make_class(
            "FoxProjectile_FragGrenade", super_cls=self.cls_grenade_base, props_size=0x340, meta_cls=self.cls_class
        )
        # A UFunction with the same name as an inherited property must not shadow it
        self.proc.add_field(self.cls_frag, "Damage", self.cls_func, offset=0)

        # Create CDO for FragGrenade with initial values
        self.cdo_frag = self.proc.make_uobject("Default__FoxProjectile_FragGrenade", cls_addr=self.cls_frag, size=0x340)
        self.proc._raw_put(self.cdo_frag + 0x180, struct.pack("<f", 100.0))
        self.proc._raw_put(self.cdo_frag + 0x184, struct.pack("<f", 400.0))
        # Adjacent bits set: bBounce (0x01) | bCanStick (0x10) | unrelated bit (0x80) = 0x91
        self.proc._raw_put(self.cdo_frag + 0x200, struct.pack("<I", 0x91))

    def test_resolve_walks_superfield_and_skips_non_properties(self):
        self.assertEqual(
            resolve_property_on_class(self.objects, self.cls_frag, "Damage"),
            (0x180, "FloatProperty", 0),
        )
        self.assertEqual(
            resolve_property_on_class(self.objects, self.cls_frag, "bExplodeOnImpact"),
            (0x200, "BoolProperty", 0x04),
        )
        self.assertIsNone(resolve_property_on_class(self.objects, self.cls_frag, "ArrayProp"))
        self.assertIsNone(resolve_property_on_class(self.objects, self.cls_frag, "DoesNotExist"))

    def test_float_int_bool_patching_preserves_adjacent_bits_and_caches(self):
        # Add AirStrikeRocket CDO too
        cls_rocket = self.proc.make_class(
            "FoxProjectile_AirStrikeRocket", super_cls=self.cls_projectile, props_size=0x340, meta_cls=self.cls_class
        )
        self.proc.add_field(cls_rocket, "NumProjectiles", self.cls_int, offset=0x220)
        cdo_rocket = self.proc.make_uobject("Default__FoxProjectile_AirStrikeRocket", cls_addr=cls_rocket, size=0x340)
        self.proc._raw_put(cdo_rocket + 0x220, struct.pack("<i", 3))

        entries = [
            BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "Damage", "f", 250.0),
            BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "DamageRadius", "f", 600.0),
            BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "bExplodeOnImpact", "b", True),
            BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "bBounce", "b", False),
            BalanceCdoEntry("Default__FoxProjectile_AirStrikeRocket", "NumProjectiles", "i", 6),
        ]
        cache: dict[tuple[str, str], int] = {}
        patched = apply_balance_cdo_entries(self.proc, self.objects, entries, cache)
        self.assertEqual(patched, 5)
        self.assertEqual(len(cache), 5)

        self.assertAlmostEqual(self.proc.f32(self.cdo_frag + 0x180), 250.0, places=5)
        self.assertAlmostEqual(self.proc.f32(self.cdo_frag + 0x184), 600.0, places=5)
        # Started at 0x91 (0x01 | 0x10 | 0x80): cleared 0x01, set 0x04 -> 0x94 (0x04 | 0x10 | 0x80)
        self.assertEqual(self.proc.u32(self.cdo_frag + 0x200), 0x94)
        self.assertEqual(self.proc.i32(cdo_rocket + 0x220), 6)

        # Calling again with unchanged CDO addresses performs zero writes
        self.proc.writes.clear()
        self.assertEqual(apply_balance_cdo_entries(self.proc, self.objects, entries, cache), 0)
        self.assertEqual(self.proc.writes, [])

    def test_gear_lines_write_the_items_pawn_mods(self):
        cls_struct = self.proc.make_class("StructProperty", meta_cls=self.cls_class)
        base = self.proc.make_class("FoxDataProvider_GearInfo", props_size=0x140, meta_cls=self.cls_class)
        self.proc.add_field(base, "PawnMods", cls_struct, offset=0xF8)
        helmets = self.proc.make_class("FoxDataProvider_Gear_Helmet", super_cls=base, props_size=0x140, meta_cls=self.cls_class)
        avatars = self.proc.make_class("FoxDataProvider_Avatar", super_cls=base, props_size=0x140, meta_cls=self.cls_class)
        mesh = self.proc.make_uobject("Helmet_002", cls_addr=self.cls_projectile)
        helmet = self.proc.make_uobject("Helmet_002", cls_addr=helmets)
        sniper = self.proc.make_uobject("HeavySniper", cls_addr=avatars, name_number=2)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cdo.txt"
            p.write_text("FoxDataProvider_Gear_Helmet:Helmet_002|PawnMods.Health|i|25\n"
                         "FoxDataProvider_Avatar:HeavySniper_1|PawnMods.Stamina|i|-10\n"
                         "FoxDataProvider_Gear_Helmet:Helmet_Missing|PawnMods.Health|i|5\n"
                         "FoxDataProvider_Gear_Helmet:Helmet_002|PawnMods.bCalculated|i|1\n"
                         "FoxDataProvider_Gear_Helmet:Helmet_002|UnlockID|i|1\n"
                         "FoxDataProvider_Gear_Helmet:Helmet_002|PawnMods.Stamina|i|5000\n"
                         "FoxDataProvider_MapInfo:Rig|PawnMods.Health|i|1\n", encoding="ascii")
            entries = parse_balance_cdo_file(p)
        self.assertEqual(len(entries), 3)
        cache, invalid = {}, set()
        self.assertEqual(apply_balance_cdo_entries(self.proc, self.objects, entries, cache, invalid_cache=invalid), 2)
        self.assertEqual(self.proc.i32(helmet + 0xF8 + 0x08), 25)
        self.assertEqual(self.proc.i32(sniper + 0xF8 + 0x14), -10)
        self.assertEqual(self.proc.i32(mesh + 0xF8 + 0x08), 0)
        self.assertEqual(invalid, {("FoxDataProvider_Gear_Helmet:Helmet_Missing", "PawnMods.Health")})
        self.assertEqual(apply_balance_cdo_entries(self.proc, self.objects, entries, cache, invalid_cache=invalid), 0)

    def test_type_mismatch_and_unknown_property_never_write_memory(self):
        entries = [
            BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "Damage", "i", 250),         # FloatProperty != IntProperty
            BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "bExplodeOnImpact", "f", 1), # BoolProperty != FloatProperty
            BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "UnknownProp", "f", 1.0),    # missing
        ]
        cache: dict[tuple[str, str], int] = {}
        invalid: set[tuple[str, str]] = set()
        with self.assertLogs("blr_node", level="WARNING"):
            patched = apply_balance_cdo_entries(self.proc, self.objects, entries, cache, invalid_cache=invalid)
        self.assertEqual(patched, 0)
        self.assertEqual(cache, {})
        self.assertEqual(len(invalid), 3)
        self.assertEqual(self.proc.writes, [])
        self.assertAlmostEqual(self.proc.f32(self.cdo_frag + 0x180), 100.0, places=5)
        self.assertEqual(self.proc.u32(self.cdo_frag + 0x200), 0x91)

    def test_incremental_and_reloaded_cdo_application(self):
        entries = [
            BalanceCdoEntry("Default__FoxProjectile_FragGrenade", "Damage", "f", 250.0),
            BalanceCdoEntry("Default__FoxProjectile_AirStrikeRocket", "NumProjectiles", "i", 6),
        ]
        cache: dict[tuple[str, str], int] = {}

        # Pass 1: only FragGrenade is loaded
        self.assertEqual(apply_balance_cdo_entries(self.proc, self.objects, entries, cache), 1)
        self.assertEqual(cache, {("Default__FoxProjectile_FragGrenade", "Damage"): self.cdo_frag})

        # Pass 2: lazily load AirStrikeRocket after map travel
        cls_rocket = self.proc.make_class(
            "FoxProjectile_AirStrikeRocket", super_cls=self.cls_projectile, props_size=0x340, meta_cls=self.cls_class
        )
        self.proc.add_field(cls_rocket, "NumProjectiles", self.cls_int, offset=0x220)
        cdo_rocket = self.proc.make_uobject("Default__FoxProjectile_AirStrikeRocket", cls_addr=cls_rocket, size=0x340)
        self.proc._raw_put(cdo_rocket + 0x220, struct.pack("<i", 2))

        self.proc.writes.clear()
        self.assertEqual(apply_balance_cdo_entries(self.proc, self.objects, entries, cache), 1)
        self.assertEqual(self.proc.i32(cdo_rocket + 0x220), 6)
        # Only AirStrikeRocket was written; FragGrenade was skipped via cache
        self.assertEqual([addr for addr, _ in self.proc.writes], [cdo_rocket + 0x220])

        # Pass 3: mark old FragGrenade destroyed and load a fresh FragGrenade CDO at a new address
        self.proc._raw_put(self.cdo_frag + UOBJECT_FLAGS_LOW, struct.pack("<I", RF_DESTROYED_LOW_MASK))
        cdo_frag_reloaded = self.proc.make_uobject(
            "Default__FoxProjectile_FragGrenade", cls_addr=self.cls_frag, size=0x340
        )
        self.proc._raw_put(cdo_frag_reloaded + 0x180, struct.pack("<f", 100.0))

        self.proc.writes.clear()
        self.assertEqual(apply_balance_cdo_entries(self.proc, self.objects, entries, cache), 1)
        self.assertAlmostEqual(self.proc.f32(cdo_frag_reloaded + 0x180), 250.0, places=5)
        self.assertEqual(cache[("Default__FoxProjectile_FragGrenade", "Damage")], cdo_frag_reloaded)

    def test_foxgri_reward_modifiers_parsed_and_applied_to_cdo(self):
        cls_gri = self.proc.make_class("FoxGRI", props_size=0x43C, meta_cls=self.cls_class)
        self.proc.add_field(cls_gri, "GameXPModifier", self.cls_float, offset=0x308)
        self.proc.add_field(cls_gri, "GameCPModifier", self.cls_float, offset=0x30C)
        self.proc.add_field(cls_gri, "GameGPModifier", self.cls_float, offset=0x310)
        cdo_gri = self.proc.make_uobject("Default__FoxGRI", cls_addr=cls_gri, size=0x43C)
        self.proc._raw_put(cdo_gri + 0x308, struct.pack("<f", 1.0))
        self.proc._raw_put(cdo_gri + 0x30C, struct.pack("<f", 1.0))
        self.proc._raw_put(cdo_gri + 0x310, struct.pack("<f", 1.0))

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / ".blr-balance-cdo.txt"
            p.write_text(
                "Default__FoxGRI|GameXPModifier|f|2.0\n"
                "Default__FoxGRI|GameGPModifier|f|1.5\n"
                "Default__FoxGRI|GameCPModifier|f|5.0\n",
                encoding="ascii",
            )
            with self.assertLogs("blr_node", level="WARNING"):
                entries = parse_balance_cdo_file(p)

        self.assertEqual(len(entries), 2)
        cache: dict[tuple[str, str], int] = {}
        patched = apply_balance_cdo_entries(self.proc, self.objects, entries, cache)
        self.assertEqual(patched, 2)
        self.assertAlmostEqual(self.proc.f32(cdo_gri + 0x308), 2.0, places=5)
        self.assertAlmostEqual(self.proc.f32(cdo_gri + 0x30C), 1.0, places=5)
        self.assertAlmostEqual(self.proc.f32(cdo_gri + 0x310), 1.5, places=5)


class GameProcessBalanceCdoTests(unittest.TestCase):
    def test_zero_op_when_balance_cdo_file_is_absent(self):
        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "Live"
            exe = live / "Binaries" / "Win32" / "BLR.exe"
            exe.parent.mkdir(parents=True)
            (live / "FoxGame").mkdir()
            exe.write_bytes(b"")

            game = GameProcess(exe, 7777, "FoxEntry", "", 30, Path(td) / "layout.json")
            proc = FakeMemoryProcess()
            game.proc = proc
            game.objects = Objects(proc)
            game._load_balance_cdo_entries()
            self.assertEqual(game._balance_cdo_entries, [])

            with unittest.mock.patch.object(game, "_snapshot", return_value=Snapshot(map="FoxEntry")), \
                 unittest.mock.patch.object(game, "_apply_balance_cdo_overrides", wraps=game._apply_balance_cdo_overrides) as spy:
                game.snapshot()
                spy.assert_not_called()

    def test_snapshot_applies_incrementally_then_stops_scanning(self):
        with tempfile.TemporaryDirectory() as td:
            live = Path(td).resolve() / "Live"
            exe = live / "Binaries" / "Win32" / "BLR.exe"
            exe.parent.mkdir(parents=True)
            cdo_path = live / BALANCE_CDO_REL_PATH
            cdo_path.parent.mkdir(parents=True)
            cdo_path.write_text(
                "Default__FoxProjectile_FragGrenade|Damage|f|250\n"
                "Default__FoxProjectile_AirStrikeRocket|NumProjectiles|i|6\n",
                encoding="ascii",
            )
            exe.write_bytes(b"")
            self.assertEqual(balance_cdo_path_for_exe(exe), cdo_path)

            proc = FakeMemoryProcess()
            objects = Objects(proc)
            cls_class = proc.make_class("Class", props_size=0x1C8)
            cls_float = proc.make_class("FloatProperty", meta_cls=cls_class)
            cls_int = proc.make_class("IntProperty", meta_cls=cls_class)
            cls_proj = proc.make_class("Projectile", props_size=0x300, meta_cls=cls_class)
            proc.add_field(cls_proj, "Damage", cls_float, offset=0x180)
            cls_frag = proc.make_class("FoxProjectile_FragGrenade", super_cls=cls_proj, props_size=0x320, meta_cls=cls_class)
            cdo_frag = proc.make_uobject("Default__FoxProjectile_FragGrenade", cls_addr=cls_frag, size=0x320)
            proc._raw_put(cdo_frag + 0x180, struct.pack("<f", 100.0))

            game = GameProcess(exe, 7777, "FoxEntry", "", 30, Path(td) / "layout.json")
            game.proc = proc
            game.objects = objects
            game._load_balance_cdo_entries()
            self.assertEqual(len(game._balance_cdo_entries), 2)

            with unittest.mock.patch.object(game, "_snapshot", return_value=Snapshot(map="FoxEntry", level="HeloDeck")):
                # Snapshot 1: applies FragGrenade, rocket not loaded yet
                game.snapshot()
                self.assertAlmostEqual(proc.f32(cdo_frag + 0x180), 250.0, places=5)
                self.assertEqual(len(game._applied_balance_cdos), 1)

                # Load AirStrikeRocket lazily
                cls_rocket = proc.make_class("FoxProjectile_AirStrikeRocket", super_cls=cls_proj, props_size=0x320, meta_cls=cls_class)
                proc.add_field(cls_rocket, "NumProjectiles", cls_int, offset=0x220)
                cdo_rocket = proc.make_uobject("Default__FoxProjectile_AirStrikeRocket", cls_addr=cls_rocket, size=0x320)
                proc._raw_put(cdo_rocket + 0x220, struct.pack("<i", 2))

                # Snapshot 2: applies AirStrikeRocket -> all entries now applied
                game.snapshot()
                self.assertEqual(proc.i32(cdo_rocket + 0x220), 6)
                self.assertEqual(len(game._applied_balance_cdos), 2)

                # Snapshot 3 on same level: zero overhead (does not invoke _apply_balance_cdo_overrides)
                with unittest.mock.patch.object(game, "_apply_balance_cdo_overrides") as spy:
                    game.snapshot()
                    spy.assert_not_called()

    def test_dlc_store_accepts_balance_cdo_txt_file(self):
        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "Live"
            (live / "FoxGame" / "DLC" / "PCConsole").mkdir(parents=True)
            store = DlcStore(live)
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr(
                    "FoxGame/DLC/PCConsole/ZZ_WeaponBalance/.blr-balance-cdo.txt",
                    "Default__FoxProjectile_FragGrenade|Damage|f|250\r\n",
                )
            pack = zbuf.getvalue()
            res = store.apply("weapon-balance", "ZZ_WeaponBalance", pack, hashlib.sha256(pack).hexdigest())
            self.assertIn(".blr-balance-cdo.txt", res["files"])
            self.assertTrue((live / BALANCE_CDO_REL_PATH).is_file())


if __name__ == "__main__":
    unittest.main()
