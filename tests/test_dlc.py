"""Tests for blr_node.dlc (UPK GUID reader, stock-folder protection, atomic apply, and remove)."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import stat
import struct
import tempfile
import unittest
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

import blr_node.dlc as dlc_mod
from blr_node.config import Config, ServerSpec
from blr_node.dlc import (
    RESERVED_INVALID_DIRS,
    DlcStore,
    NodeDlcError,
    _check_bundle_dir,
    read_upk_header_guid,
)
from blr_node.game.process import Snapshot
from blr_node.link import Link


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
            self.assertEqual(rem["dlc"]["stray_nested"], [])
            self.assertEqual(rem["dlc"]["warnings"], [])

    def test_weapon_balance_revert_deletes_stale_ini_and_cdo_files(self):
        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "Live"
            (live / "FoxGame" / "DLC" / "PCConsole").mkdir(parents=True)
            store = DlcStore(live)
            zz = live / "FoxGame" / "DLC" / "PCConsole" / "ZZ_WeaponBalance"

            def _make_pack(files: dict[str, bytes]) -> tuple[bytes, str]:
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as zf:
                    for name, data in files.items():
                        zf.writestr(f"FoxGame/DLC/PCConsole/ZZ_WeaponBalance/{name}", data)
                raw = buf.getvalue()
                return raw, hashlib.sha256(raw).hexdigest()

            # Rev 1: SMGi INI + FoxUnlocks INI + CDO manifest + metadata
            p1, s1 = _make_pack({
                "FoxSMGi.ini": b"[FoxGameContent_DLC1.FoxWeapon_SMGi]\r\nRateOfFire=900\r\n",
                "FoxUnlocks.ini": b"[FoxGame.FoxUnlockInfo]\r\n!DepotPresets=ClearArray\r\n",
                ".blr-balance-cdo.txt": b"Default__FoxProjectile_FragGrenade|Damage|f|500\n",
                ".blr-balance.json": b'{"revision":1}\n',
            })
            store.apply("weapon-balance", "ZZ_WeaponBalance", p1, s1, {"version": "r1"})
            self.assertTrue((zz / "FoxSMGi.ini").is_file())
            self.assertTrue((zz / "FoxUnlocks.ini").is_file())
            self.assertTrue((zz / ".blr-balance-cdo.txt").is_file())

            # Rev 2: partial revert -> only FoxMiniGun.ini + metadata remain; old files must be deleted!
            p2, s2 = _make_pack({
                "FoxMiniGun.ini": b"[FoxGameContent_WPNC.FoxWeapon_MiniGun]\r\nInstantHitDamage[0]=45\r\n",
                ".blr-balance.json": b'{"revision":2}\n',
            })
            store.apply("weapon-balance", "ZZ_WeaponBalance", p2, s2, {"version": "r2"})
            self.assertFalse((zz / "FoxSMGi.ini").exists())
            self.assertFalse((zz / "FoxUnlocks.ini").exists())
            self.assertFalse((zz / ".blr-balance-cdo.txt").exists())
            self.assertTrue((zz / "FoxMiniGun.ini").is_file())

            # Rev 3: full revert to stock -> only .blr-balance.json + .blr-dlc.json remain
            p3, s3 = _make_pack({".blr-balance.json": b'{"revision":3}\n'})
            store.apply("weapon-balance", "ZZ_WeaponBalance", p3, s3, {"version": "r3"})
            self.assertFalse((zz / "FoxMiniGun.ini").exists())
            self.assertTrue((zz / ".blr-balance.json").is_file())
            detailed = store.scan(detailed=True)["bundles"]["ZZ_WeaponBalance"]
            self.assertEqual([f["name"] for f in detailed["files"]], [".blr-balance.json"])
            self.assertEqual(detailed["pack_sha256"], s3)

    def test_reserved_foxgame_bundle_dir_rejected(self):
        self.assertIn("foxgame", RESERVED_INVALID_DIRS)
        for bad in ("FoxGame", "foxgame", "FOXGAME"):
            with self.assertRaises(NodeDlcError):
                _check_bundle_dir(bad)

        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "Live"
            (live / "FoxGame" / "DLC" / "PCConsole").mkdir(parents=True)
            store = DlcStore(live)
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("FoxLoadout.ini", "[FoxGame.FoxLoadoutInfo]\n")
            with self.assertRaises(NodeDlcError):
                store.apply("foxgame", "FoxGame", zbuf.getvalue())
            with self.assertRaises(NodeDlcError):
                store.remove("FoxGame")

    def test_scan_detects_stray_nested_foxgame_without_treating_as_bundle(self):
        guid = bytes.fromhex("8761a3ba924a5256b68deb71f6ced380")
        upk_raw = _fake_v841_upk(guid)
        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "Live"
            pcc = live / "FoxGame" / "DLC" / "PCConsole"

            # Valid custom bundle alongside stray nested FoxGame extraction
            valid = pcc / "WeaponDLC_AR3"
            valid.mkdir(parents=True)
            (valid / "FoxGameContent_DLC_AR3_SF.upk").write_bytes(upk_raw)
            (valid / "FoxLoadout.ini").write_text("[FoxGame.FoxLoadoutInfo]\n+PrimaryWeaponNames=FoxWeapon_AR3\n", encoding="utf-8")

            stray = pcc / "FoxGame" / "DLC" / "PCConsole" / "WeaponDLC_CompoundBow"
            stray.mkdir(parents=True)
            (stray / "FoxLoadout.ini").write_text(
                "[FoxGame.FoxLoadoutInfo]\n+PrimaryWeaponNames=FoxWeapon_CompoundBow\n",
                encoding="utf-8",
            )
            (stray / "FoxGameContent_DLC_Bow_SF.upk").write_bytes(upk_raw)

            # Non-reserved stray nested extraction (no top-level bundle files)
            stray2 = pcc / "LiveExtract" / "WeaponDLC_CR2"
            stray2.mkdir(parents=True)
            (stray2 / "FoxWeapon.ini").write_text("[Weapon]\n", encoding="utf-8")

            store = DlcStore(live)
            with self.assertLogs("DLC", level="WARNING") as cm:
                scanned = store.scan(detailed=True)

            # Only the valid bundle is in bundles; FoxGame and LiveExtract are excluded
            self.assertEqual(list(scanned["bundles"].keys()), ["WeaponDLC_AR3"])
            self.assertNotIn("FoxGame", scanned["bundles"])
            self.assertNotIn("LiveExtract", scanned["bundles"])

            stray_by_dir = {entry["dir"]: entry for entry in scanned["stray_nested"]}
            self.assertIn("FoxGame", stray_by_dir)
            self.assertTrue(stray_by_dir["FoxGame"]["reserved"])
            self.assertTrue(stray_by_dir["FoxGame"]["has_loadout_ini"])
            self.assertIn(
                "FoxGame/DLC/PCConsole/WeaponDLC_CompoundBow/FoxLoadout.ini",
                stray_by_dir["FoxGame"]["nested_files"],
            )
            self.assertIn(
                "FoxGame/DLC/PCConsole/WeaponDLC_CompoundBow/FoxGameContent_DLC_Bow_SF.upk",
                stray_by_dir["FoxGame"]["nested_files"],
            )

            self.assertIn("LiveExtract", stray_by_dir)
            self.assertFalse(stray_by_dir["LiveExtract"]["reserved"])
            self.assertFalse(stray_by_dir["LiveExtract"]["has_loadout_ini"])
            self.assertEqual(
                stray_by_dir["LiveExtract"]["nested_files"],
                ["LiveExtract/WeaponDLC_CR2/FoxWeapon.ini"],
            )

            self.assertEqual(len(scanned["warnings"]), 2)
            self.assertTrue(any("FoxGame" in w and "FoxLoadout.ini" in w for w in scanned["warnings"]))
            self.assertTrue(any("FoxGame" in line and "FoxLoadout.ini" in line for line in cm.output))

    def test_apply_retries_transient_winerror5_and_cleans_readonly_backup(self):
        guid1 = bytes.fromhex("11111111111111111111111111111111")
        guid2 = bytes.fromhex("22222222222222222222222222222222")

        def _make_pack(guid: bytes) -> tuple[bytes, str]:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("FoxGame/DLC/PCConsole/WeaponDLC_CompoundBow/FoxGameContent_DLC_Bow_SF.upk", _fake_v841_upk(guid))
            raw = buf.getvalue()
            return raw, hashlib.sha256(raw).hexdigest()

        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "Live"
            pcc = live / "FoxGame" / "DLC" / "PCConsole"
            pcc.mkdir(parents=True)
            store = DlcStore(live)

            p1, s1 = _make_pack(guid1)
            store.apply("compound-bow", "WeaponDLC_CompoundBow", p1, s1, {"version": "1.1.0"})

            # Pre-seed a stale read-only .backup-WeaponDLC_CompoundBow directory AND mark target file read-only
            stale_backup = pcc / ".backup-WeaponDLC_CompoundBow"
            stale_backup.mkdir()
            stale_file = stale_backup / "stale.upk"
            stale_file.write_bytes(b"old-backup")
            os.chmod(stale_file, stat.S_IREAD)
            target_upk = pcc / "WeaponDLC_CompoundBow" / "FoxGameContent_DLC_Bow_SF.upk"
            os.chmod(target_upk, stat.S_IREAD)

            # Simulate 2 transient WinError 5 failures on os.replace(target -> backup) before succeeding
            real_replace = os.replace
            calls = {"n": 0}

            def flaky_replace(src, dst):
                if Path(src).name == "WeaponDLC_CompoundBow" and Path(dst).name == ".backup-WeaponDLC_CompoundBow":
                    calls["n"] += 1
                    if calls["n"] <= 2:
                        err = PermissionError(13, "Access is denied", str(src), 5)
                        err.winerror = 5
                        raise err
                return real_replace(src, dst)

            p2, s2 = _make_pack(guid2)
            with (
                mock.patch.object(dlc_mod, "FS_RETRY_DELAY", 0.0),
                mock.patch.object(dlc_mod, "FS_RETRY_ATTEMPTS", 5),
                mock.patch.object(os, "replace", side_effect=flaky_replace),
            ):
                res = store.apply("compound-bow", "WeaponDLC_CompoundBow", p2, s2, {"version": "1.2.0"})

            self.assertEqual(calls["n"], 3)
            self.assertFalse(stale_backup.exists())
            self.assertEqual(
                res["dlc"]["bundles"]["WeaponDLC_CompoundBow"]["packages"]["FoxGameContent_DLC_Bow_SF"],
                guid2.hex(),
            )

            # Mark installed file read-only and verify remove() clears read-only & retries transient WinError 5
            os.chmod(target_upk, stat.S_IREAD)
            real_rmtree = dlc_mod.shutil.rmtree
            rm_calls = {"n": 0}

            def flaky_rmtree(path, *args, **kwargs):
                if Path(path).name == "WeaponDLC_CompoundBow":
                    rm_calls["n"] += 1
                    if rm_calls["n"] == 1:
                        err = PermissionError(13, "Access is denied", str(path), 5)
                        err.winerror = 5
                        raise err
                return real_rmtree(path, *args, **kwargs)

            with (
                mock.patch.object(dlc_mod, "FS_RETRY_DELAY", 0.0),
                mock.patch.object(dlc_mod, "FS_RETRY_ATTEMPTS", 4),
                mock.patch.object(dlc_mod.shutil, "rmtree", side_effect=flaky_rmtree),
            ):
                rem = store.remove("WeaponDLC_CompoundBow")
            self.assertTrue(rem["removed"])
            self.assertEqual(rm_calls["n"], 2)
            self.assertFalse((pcc / "WeaponDLC_CompoundBow").exists())

    def test_pack_limits_are_500mb(self):
        self.assertEqual(dlc_mod.MAX_PACK_ZIP_BYTES, 500 * 1024 * 1024)
        self.assertEqual(dlc_mod.MAX_PACK_UNCOMP_BYTES, 2 * 1024 * 1024 * 1024)
        self.assertEqual(dlc_mod.MAX_PACK_FILES, 200)

    def test_pack_over_old_12mb_limit_is_accepted(self):
        guid = bytes.fromhex("0a0b0c0d0e0f10111213141516171819")
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("FoxGame/DLC/PCConsole/Maps302/Outpost.upk", _fake_v841_upk(guid) + os.urandom(13 * 1024 * 1024))
        pack = zbuf.getvalue()
        self.assertGreater(len(pack), 12 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "Live"
            (live / "FoxGame" / "DLC" / "PCConsole").mkdir(parents=True)
            store = DlcStore(live)
            store.validate_pack("Maps302", pack)

    def test_large_pack_arrives_in_chunks_and_installs_from_disk(self):
        guid = bytes.fromhex("0a0b0c0d0e0f10111213141516171819")
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("FoxGame/DLC/PCConsole/Maps302/Outpost.upk", _fake_v841_upk(guid) + os.urandom(300_000))
            zf.writestr("FoxGame/DLC/PCConsole/Maps302/FoxMapInfo.ini", "[Outpost FoxDataProvider_MapInfo]\n")
        pack = zbuf.getvalue()
        sha = hashlib.sha256(pack).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "Live"
            (live / "FoxGame" / "DLC" / "PCConsole").mkdir(parents=True)
            store = DlcStore(live)
            step = 100_000
            for off in range(0, len(pack), step):
                rep = store.stage_chunk("Maps302", off, len(pack), pack[off:off + step])
            self.assertEqual(rep["received"], len(pack))
            staged = store.staged_pack_path("Maps302")
            res = store.apply_file("maps-302", "Maps302", staged, sha, {"version": "1.0.0"})
            self.assertFalse(staged.exists())
            self.assertEqual(res["files"], ["FoxMapInfo.ini", "Outpost.upk"])
            self.assertEqual(res["dlc"]["bundles"]["Maps302"]["packages"]["Outpost"], guid.hex())
            marker = json.loads((live / "FoxGame/DLC/PCConsole/Maps302" / dlc_mod.DLC_MARKER).read_text())
            self.assertEqual(marker["pack_sha256"], sha)

    def test_chunk_order_size_and_sha_checks(self):
        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "Live"
            (live / "FoxGame" / "DLC" / "PCConsole").mkdir(parents=True)
            store = DlcStore(live)
            with self.assertRaises(NodeDlcError):
                store.stage_chunk("Maps302", 10, 100, b"x" * 10)
            with self.assertRaises(NodeDlcError):
                store.stage_chunk("Maps302", 0, dlc_mod.MAX_PACK_ZIP_BYTES + 1, b"x")
            store.stage_chunk("Maps302", 0, 20, b"x" * 10)
            with self.assertRaises(NodeDlcError):
                store.stage_chunk("Maps302", 10, 20, b"x" * 11)
            with self.assertRaises(NodeDlcError):
                store.stage_chunk("HeloDeck", 0, 20, b"x")
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("Outpost.upk", _fake_v841_upk())
            store.stage_chunk("Maps302", 0, len(zbuf.getvalue()), zbuf.getvalue())
            with self.assertRaises(NodeDlcError):
                store.apply_file("maps-302", "Maps302", store.staged_pack_path("Maps302"), "00" * 32)


@dataclass
class _FakeSlot:
    key: str
    spec: ServerSpec
    port: int
    snapshot: Snapshot = field(default_factory=Snapshot)
    players: dict = field(default_factory=dict)
    held: bool = False


class _FakeSupervisor:
    def __init__(self, events: list[str], slots: list[_FakeSlot]):
        self.events = events
        self.slots: dict[str, _FakeSlot] = {s.key: s for s in slots}
        self._stopping = False
        self.files_ready = asyncio.Event()

    async def stop(self, key: str, reason: str = "stopped", forget: bool = False, hold: bool = False) -> bool:
        self.events.append(f"stop:{key}")
        self.slots[key].held = hold
        return True

    async def bring_back(self, slot: _FakeSlot, wait: bool = True) -> _FakeSlot:
        self.events.append(f"start:{slot.key}")
        slot.held = False
        return slot

    async def restart(self, key: str) -> _FakeSlot:
        self.events.append(f"restart:{key}")
        return self.slots[key]


class _FakeWs:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))


class LinkDlcOrderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.live = self.tmp / "Live"
        (self.live / "FoxGame" / "DLC" / "PCConsole").mkdir(parents=True)
        cfg = Config(
            path=self.tmp / "config.toml",
            data_dir=self.tmp / "data",
            remote_control=True,
        )
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.link = Link(cfg)
        self.link.dlc = DlcStore(self.live)
        self.ws = _FakeWs()

    def _pack_b64(self, bundle_dir: str = "WeaponDLC_CompoundBow") -> tuple[str, str]:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(f"FoxGame/DLC/PCConsole/{bundle_dir}/FoxGameContent_DLC_Bow_SF.upk", _fake_v841_upk())
        raw = buf.getvalue()
        return base64.b64encode(raw).decode("ascii"), hashlib.sha256(raw).hexdigest()

    async def _send_order(self, kind: str, **fields) -> dict:
        reply = {"type": "ack", "id": 42, "ok": True}
        await self.link._run_order(self.ws, kind, 42, {"type": kind, **fields}, reply)
        return self.ws.sent[-1]

    def _make_slots(self, *, occupied_first: bool = False) -> list[_FakeSlot]:
        s1 = _FakeSlot(
            key="7777",
            spec=ServerSpec(name="Slot 1", map="Metro", mode="TDM", port=7777),
            port=7777,
            snapshot=Snapshot(connections=1 if occupied_first else 0),
        )
        s2 = _FakeSlot(
            key="7778",
            spec=ServerSpec(name="Slot 2", map="OffShore", mode="TDM", port=7778),
            port=7778,
            snapshot=Snapshot(connections=0),
        )
        return [s1, s2]

    async def test_dlc_apply_immediate_stops_servers_before_swap_and_restarts(self):
        for restart_value in ("immediate", "now"):
            with self.subTest(restart=restart_value):
                events: list[str] = []
                sup = _FakeSupervisor(events, self._make_slots(occupied_first=True))
                self.link.supervisor = sup
                pack_b64, sha = self._pack_b64()
                real_apply = self.link.dlc.apply

                def tracked_apply(*args, **kwargs):
                    events.append("apply")
                    # All servers MUST already be stopped when apply runs!
                    self.assertTrue(all(s.held for s in sup.slots.values()))
                    return real_apply(*args, **kwargs)

                with mock.patch.object(self.link.dlc, "apply", side_effect=tracked_apply):
                    rep = await self._send_order(
                        "dlc_apply",
                        dlc_id="compound-bow",
                        bundle_dir="WeaponDLC_CompoundBow",
                        pack_b64=pack_b64,
                        sha256=sha,
                        manifest={"version": "1.2.0"},
                        restart=restart_value,
                    )

                self.assertTrue(rep["ok"], rep)
                self.assertEqual(sorted(rep["restarted_servers"]), ["7777", "7778"])
                self.assertEqual(rep["deferred_servers"], [])
                apply_idx = events.index("apply")
                self.assertEqual(sorted(events[:apply_idx]), ["stop:7777", "stop:7778"])
                self.assertEqual(sorted(events[apply_idx + 1 :]), ["start:7777", "start:7778"])
                self.assertEqual(sorted(sup.slots.keys()), ["7777", "7778"])

    async def test_dlc_apply_immediate_always_restarts_servers_when_apply_fails(self):
        events: list[str] = []
        sup = _FakeSupervisor(events, self._make_slots(occupied_first=True))
        self.link.supervisor = sup
        pack_b64, sha = self._pack_b64()

        def boom(*args, **kwargs):
            events.append("apply_boom")
            raise OSError("disk full")

        with mock.patch.object(self.link.dlc, "apply", side_effect=boom):
            rep = await self._send_order(
                "dlc_apply",
                dlc_id="compound-bow",
                bundle_dir="WeaponDLC_CompoundBow",
                pack_b64=pack_b64,
                sha256=sha,
                restart="immediate",
            )

        self.assertFalse(rep["ok"])
        self.assertIn("disk full", rep["error"])
        boom_idx = events.index("apply_boom")
        self.assertEqual(sorted(events[:boom_idx]), ["stop:7777", "stop:7778"])
        self.assertEqual(sorted(events[boom_idx + 1 :]), ["start:7777", "start:7778"])
        self.assertEqual(sorted(sup.slots.keys()), ["7777", "7778"])

    async def test_dlc_apply_when_empty_stops_empty_servers_before_swap(self):
        events: list[str] = []
        sup = _FakeSupervisor(events, self._make_slots(occupied_first=False))
        self.link.supervisor = sup
        pack_b64, sha = self._pack_b64()
        real_apply = self.link.dlc.apply

        def tracked_apply(*args, **kwargs):
            events.append("apply")
            self.assertTrue(all(s.held for s in sup.slots.values()))
            return real_apply(*args, **kwargs)

        with mock.patch.object(self.link.dlc, "apply", side_effect=tracked_apply):
            rep = await self._send_order(
                "dlc_apply",
                dlc_id="compound-bow",
                bundle_dir="WeaponDLC_CompoundBow",
                pack_b64=pack_b64,
                sha256=sha,
                restart="when_empty",
            )

        self.assertTrue(rep["ok"], rep)
        apply_idx = events.index("apply")
        self.assertEqual(sorted(events[:apply_idx]), ["stop:7777", "stop:7778"])
        self.assertEqual(sorted(events[apply_idx + 1 :]), ["start:7777", "start:7778"])

    async def test_dlc_apply_occupied_when_empty_and_none_return_clear_lock_error(self):
        for restart_value, expected_fragment in (
            ("when_empty", "active players"),
            ("none", "game server(s) are running"),
        ):
            with self.subTest(restart=restart_value):
                events: list[str] = []
                sup = _FakeSupervisor(events, self._make_slots(occupied_first=True))
                self.link.supervisor = sup
                pack_b64, sha = self._pack_b64()

                def locked(*args, **kwargs):
                    err = PermissionError(13, "Access is denied", "WeaponDLC_CompoundBow", 5)
                    err.winerror = 5
                    raise err

                with mock.patch.object(self.link.dlc, "apply", side_effect=locked):
                    rep = await self._send_order(
                        "dlc_apply",
                        dlc_id="compound-bow",
                        bundle_dir="WeaponDLC_CompoundBow",
                        pack_b64=pack_b64,
                        sha256=sha,
                        restart=restart_value,
                    )

                self.assertFalse(rep["ok"])
                self.assertEqual(events, [])  # Never kicked active players or stopped servers
                self.assertIn(expected_fragment, rep["error"])
                self.assertIn("Restart immediately", rep["error"])

    async def test_dlc_apply_invalid_pack_does_not_stop_servers(self):
        events: list[str] = []
        sup = _FakeSupervisor(events, self._make_slots(occupied_first=False))
        self.link.supervisor = sup
        pack_b64, _sha = self._pack_b64()

        rep = await self._send_order(
            "dlc_apply",
            dlc_id="compound-bow",
            bundle_dir="WeaponDLC_CompoundBow",
            pack_b64=pack_b64,
            sha256="0" * 64,
            restart="now",
        )
        self.assertFalse(rep["ok"])
        self.assertIn("sha256 mismatch", rep["error"])
        self.assertEqual(events, [])

    async def test_dlc_remove_immediate_stops_before_remove_and_restarts_on_success_and_failure(self):
        # Success path
        events: list[str] = []
        sup = _FakeSupervisor(events, self._make_slots(occupied_first=True))
        self.link.supervisor = sup
        pack_b64, sha = self._pack_b64()
        self.link.dlc.apply("compound-bow", "WeaponDLC_CompoundBow", base64.b64decode(pack_b64), sha)
        real_remove = self.link.dlc.remove

        def tracked_remove(bundle_dir):
            events.append("remove")
            self.assertTrue(all(s.held for s in sup.slots.values()))
            return real_remove(bundle_dir)

        with mock.patch.object(self.link.dlc, "remove", side_effect=tracked_remove):
            rep = await self._send_order("dlc_remove", bundle_dir="WeaponDLC_CompoundBow", restart="immediate")

        self.assertTrue(rep["ok"], rep)
        self.assertTrue(rep["removed"])
        rm_idx = events.index("remove")
        self.assertEqual(sorted(events[:rm_idx]), ["stop:7777", "stop:7778"])
        self.assertEqual(sorted(events[rm_idx + 1 :]), ["start:7777", "start:7778"])

        # Failure path: servers MUST still be restarted
        events2: list[str] = []
        sup2 = _FakeSupervisor(events2, self._make_slots(occupied_first=True))
        self.link.supervisor = sup2

        def boom_remove(_bundle_dir):
            events2.append("remove_boom")
            raise OSError("locked elsewhere")

        with mock.patch.object(self.link.dlc, "remove", side_effect=boom_remove):
            rep2 = await self._send_order("dlc_remove", bundle_dir="WeaponDLC_CompoundBow", restart="now")

        self.assertFalse(rep2["ok"])
        self.assertIn("locked elsewhere", rep2["error"])
        rm_idx2 = events2.index("remove_boom")
        self.assertEqual(sorted(events2[:rm_idx2]), ["stop:7777", "stop:7778"])
        self.assertEqual(sorted(events2[rm_idx2 + 1 :]), ["start:7777", "start:7778"])
        self.assertEqual(sorted(sup2.slots.keys()), ["7777", "7778"])

    async def test_dlc_chunks_then_staged_apply(self):
        self.link.supervisor = _FakeSupervisor([], [])
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("FoxGame/DLC/PCConsole/Maps302/Outpost.upk", _fake_v841_upk() + os.urandom(50_000))
        raw = buf.getvalue()
        sha = hashlib.sha256(raw).hexdigest()
        half = len(raw) // 2
        for off, part in ((0, raw[:half]), (half, raw[half:])):
            rep = await self._send_order("dlc_chunk", dlc_id="maps-302", bundle_dir="Maps302", offset=off,
                                         total=len(raw), data_b64=base64.b64encode(part).decode("ascii"))
            self.assertTrue(rep["ok"], rep)
        rep = await self._send_order("dlc_apply", dlc_id="maps-302", bundle_dir="Maps302", pack_staged=True,
                                     sha256=sha, manifest={"version": "1.0.0"}, restart="when_empty")
        self.assertTrue(rep["ok"], rep)
        self.assertTrue((self.live / "FoxGame/DLC/PCConsole/Maps302/Outpost.upk").is_file())
        self.assertFalse(self.link.dlc.staged_pack_path("Maps302").exists())


if __name__ == "__main__":
    unittest.main()
