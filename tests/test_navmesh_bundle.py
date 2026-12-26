"""Tests for embedded v1.40 bot navmesh pathing fixes (`blr_node.navmesh_bundle`)."""
from __future__ import annotations

import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from blr_node import navmesh_bundle
from blr_node.dlc import read_upk_header_guid

ROOT = Path(__file__).resolve().parent.parent


class NavmeshBundleTests(unittest.TestCase):
    def test_all_embedded_payloads_verify_and_have_v841_headers(self):
        items = navmesh_bundle.manifest()
        self.assertEqual(len(items), 6)
        rels = {item["rel"] for item in items}
        self.assertEqual(
            rels,
            {
                "Containment/Containment_Pathing.upk",
                "HeavyMetal/HeavyMetal_Pathing.upk",
                "HeloDeck/HeloDeck_Pathing.upk",
                "OffShore/Offshore_Pathing.upk",
                "Slumlord/Slumlord_Pathing.upk",
                "Vortex/Vortex_Pathing.upk",
            },
        )
        for item in items:
            raw = navmesh_bundle.load_payload(item["rel"])
            self.assertEqual(len(raw), item["size"])
            self.assertEqual(hashlib.sha256(raw).hexdigest(), item["sha256"])
            ver, lic, guid = read_upk_header_guid(raw[:256])
            self.assertEqual((ver, lic), (841, 2))
            self.assertEqual(guid, item["guid"])

    def test_apply_is_idempotent_backs_up_once_and_restores(self):
        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "Live"
            exe = live / "Binaries" / "Win32" / "BLR.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"MZ")
            pcc = live / "FoxGame" / "DLC" / "PCConsole"
            # Populate 2 of the 6 map folders; leave the other 4 absent to test skipping.
            (pcc / "HeloDeck").mkdir(parents=True)
            (pcc / "OffShore").mkdir(parents=True)
            stock_helo = b"STOCK-HELO-PATHING-DATA"
            stock_off = b"STOCK-OFFSHORE-PATHING-DATA"
            (pcc / "HeloDeck" / "HeloDeck_Pathing.upk").write_bytes(stock_helo)
            (pcc / "OffShore" / "Offshore_Pathing.upk").write_bytes(stock_off)

            first = navmesh_bundle.apply_navmesh_fixes(exe)
            self.assertEqual(
                sorted(first["applied"]),
                ["HeloDeck/HeloDeck_Pathing.upk", "OffShore/Offshore_Pathing.upk"],
            )
            self.assertEqual(first["unchanged"], [])
            self.assertEqual(len(first["skipped"]), 4)
            self.assertEqual(first["errors"], [])

            # Backups match original stock bytes, targets match embedded payloads.
            self.assertEqual(
                (pcc / "HeloDeck" / "HeloDeck_Pathing.upk.before-navmesh-fixes").read_bytes(),
                stock_helo,
            )
            self.assertEqual(
                (pcc / "OffShore" / "Offshore_Pathing.upk.before-navmesh-fixes").read_bytes(),
                stock_off,
            )
            self.assertEqual(
                (pcc / "HeloDeck" / "HeloDeck_Pathing.upk").read_bytes(),
                navmesh_bundle.load_payload("HeloDeck/HeloDeck_Pathing.upk"),
            )
            self.assertFalse((pcc / "Containment").exists())

            # Second run is a no-op (unchanged) and leaves backups intact.
            second = navmesh_bundle.apply_navmesh_fixes(exe)
            self.assertEqual(second["applied"], [])
            self.assertEqual(
                sorted(second["unchanged"]),
                ["HeloDeck/HeloDeck_Pathing.upk", "OffShore/Offshore_Pathing.upk"],
            )
            self.assertEqual(len(second["skipped"]), 4)
            self.assertEqual(second["errors"], [])

            # Restoring backups puts stock bytes back cleanly.
            restored = navmesh_bundle.restore_navmesh_backups(exe)
            self.assertEqual(
                sorted(restored),
                ["HeloDeck/HeloDeck_Pathing.upk", "OffShore/Offshore_Pathing.upk"],
            )
            self.assertEqual((pcc / "HeloDeck" / "HeloDeck_Pathing.upk").read_bytes(), stock_helo)
            self.assertEqual((pcc / "OffShore" / "Offshore_Pathing.upk").read_bytes(), stock_off)

    def test_imports_cleanly_without_site_packages(self):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c",
             f"import sys; sys.path.insert(0, {str(ROOT)!r}); import blr_node.navmesh_bundle as m; assert len(m.manifest()) == 6"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
