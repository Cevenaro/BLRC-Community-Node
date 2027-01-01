"""Loads map folders into a running BLR.exe with the game's own DLC manager, one by one and in a chosen order.

The same calls as in the private node (its `game/mods.py`). On its own, the game loads everything in FoxGame/DLC.
"""
from __future__ import annotations

import os
import struct
from pathlib import Path

from .engine import GENGINE, GENGINE_DLCMANAGER, Engine
from .uobject import Objects

# Virtual functions of UDownloadableContentManager and of the content enumerator (`FindDLC`).
INSTALL_DLC_SLOT, INSTALL_DLCS_SLOT, CLEAR_DLC_SLOT = 0x134, 0x138, 0x13C
FIND_DLC_SLOT = 0x134
ENUMERATOR_BUNDLES = 0x3C      # TArray<OnlineContent>
CONTENT_SIZE = 0x4C            # OnlineContent: +0x10 name, +0x1C title, +0x28 path, +0x34 packages, +0x40 other files
CONTENT_PACKAGES, CONTENT_FILES = 0x34, 0x40
LOADED = (".upk", ".ini", ".int")     # a dedicated server never reads textures and sounds

_p = lambda v: struct.pack("<I", v & 0xFFFFFFFF)
_MANAGER = b"\xa1" + _p(GENGINE) + b"\x8b\x88" + _p(GENGINE_DLCMANAGER)     # ecx = GEngine->DLCManager


def _call_ecx(slot: int, argument: bytes = b"") -> bytes:
    return argument + b"\x8b\x01\xff\x90" + _p(slot)


class _Block:
    """Data with absolute pointers for one block of game memory."""

    def __init__(self, base: int):
        self.base, self.data = base, bytearray()

    def add(self, raw: bytes) -> int:
        self.data += bytes(-len(self.data) % 8)
        at = self.base + len(self.data)
        self.data += raw
        return at

    def string(self, text: str) -> bytes:
        if not text:
            return bytes(12)
        return _p(self.add(text.encode("utf-16-le") + b"\0\0")) + _p(len(text) + 1) * 2

    def strings(self, items: list[str]) -> bytes:
        raw = b"".join(self.string(s) for s in items)
        return _p(self.add(raw) if items else 0) + _p(len(items)) * 2


def files_of(folder: Path) -> list[str]:
    return [os.path.abspath(p) for p in sorted(folder.rglob("*")) if p.suffix.lower() in LOADED and p.is_file()]


def install(engine: Engine, name: str, files: list[str]) -> None:
    """InstallDLC for one map folder with exactly these files."""
    packages = [f for f in files if f.lower().endswith(".upk")]
    others = [f for f in files if not f.lower().endswith(".upk")]
    size = 0x1000 + sum(2 * len(f) + 32 for f in files)
    block = _Block(engine.proc.alloc(size))
    content = (_p(1) + bytes(12) + block.string(name) + block.string("") + block.string(str(Path(files[0]).parent))
               + block.strings(packages) + block.strings(others))
    at = block.add(content)
    engine.proc.write(block.base, bytes(block.data))
    engine.run(_MANAGER + _call_ecx(INSTALL_DLC_SLOT, b"\x68" + _p(at)) + b"\xc3", timeout=60)


def _object(objects: Objects, class_name: str) -> int:
    for obj in objects.all():
        if objects.class_name(obj) == class_name and not objects.name(obj).startswith("Default__"):
            return obj
    raise RuntimeError(f"no {class_name} in the game")


def refresh_without(engine: Engine, objects: Objects, folders: list[str]) -> None:
    """The game's RefreshDLC (ClearDLC, FindDLC, InstallDLCs), without the files of `folders`."""
    proc, enumerator = engine.proc, _object(objects, "FoxDownloadableContentEnumeratorPC")
    left_out = {f.lower() for f in folders}
    engine.run(_MANAGER + _call_ecx(CLEAR_DLC_SLOT) + b"\xb9" + _p(enumerator) + _call_ecx(FIND_DLC_SLOT) + b"\xc3",
               timeout=90)
    for bundle in range(proc.i32(enumerator + ENUMERATOR_BUNDLES + 4)):
        for field in (CONTENT_PACKAGES, CONTENT_FILES):
            array = proc.u32(enumerator + ENUMERATOR_BUNDLES) + CONTENT_SIZE * bundle + field
            data, count = proc.u32(array), proc.i32(array + 4)
            raw, kept = proc.read(data, 12 * count), []
            for i in range(count):
                path = proc.fstring(data + 12 * i, 512).replace("\\", "/").lower()
                if path.rpartition("/pcconsole/")[2].split("/")[0] not in left_out:
                    kept.append(raw[12 * i:12 * i + 12])
            proc.write(data, b"".join(kept))
            proc.write(array + 4, struct.pack("<i", len(kept)))
    engine.run(_MANAGER + _call_ecx(INSTALL_DLCS_SLOT, b"\x68" + _p(enumerator + ENUMERATOR_BUNDLES)) + b"\xc3", timeout=90)
    # Until this call the game loads all of FoxGame/DLC again when a map opens.
    done = "RefreshDLCComplete"
    engine.call_event(b"\xa1" + _p(GENGINE) + b"\x8b\xb0" + _p(GENGINE_DLCMANAGER), objects.names.find({done})[done])
