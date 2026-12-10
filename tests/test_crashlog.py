"""Unit tests for crashlog capture/purge and CreateMiniDump RAM patches."""
from __future__ import annotations

import asyncio
import logging
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node import config as config_mod  # noqa: E402
from blr_node import crashlog  # noqa: E402
from blr_node import supervisor as supervisor_mod  # noqa: E402
from blr_node.game.process import Snapshot  # noqa: E402
from blr_node.supervisor import Supervisor  # noqa: E402

WINDOWS = sys.platform == "win32"
if WINDOWS:
    from blr_node.game.engine import PATCHES  # noqa: E402


SAMPLE_TXT = (
    "Address = 0x7523d444 (filename not found) [in C:\\WINDOWS\\System32\\KERNELBASE.dll]\n"
    "Address = 0x46f2a1   (filename not found) [in Z:\\opt\\blr\\client\\Binaries\\Win32\\BLR.exe]\n"
    "Address = 0x4721a7   (filename not found) [in Z:\\opt\\blr\\client\\Binaries\\Win32\\BLR.exe]\n"
)


class CrashlogUnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.exe = self.root / "Live" / "Binaries" / "Win32" / "BLR.exe"
        self.exe.parent.mkdir(parents=True, exist_ok=True)
        self.exe.write_bytes(b"MZ")
        self.logs_dir = self.root / "Live" / "FoxGame" / "Logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.user_profile = self.root / "UserProfile"
        self.user_profile.mkdir(parents=True, exist_ok=True)
        env_patch = mock.patch.dict(os.environ, {"USERPROFILE": str(self.user_profile)})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_purge_deletes_dumps_txts_and_backups_preserves_protected_files(self):
        dmp = self.logs_dir / "BLR-v1.40-2026.12.06-12.00.00.dmp"
        full_dmp = self.logs_dir / "BLR-v1.40-2026.12.06-12.00.00_FULL.dmp"
        mdmp = self.logs_dir / "extra.mdmp"
        txt = self.logs_dir / "BLR-v1.40-2026.12.06-12.00.00.txt"
        launch_bak = self.logs_dir / "Launch-backup-2026.12.06-11.00.00.log"
        blr_bak = self.logs_dir / "BLR-backup-2026.12.06-11.00.00.log"
        keep_marker = self.logs_dir / "DO_NOT_DELETE.txt"
        keep_launch = self.logs_dir / "Launch.log"

        dmp.write_bytes(b"a" * 1024)
        full_dmp.write_bytes(b"b" * 4096)
        mdmp.write_bytes(b"c" * 512)
        txt.write_text(SAMPLE_TXT, encoding="utf-8")
        launch_bak.write_text("old launch log\n", encoding="utf-8")
        blr_bak.write_text("old blr log\n", encoding="utf-8")
        keep_marker.write_text("keep me", encoding="utf-8")
        keep_launch.write_text("active launch log\n", encoding="utf-8")

        expected_bytes = sum(p.stat().st_size for p in (dmp, full_dmp, mdmp, txt, launch_bak, blr_bak))
        deleted, reclaimed = crashlog.purge_crash_files(self.exe)

        self.assertEqual(deleted, 6)
        self.assertEqual(reclaimed, expected_bytes)
        for gone in (dmp, full_dmp, mdmp, txt, launch_bak, blr_bak):
            self.assertFalse(gone.exists(), f"{gone.name} should have been deleted")
        self.assertTrue(keep_marker.exists(), "DO_NOT_DELETE.txt must be preserved")
        self.assertTrue(keep_launch.exists(), "active Launch.log must be preserved")

    def test_collect_extracts_utf8_stack_and_launch_critical(self):
        now = time.time()
        txt = self.logs_dir / "BLR-v1.40-2026.12.06-12.05.00.txt"
        txt.write_text(SAMPLE_TXT, encoding="utf-8")
        full_dmp = self.logs_dir / "BLR-v1.40-2026.12.06-12.05.00_FULL.dmp"
        full_dmp.write_bytes(b"x" * 2048)
        launch = self.logs_dir / "Launch.log"
        launch.write_text(
            "[0010.00] Log: Normal line\n"
            "[0012.34] Log: === Critical error: ===\n"
            "[0012.34] Critical: appError called: Assertion failed: GWorld != NULL\n",
            encoding="utf-8",
        )

        summary, deleted, reclaimed = crashlog.collect_and_purge(self.exe, since_ts=now - 10)
        self.assertIn("0x7523d444 [KERNELBASE.dll]", summary)
        self.assertIn("0x46f2a1 [BLR.exe]", summary)
        self.assertIn("appError called: Assertion failed: GWorld != NULL", summary)
        self.assertEqual(deleted, 2)
        self.assertGreaterEqual(reclaimed, 2048)
        self.assertFalse(txt.exists())
        self.assertFalse(full_dmp.exists())
        self.assertTrue(launch.exists())

    def test_collect_decodes_utf16le_with_and_without_bom(self):
        for bom in (True, False):
            txt = self.logs_dir / f"BLR-v1.40-utf16-{int(bom)}.txt"
            raw = SAMPLE_TXT.encode("utf-16" if bom else "utf-16-le")
            txt.write_bytes(raw)
            summary, deleted, _ = crashlog.collect_and_purge(self.exe, since_ts=time.time() - 10)
            self.assertIn("0x46f2a1 [BLR.exe]", summary, f"bom={bom}")
            self.assertEqual(deleted, 1)

    def test_old_crash_txt_before_since_ts_is_not_attributed_but_still_purged(self):
        txt = self.logs_dir / "BLR-v1.40-old.txt"
        txt.write_text(SAMPLE_TXT, encoding="utf-8")
        old_ts = time.time() - 600
        os.utime(txt, (old_ts, old_ts))

        summary, deleted, _ = crashlog.collect_and_purge(self.exe, since_ts=time.time() - 5)
        self.assertEqual(summary, "")
        self.assertEqual(deleted, 1)
        self.assertFalse(txt.exists())

    def test_discovers_user_docs_logs_dir(self):
        docs_logs = self.user_profile / "Documents" / "My Games" / "Blacklight Retribution" / "FoxGame" / "Logs"
        docs_logs.mkdir(parents=True, exist_ok=True)
        user_dmp = docs_logs / "BLR-v1.40-user.dmp"
        user_dmp.write_bytes(b"u" * 777)
        game_dmp = self.logs_dir / "BLR-v1.40-game.dmp"
        game_dmp.write_bytes(b"g" * 333)

        dirs = crashlog.log_dirs(self.exe)
        self.assertEqual(len(dirs), 2)
        deleted, reclaimed = crashlog.purge_crash_files(self.exe)
        self.assertEqual(deleted, 2)
        self.assertEqual(reclaimed, 1110)
        self.assertFalse(user_dmp.exists())
        self.assertFalse(game_dmp.exists())


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _CrashFakeGame:
    def __init__(self, exe, port, url, args, tick_rate, layout, login_host=""):
        self.port, self.pid = port, 9100
        self.proc = None
        self.alive_flag = True
        self.code = 0xC0000005
        self.boot_error: Exception | None = None
        self.cancelled = threading.Event()
        self.next = Snapshot(map="FoxEntry", level="Centre", game="FoxGameMP_OS", game_status=3, game_status_known=True)

    def boot(self, timeout):
        if self.boot_error:
            raise self.boot_error

    def cancel(self):
        self.cancelled.set()

    def stop(self):
        self.alive_flag = False

    def alive(self):
        return self.alive_flag

    def exit_code(self):
        return None if self.alive_flag else self.code

    def relisten(self):
        return False

    def ensure_onslaught_ready(self):
        return True

    def steer_rotation(self, map_name, next_name, game_class, min_players):
        return ""

    def snapshot(self):
        return self.next


class SupervisorCrashlogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.exe = self.root / "Live" / "Binaries" / "Win32" / "BLR.exe"
        self.exe.parent.mkdir(parents=True, exist_ok=True)
        self.exe.write_bytes(b"MZ")
        self.logs_dir = self.root / "Live" / "FoxGame" / "Logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        self.user_profile = self.root / "UserProfile"
        self.user_profile.mkdir(parents=True, exist_ok=True)
        env_patch = mock.patch.dict(os.environ, {"USERPROFILE": str(self.user_profile)})
        env_patch.start()
        self.addCleanup(env_patch.stop)

        cfg = config_mod.Config(path=self.root / "config.toml", data_dir=self.root / "data")
        cfg.blr_exe = str(self.exe)
        cfg.max_servers = 2
        cfg.port_range = (7777, 7778)
        cfg.poll = 0.05
        self.events: list[dict] = []

        async def emit(msg):
            self.events.append(msg)

        self.sup = Supervisor(cfg, emit)
        self.sup.game_factory = _CrashFakeGame
        old = supervisor_mod.RESTART_DELAYS
        supervisor_mod.RESTART_DELAYS = (0.05,)
        self.addCleanup(setattr, supervisor_mod, "RESTART_DELAYS", old)

        self.handler = _ListHandler()
        old_level = supervisor_mod.logger.level
        supervisor_mod.logger.setLevel(logging.INFO)
        supervisor_mod.logger.addHandler(self.handler)
        self.addCleanup(supervisor_mod.logger.setLevel, old_level)
        self.addCleanup(supervisor_mod.logger.removeHandler, self.handler)
        self.addAsyncCleanup(self.sup.stop_all)

    async def test_startup_run_purges_existing_crash_files(self):
        stale_dmp = self.logs_dir / "BLR-v1.40-old_FULL.dmp"
        stale_dmp.write_bytes(b"z" * 4096)
        keep_marker = self.logs_dir / "DO_NOT_DELETE.txt"
        keep_marker.write_text("ok", encoding="utf-8")

        task = asyncio.create_task(self.sup.run())
        await asyncio.sleep(0.12)
        self.sup._stopping = True
        await asyncio.wait_for(task, 2)

        self.assertFalse(stale_dmp.exists())
        self.assertTrue(keep_marker.exists())
        self.assertTrue(
            any("purged 1 crash/backup log file(s)" in r.getMessage() for r in self.handler.records),
            [r.getMessage() for r in self.handler.records],
        )

    async def test_poll_crash_logs_stack_and_context_and_purges(self):
        spec = config_mod.ServerSpec(name="OS1", map="Centre", mode="OS", persistent=False)
        slot = await self.sup.start(spec)
        await self.sup._poll(slot)

        txt = self.logs_dir / "BLR-v1.40-crash.txt"
        txt.write_text(SAMPLE_TXT, encoding="utf-8")
        dmp = self.logs_dir / "BLR-v1.40-crash_FULL.dmp"
        dmp.write_bytes(b"d" * 2048)

        slot.game.alive_flag = False
        await self.sup._poll(slot)

        self.assertFalse(txt.exists())
        self.assertFalse(dmp.exists())
        errors = [r.getMessage() for r in self.handler.records if r.levelno >= logging.ERROR]
        self.assertTrue(errors, "expected ERROR log on crash")
        msg = errors[-1]
        self.assertIn("0x46f2a1 [BLR.exe]", msg)
        self.assertIn("map=Centre", msg)
        self.assertIn("mode=OS", msg)
        self.assertIn("gs=3", msg)
        self.assertIn("uptime=", msg)

    async def test_boot_failure_logs_stack_and_purges(self):
        def failing_factory(*args, **kwargs):
            g = _CrashFakeGame(*args, **kwargs)
            g.boot_error = RuntimeError("BLR.exe exited during DLC (code 3221225477)")
            return g

        self.sup.game_factory = failing_factory
        txt = self.logs_dir / "BLR-v1.40-bootfail.txt"
        txt.write_text(SAMPLE_TXT, encoding="utf-8")

        spec = config_mod.ServerSpec(name="OSBoot", map="Centre", mode="OS", persistent=False)
        with self.assertRaises(ValueError):
            await self.sup.start(spec, wait=True)

        self.assertFalse(txt.exists())
        errors = [r.getMessage() for r in self.handler.records if r.levelno >= logging.ERROR]
        self.assertTrue(errors)
        self.assertIn("0x46f2a1 [BLR.exe]", errors[-1])
        self.assertIn("mode=OS", errors[-1])


def _va_to_file_offset(pe: bytes, va: int) -> int:
    e_lfanew = struct.unpack_from("<I", pe, 0x3C)[0]
    num_sections = struct.unpack_from("<H", pe, e_lfanew + 6)[0]
    opt_size = struct.unpack_from("<H", pe, e_lfanew + 20)[0]
    opt_off = e_lfanew + 24
    image_base = struct.unpack_from("<I", pe, opt_off + 28)[0]
    rva = va - image_base
    sec_off = opt_off + opt_size
    for i in range(num_sections):
        off = sec_off + i * 40
        virt_size, virt_addr, raw_size, raw_ptr = struct.unpack_from("<4I", pe, off + 8)
        span = max(virt_size, raw_size)
        if virt_addr <= rva < virt_addr + span:
            return raw_ptr + (rva - virt_addr)
    raise AssertionError(f"VA {va:#x} not inside any PE section")


STOCK_BLR_EXE = (
    Path(__file__).resolve().parents[1]
    / "client"
    / "Binaries"
    / "Win32"
    / "BLR.exe"
)


@unittest.skipUnless(WINDOWS, "engine module requires Win32")
class MinidumpPatchBinaryTests(unittest.TestCase):
    def test_patch_entries_have_matching_lengths_and_include_minidump_sites(self):
        addrs = {addr for addr, _, _, _ in PATCHES}
        self.assertIn(0xC54961, addrs)
        self.assertIn(0xC54AE0, addrs)
        self.assertIn(0xBF8EE7, addrs)
        region_patch = next((orig, patched) for addr, orig, patched, _ in PATCHES if addr == 0xBF8EE7)
        self.assertEqual(region_patch, ("0fb606", "31c090"))
        for addr, orig, patched, _ in PATCHES:
            orig_b = bytes.fromhex(orig)
            patched_b = bytes.fromhex(patched)
            self.assertEqual(len(orig_b), len(patched_b), f"length mismatch at {addr:#x}")

    @unittest.skipUnless(STOCK_BLR_EXE.is_file(), f"stock BLR.exe not present at {STOCK_BLR_EXE}")
    def test_all_patches_match_stock_v140_blr_exe(self):
        pe = STOCK_BLR_EXE.read_bytes()
        for addr, orig, _, why in PATCHES:
            expected = bytes.fromhex(orig)
            file_off = _va_to_file_offset(pe, addr)
            actual = pe[file_off:file_off + len(expected)]
            self.assertEqual(actual, expected, f"mismatch at {addr:#x} ({why})")


if __name__ == "__main__":
    unittest.main()
