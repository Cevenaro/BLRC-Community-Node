"""Win32 process helpers, the job block of the engine, the outbox and the exe check (F18, F20)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node import config as config_mod  # noqa: E402
from blr_node.link import Link, Outbox  # noqa: E402

WINDOWS = sys.platform == "win32"
if WINDOWS:
    from blr_node.game import win32  # noqa: E402
    from blr_node.game.engine import (BLOCK_SIZE, CODE_CAPACITY, DATA_CAPACITY, GENGINE,  # noqa: E402
                                      GENGINE_LASTURL, JOB, JOB_DATA, MAILBOX, NET_OBJECT_NOTIFIES,
                                      NETDRIVER_OBJECT_NOTIFY, TARRAY_PTR_ADD_ITEM, Engine, JobTimeout)


def spawn_suspended() -> "win32.Process":
    exe, args = sys.executable, '-c "import time; time.sleep(120)"'
    return win32.Process.launch_suspended(exe, args, os.getcwd(), hidden=True)


# Like the game: makes a window, shows it itself, and shows it again later.
SHOWS_A_WINDOW = """
import ctypes, time
u = ctypes.WinDLL('user32')
u.CreateWindowExW.restype = ctypes.c_void_p
hwnd = ctypes.c_void_p(u.CreateWindowExW(0x40000, 'STATIC', 'bar', 0xCF0000, 0, 0, 160, 40, None, None, None, None))
msg = ctypes.create_string_buffer(64)
shown = 0
while True:
    if time.monotonic() - shown > 1:
        shown = time.monotonic()
        u.ShowWindow(hwnd, 5)
        u.ShowWindow(hwnd, 5)
    while u.PeekMessageW(msg, None, 0, 0, 1):
        u.DispatchMessageW(msg)
    time.sleep(0.01)
"""


@unittest.skipUnless(WINDOWS, "Win32 only")
class HiddenWindowTests(unittest.TestCase):
    def launch(self, folder: str) -> "win32.Process":
        script = Path(folder) / "window.py"
        script.write_text(SHOWS_A_WINDOW, encoding="utf-8")
        # Not the python.exe of a virtual environment: that one starts a second process, which has the window.
        exe = getattr(sys, "_base_executable", sys.executable)
        p = win32.Process.launch_suspended(exe, f'"{script}"', folder, hidden=True)
        self.addCleanup(p.close)
        self.addCleanup(p.terminate)
        p.resume()
        return p

    def visible(self, p) -> list[bool]:
        """Whether a window was on the screen, looked at every 10 ms for 4 seconds after it was made."""
        end = time.monotonic() + 30
        while not win32.windows_of(p.pid):
            self.assertLess(time.monotonic(), end, "no window")
            time.sleep(0.01)
        seen, end = [], time.monotonic() + 4
        while time.monotonic() < end:
            seen.append(any(win32.user32.IsWindowVisible(h) for h in win32.windows_of(p.pid)))
            time.sleep(0.01)
        return seen

    def test_a_window_the_game_shows_itself_is_hidden(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            p = self.launch(folder)
            seen = self.visible(p)
            self.assertLess(sum(seen) / len(seen), 0.2)
            time.sleep(0.2)
            win32.hide_windows(p.pid)
            for hwnd in win32.windows_of(p.pid):
                style = win32.user32.GetWindowLongW(hwnd, win32.GWL_EXSTYLE)
                self.assertTrue(style & win32.WS_EX_TOOLWINDOW)
                self.assertFalse(style & win32.WS_EX_APPWINDOW, "still on the taskbar")

    def test_hiding_at_launch_alone_is_not_enough(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, \
                mock.patch.object(win32, "hide_windows"):
            self.assertTrue(any(self.visible(self.launch(folder))))


@unittest.skipUnless(WINDOWS, "Win32 only")
class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            try:
                p.terminate()
            except OSError:
                pass
            p.close()

    def launch(self):
        p = spawn_suspended()
        self.procs.append(p)
        return p

    def test_write_is_verified_and_read_back(self):
        p = self.launch()
        block = p.alloc(0x1000)
        p.write(block, b"hello" * 100)
        self.assertEqual(p.read(block, 500), b"hello" * 100)
        p.write(block, b"")                                  # nothing to write is not an error

    def test_write_to_unmapped_memory_raises(self):
        p = self.launch()
        with self.assertRaises(win32.WinError):
            p.write(0x10, b"x")

    def test_lenient_reads_return_zero_but_strict_reads_raise(self):
        p = self.launch()
        self.assertEqual(p.u32(0x10), 0)                     # unmapped: lenient
        with p.strict_reads():
            with self.assertRaises(win32.MemoryReadError):
                p.u32(0x10)
            block = p.alloc(0x1000)
            self.assertEqual(p.u32(block), 0)                # a good read is fine
        self.assertEqual(p.u32(0x10), 0)                     # back to lenient outside the block

    def test_strict_mode_is_per_thread(self):
        p = self.launch()
        seen = []
        with p.strict_reads():
            t = threading.Thread(target=lambda: seen.append(p.u32(0x10)))
            t.start()
            t.join()
        self.assertEqual(seen, [0], "another thread was affected by this thread's strict block")

    def test_oversized_or_negative_tarray_is_refused_when_strict(self):
        p = self.launch()
        block = p.alloc(0x1000)
        import struct
        p.write(block, struct.pack("<Ii", 0x10000, 9999))
        self.assertEqual(p.tarray(block, 128), [])           # lenient: silently empty
        with p.strict_reads():
            with self.assertRaises(win32.MemoryReadError):
                p.tarray(block, 128)

    def test_terminate_waits_until_the_process_is_gone(self):
        p = self.launch()
        p.resume()
        self.assertTrue(p.alive())
        p.terminate()
        self.assertFalse(p.alive())
        p.terminate()                                        # already gone: not an error

    def test_terminate_failure_is_reported(self):
        p = self.launch()
        with mock.patch.object(win32.k32, "TerminateProcess", return_value=0):
            with self.assertRaises(win32.WinError):
                p.terminate()
        self.assertTrue(p.alive())                           # nothing was ended, and we were told

    def test_resume_failure_is_reported(self):
        p = self.launch()
        with mock.patch.object(win32.k32, "ResumeThread", return_value=0xFFFFFFFF):
            with self.assertRaises(win32.WinError):
                p.resume()

    def test_launch_without_the_kill_on_close_job_is_refused_and_cleaned_up(self):
        terminated, closed = [], []
        real_terminate, real_close = win32.k32.TerminateProcess, win32.k32.CloseHandle

        def terminate(handle, code):
            terminated.append(handle)
            return real_terminate(handle, code)

        def close(handle):
            closed.append(handle)
            return real_close(handle)

        with mock.patch.object(win32.k32, "AssignProcessToJobObject", return_value=0), \
                mock.patch.object(win32.k32, "TerminateProcess", side_effect=terminate), \
                mock.patch.object(win32.k32, "CloseHandle", side_effect=close):
            with self.assertRaises(win32.WinError) as caught:
                spawn_suspended()
        self.assertIn("AssignProcessToJobObject", str(caught.exception))
        self.assertEqual(len(terminated), 1, "the suspended process was left running")
        self.assertEqual(len(closed), 2, "process and thread handles must both be closed")


class FakeProc:
    """Memory of a game process: a dict of dwords. A job written to the mailbox is 'run' by `game_thread`."""

    def __init__(self, base: int):
        self.base = base
        self.mem: dict[int, int] = {}
        self.blobs: dict[int, bytes] = {}
        self.writes: list[tuple[int, bytes]] = []
        self.alive_flag = True
        self.game_thread_runs = True
        self.run_delay = 0.0
        self.on_job = None

    def alive(self):
        return self.alive_flag

    def u32(self, address):
        return self.mem.get(address, 0)

    def read(self, address, size):
        return self.blobs.get(address, bytes(size))[:size]

    def write(self, address, data):
        self.writes.append((address, bytes(data)))
        if address == self.base + MAILBOX:
            value = int.from_bytes(data, "little")
            self.mem[address] = value
            if value and self.game_thread_runs:
                threading.Thread(target=self._game_thread, args=(address,), daemon=True).start()
        else:
            self.blobs[address] = bytes(data)

    def _game_thread(self, mailbox):
        time.sleep(self.run_delay)
        if self.on_job:
            self.on_job()
        if self.mem.get(mailbox):
            self.mem[mailbox] = 0


@unittest.skipUnless(WINDOWS, "imports the Win32 helpers")
class EngineJobTests(unittest.TestCase):
    def setUp(self):
        self.proc = FakeProc(0x5000000)
        self.engine = Engine(self.proc)
        self.engine.base = self.proc.base

    def test_layout_constants_match_the_audit(self):
        self.assertEqual(CODE_CAPACITY, 0x800)
        self.assertEqual(DATA_CAPACITY, 0xE800)

    def test_oversized_code_and_data_are_refused_before_anything_is_written(self):
        with self.assertRaises(ValueError):
            self.engine.run(b"\x90" * (CODE_CAPACITY + 1))
        with self.assertRaises(ValueError):
            self.engine.run(b"\xc3", b"\0" * (DATA_CAPACITY + 1))
        self.assertEqual(self.proc.writes, [])

    def test_largest_job_that_fits_is_accepted(self):
        self.engine.run(b"\xc3" * CODE_CAPACITY, b"\0" * DATA_CAPACITY)
        self.assertEqual(len(self.proc.blobs[self.proc.base + JOB]), CODE_CAPACITY)

    def test_job_that_never_runs_is_withdrawn_from_the_mailbox(self):
        self.proc.game_thread_runs = False                  # the game thread is hung
        with self.assertRaises(JobTimeout):
            self.engine.run(b"\xc3", timeout=0.2)
        self.assertEqual(self.proc.u32(self.proc.base + MAILBOX), 0, "the job would still run when the game wakes up")

    def test_prepare_runs_only_after_the_previous_job_has_finished(self):
        mailbox = self.proc.base + MAILBOX
        order = []
        self.proc.mem[mailbox] = self.proc.base + JOB        # an earlier job is still pending
        self.proc.on_job = lambda: order.append("job-ran")

        def finish_earlier_job():
            time.sleep(0.3)
            order.append("earlier-finished")
            self.proc.mem[mailbox] = 0

        threading.Thread(target=finish_earlier_job).start()
        self.engine.run(b"\xc3", prepare=lambda: order.append("prepare"), timeout=5)
        self.assertEqual(order[:2], ["earlier-finished", "prepare"])

    def test_a_whole_operation_holds_the_job_block_exclusively(self):
        """Two threads each write their data, run, and read it back: they must never see each other's."""
        results, lock = [], threading.Lock()
        data_at = self.proc.base + JOB_DATA

        def operation(tag: bytes):
            with self.engine._exclusive(time.time() + 10):
                self.engine.run(b"\xc3", tag * 8)
                time.sleep(0.05)
                with lock:
                    results.append(self.proc.read(data_at, 8) == tag * 8)

        threads = [threading.Thread(target=operation, args=(bytes([65 + i]),)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, [True] * 4)

    def test_listen_grows_net_object_notifies_via_tarray_add_item(self):
        """Boot leaves UPackage::NetObjectNotifies at Num=0, Max=0; listen must call TArray::AddItem so streamed
        FoxEntry map packages register in MasterMap and live UNetConnections."""
        import struct
        self.proc.mem[GENGINE] = 0x10000000
        result = self.proc.base + JOB_DATA
        notify_slot = self.proc.base + JOB_DATA + 0x08
        self.proc.on_job = lambda: self.proc.mem.__setitem__(result, 1)

        self.engine.listen(7782)

        self.assertEqual(self.proc.blobs[0x10000000 + GENGINE_LASTURL + 0x18], struct.pack("<I", 7782))
        code = self.proc.blobs[self.proc.base + JOB]
        expected = (
            b"\x8d\x46" + bytes([NETDRIVER_OBJECT_NOTIFY])
            + b"\xa3" + struct.pack("<I", notify_slot)
            + b"\x68" + struct.pack("<I", notify_slot)
            + b"\xb9" + struct.pack("<I", NET_OBJECT_NOTIFIES)
            + b"\xb8" + struct.pack("<I", TARRAY_PTR_ADD_ITEM) + b"\xff\xd0"
        )
        self.assertIn(expected, code)
        self.assertNotIn(b"\x3b\x05" + struct.pack("<I", NET_OBJECT_NOTIFIES + 8), code)

    def test_onslaught_tournament_flags_and_ensure_ready(self):
        """Clearing Default__FoxGameMP_OS.bForceTournamentMode, WorldInfo.bTournamentMode, and Game.bForceTournamentMode
        must clear only their bitmasks, and ensure_onslaught_ready must call StartMatch + EndGameLobby."""
        import struct
        from blr_node.game.process import GameProcess
        from blr_node.game.uobject import Layout

        cdo_addr, wi_addr, game_addr = 0x20001000, 0x20002000, 0x20003000
        self.proc.mem[cdo_addr + 0x50] = 0x00000015   # bit 0x4 (bForceTournamentMode) + neighbor bits 0x1, 0x10
        self.proc.mem[wi_addr + 0x100] = 0x00000022   # bit 0x2 (bTournamentMode) + neighbor bit 0x20
        self.proc.mem[wi_addr + 0x440] = game_addr    # WorldInfo.Game
        self.proc.mem[game_addr + 0x50] = 0x0000000C  # bit 0x4 (bForceTournamentMode) + neighbor bit 0x8

        class FakeObjects:
            def all(self):
                return [0x20000000, cdo_addr]

            def name(self, o):
                return "Default__FoxGameMP_OS" if o == cdo_addr else "Other"

            def class_name(self, o):
                return "FoxGameMP_OS" if o == cdo_addr else "Object"

        calls: list[tuple] = []

        class FakeEngine:
            def world_info(self):
                return wi_addr

            def call_on_game(self, fn, game_off, params=b""):
                calls.append(("game", fn, game_off))
                return b""

            def call_on_world_field(self, field_off, fn, params=b""):
                calls.append(("world_field", field_off, fn))
                return b""

        gp = GameProcess(Path("BLR.exe"), 7777, "FoxEntry", "", 30, Path("layout.json"))
        gp.proc = self.proc
        gp.objects = FakeObjects()
        gp.engine = FakeEngine()
        gp.layout = Layout(
            offsets={
                "WorldInfo.Game": [0x440, 0],
                "WorldInfo.GRI": [0x414, 0],
                "WorldInfo.bTournamentMode": [0x100, 0x2],
                "FoxGame.bForceTournamentMode": [0x50, 0x4],
            },
            names={"StartMatch": 111, "EndGameLobby": 222},
        )

        self.assertTrue(gp._clear_onslaught_tournament_default())
        self.assertEqual(struct.unpack("<I", self.proc.blobs[cdo_addr + 0x50])[0], 0x00000011)

        self.assertTrue(gp.ensure_onslaught_ready())
        self.assertEqual(struct.unpack("<I", self.proc.blobs[wi_addr + 0x100])[0], 0x00000020)
        self.assertEqual(struct.unpack("<I", self.proc.blobs[game_addr + 0x50])[0], 0x00000008)
        self.assertEqual(calls, [("game", 111, 0x440), ("world_field", 0x414, 222)])


class OutboxTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def report(self, uid: str) -> dict:
        return {"type": "match_end", "match_uid": uid, "players": [{"user_id": 1000}]}

    def test_storage_failure_never_raises_and_is_reported(self):
        box = Outbox(self.dir / "outbox.jsonl")
        with mock.patch("blr_node.link.os.replace", side_effect=OSError(28, "No space left on device")):
            box.add(self.report("a"))                         # must not raise
        self.assertEqual(list(box.items), ["a"], "the report is still held in memory")
        stats = box.stats()
        self.assertTrue(stats["degraded"])
        self.assertIn("space", stats["error"])

    def test_storage_recovers_and_writes_everything_pending(self):
        box = Outbox(self.dir / "outbox.jsonl")
        with mock.patch("blr_node.link.os.replace", side_effect=OSError("disk full")):
            box.add(self.report("a"))
        box.add(self.report("b"))                             # the disk is back
        self.assertFalse(box.stats()["degraded"])
        lines = (self.dir / "outbox.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["match_uid"] for line in lines], ["a", "b"])

    def test_overflow_moves_the_oldest_to_a_file_and_counts_it(self):
        box = Outbox(self.dir / "outbox.jsonl", max_items=3)
        for uid in "abcde":
            box.add(self.report(uid))
        self.assertEqual(list(box.items), ["c", "d", "e"])
        spilled = [json.loads(line)["match_uid"] for line in box.overflow_path.read_text().splitlines()]
        self.assertEqual(spilled, ["a", "b"])
        self.assertEqual((box.stats()["overflowed"], box.stats()["lost"]), (2, 0))

    def test_overflow_with_unwritable_spill_file_counts_a_loss(self):
        box = Outbox(self.dir / "outbox.jsonl", max_items=1)
        box.overflow_path.mkdir()                             # a directory: opening it for append fails
        box.add(self.report("a"))
        box.add(self.report("b"))
        self.assertEqual(list(box.items), ["b"])
        self.assertEqual(box.stats()["lost"], 1)

    def test_pending_reports_survive_a_restart(self):
        box = Outbox(self.dir / "outbox.jsonl")
        box.add(self.report("a"))
        self.assertEqual(list(Outbox(self.dir / "outbox.jsonl").items), ["a"])

    def test_link_emit_survives_a_dead_disk_and_a_failing_socket(self):
        cfg = config_mod.Config(path=self.dir / "config.toml", data_dir=self.dir / "data")
        link = Link(cfg)

        class BadSocket:
            async def send(self, text):
                raise RuntimeError("broken pipe")

        link._ws = BadSocket()

        async def go():
            with mock.patch("blr_node.link.os.replace", side_effect=OSError("disk full")):
                await link.emit(self.report("x"))           # neither the disk nor the socket may raise
        asyncio.run(go())
        self.assertEqual(list(link.outbox.items), ["x"])


class ExeCheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.exe = self.dir / "BLR.exe"
        self.exe.write_bytes(b"MZ not the real thing")

    def test_node_refuses_to_start_with_an_unknown_exe(self):
        from blr_node import agent
        cfg = config_mod.Config(path=self.dir / "config.toml", data_dir=self.dir / "data")
        cfg.blr_exe = str(self.exe)
        with self.assertRaises(SystemExit) as caught:
            asyncio.run(agent.run(cfg))
        self.assertIn("not the v1.40 depot build", str(caught.exception))

    def test_clientpack_accepts_placeholder_skeleton_dir(self):
        from blr_node import clientpack
        skel = self.dir / "client"
        (skel / "Binaries" / "Win32").mkdir(parents=True)
        (skel / "Binaries" / "Win32" / ".gitkeep").write_bytes(b"")
        (skel / "README.txt").write_text("placeholder", encoding="utf-8")
        self.assertFalse(clientpack._has_non_placeholder_files(skel))
        (skel / "Binaries" / "Win32" / "BLR.exe").write_bytes(b"MZ")
        self.assertTrue(clientpack._has_non_placeholder_files(skel))

    def test_config_reads_the_new_keys(self):
        path = self.dir / "config.toml"
        path.write_text('[game]\nwatchdog_seconds = 30\noperation_deadline = 100\nmax_poll_failures = 4\n'
                        'allow_unknown_exe = true\n', encoding="utf-8")
        cfg = config_mod.load(path)
        self.assertEqual((cfg.watchdog_seconds, cfg.operation_deadline, cfg.max_poll_failures, cfg.allow_unknown_exe),
                         (30.0, 100.0, 4, True))


if __name__ == "__main__":
    unittest.main()
