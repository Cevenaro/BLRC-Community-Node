"""Tests for blr_node.dlc (UPK GUID reader, stock-folder protection, atomic apply, and remove)."""
from __future__ import annotations

import hashlib
import io
import json
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

from blr_node.dlc import DlcStore, NodeDlcError, read_upk_header_guid


def _fake_v841_upk(guid_bytes: bytes = b"\x11" * 16, ver: int = 841) -> bytes:
    buf = bytearray(struct.pack("<IHHi", 0x9E2A83C1, ver, 2, 128))
    buf += struct.pack("<i", 5) + b"None\x00"  # folder
    buf += struct.pack("<8I", 0x02880009, 0, 128, 0, 128, 0, 128, 128)
    buf += struct.pack("<4I", 128, 0, 0, 0)  # ie_guids(12) + thumb(4)
    buf += guid_bytes[:16]
    buf += bytes(64)
    return bytes(buf)


class NodeDlcTests(unittest.TestCase):
    def test_upk_guid_reader_and_apply_remove(self):
        guid = bytes.fromhex("f23d9d82befa5590b6f6d043dd73ae62")
        upk_raw = _fake_v841_upk(guid)
        ver, lic, ghex = read_upk_header_guid(upk_raw)
        self.assertEqual((ver, lic, ghex), (841, 2, "f23d9d82befa5590b6f6d043dd73ae62"))

        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "Live"
            (live / "FoxGame" / "DLC" / "PCConsole" / "WeaponDLC6").mkdir(parents=True)
            store = DlcStore(live)
            # Stock WeaponDLC6 is ignored in custom scan and cannot be overwritten or deleted
            self.assertEqual(store.scan()["bundles"], {})
            with self.assertRaises(NodeDlcError):
                store.remove("WeaponDLC6")

            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("FoxGame/DLC/PCConsole/WeaponDLC_CompoundBow/FoxGameContent_DLC_Bow_SF.upk", upk_raw)
                zf.writestr("FoxGame/DLC/PCConsole/WeaponDLC_CompoundBow/PCConsole-FoxEngine.ini", "[Engine.PackagesToFullyLoadForDLC]\n")
            pack_bytes = zbuf.getvalue()
            sha = hashlib.sha256(pack_bytes).hexdigest()

            res = store.apply("compound-bow", "WeaponDLC_CompoundBow", pack_bytes, sha, {"version": "1.0.0"})
            self.assertEqual(res["bundle_dir"], "WeaponDLC_CompoundBow")
            bundles = res["dlc"]["bundles"]
            self.assertIn("WeaponDLC_CompoundBow", bundles)
            self.assertEqual(
                bundles["WeaponDLC_CompoundBow"]["packages"]["FoxGameContent_DLC_Bow_SF"],
                "f23d9d82befa5590b6f6d043dd73ae62",
            )

            # Reject v893 UPKs!
            bad_zip = io.BytesIO()
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("FoxGameContent_DLC_Bow_SF.upk", _fake_v841_upk(guid, ver=893))
            with self.assertRaises(NodeDlcError):
                store.apply("compound-bow", "WeaponDLC_CompoundBow", bad_zip.getvalue())

            # Remove custom bundle cleanly
            rem = store.remove("WeaponDLC_CompoundBow")
            self.assertTrue(rem["removed"])
            self.assertEqual(rem["dlc"]["bundles"], {})


if __name__ == "__main__":
    unittest.main()
