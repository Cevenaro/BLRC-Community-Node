"""TURN hardening tests for blr_node/turn.py and native/turn-child.exe (M-06)."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node.config import Config  # noqa: E402
from blr_node.turn import (  # noqa: E402
    MAX_LIFETIME_MS,
    MAX_QUOTA,
    MIN_LIFETIME_MS,
    NATIVE,
    TurnServer,
)
from blr_node.turn_bundle import write_native  # noqa: E402


class _FakeStdin:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def write(self, data: bytes) -> None:
        self.lines.append(data.decode("utf-8"))

    async def drain(self) -> None:
        return None


class _FakeProc:
    def __init__(self) -> None:
        self.stdin = _FakeStdin()
        self.returncode = None

    def terminate(self) -> None:
        self.returncode = 0

    async def wait(self) -> int:
        return 0


class TurnServerHardeningTests(unittest.IsolatedAsyncioTestCase):
    def _make_turn(self, max_allocations: int = 4) -> TurnServer:
        cfg = Config(turn_enabled=True, public_host="203.0.113.1", turn_max_allocations=max_allocations)
        t = TurnServer(cfg)
        t.proc = _FakeProc()  # type: ignore[assignment]
        return t

    async def test_rejects_zero_or_short_lifetime_bad_quota_and_bad_tokens(self):
        t = self._make_turn()
        # lifetime_ms == 0 means never-expire in libjuice 1.7.6 -> MUST be rejected.
        for bad_args in (
            ("user1", "pass1", 1, 0),
            ("user1", "pass1", 1, -1000),
            ("user1", "pass1", 1, MIN_LIFETIME_MS - 1),
            ("user1", "pass1", 0, 60_000),
            ("user1", "pass1", -2, 60_000),
            ("bad user", "pass1", 1, 60_000),
            ("user1", "bad;pass", 1, 60_000),
            ("", "pass1", 1, 60_000),
            ("a" * 65, "pass1", 1, 60_000),
            ("user1", "pass1", True, 60_000),
            ("user1", "pass1", 1, True),
        ):
            with self.assertRaises(RuntimeError):
                await t.add_credentials(*bad_args)
        self.assertEqual(t.proc.stdin.lines, [])
        self.assertEqual(t.active_grants(), 0)

    async def test_clamps_quota_and_lifetime_and_enforces_user_and_total_caps(self):
        t = self._make_turn(max_allocations=4)  # total cap = max(16, 4*4) = 16
        q, life = await t.add_credentials("u1", "p1", 999, 9_999_999, user_id=42)
        self.assertEqual(q, MAX_QUOTA)
        self.assertEqual(life, MAX_LIFETIME_MS)
        self.assertEqual(t.proc.stdin.lines[-1], f"add u1 p1 {MAX_QUOTA} {MAX_LIFETIME_MS}\n")
        self.assertEqual(t.active_grants(), 1)

        # 2nd grant for same user succeeds; 3rd fails per-user cap (2).
        await t.add_credentials("u2", "p2", 2, 180_000, user_id=42)
        with self.assertRaises(RuntimeError):
            await t.add_credentials("u3", "p3", 2, 180_000, user_id=42)

        # Fill remaining total capacity (16 total) across distinct users, then 17th fails.
        for i in range(14):
            await t.add_credentials(f"other{i}", "pass1234", 1, 180_000, user_id=100 + i)
        self.assertEqual(t.active_grants(), 16)
        with self.assertRaises(RuntimeError):
            await t.add_credentials("overflow", "pass1234", 1, 180_000, user_id=999)

        await t.stop()
        self.assertEqual(t.active_grants(), 0)


class NativeTurnChildTests(unittest.IsolatedAsyncioTestCase):
    async def test_turn_bundle_matches_native_and_child_enforces_bounds(self):
        exe = NATIVE / "turn-child.exe"
        dll = NATIVE / "juice.dll"
        self.assertTrue(exe.is_file())
        self.assertTrue(dll.is_file())

        with tempfile.TemporaryDirectory() as d:
            dest = Path(d)
            write_native(dest)
            self.assertEqual((dest / "turn-child.exe").read_bytes(), exe.read_bytes())
            self.assertEqual((dest / "juice.dll").read_bytes(), dll.read_bytes())

        if sys.platform != "win32":
            self.skipTest("Windows native turn-child.exe test")

        proc = await asyncio.create_subprocess_exec(
            str(exe), "127.0.0.1", "0", "127.0.0.1", "49200", "49210", "9999", "9999",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(exe.parent),
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            ready = json.loads((await asyncio.wait_for(proc.stdout.readline(), 5)).decode())
            self.assertEqual(ready.get("type"), "ready")
            self.assertGreater(int(ready.get("port", 0)), 0)

            async def send_cmd(line: str) -> dict:
                proc.stdin.write((line + "\n").encode())
                await proc.stdin.drain()
                return json.loads((await asyncio.wait_for(proc.stdout.readline(), 5)).decode())

            # lifetime == 0 (never-expire) MUST be rejected by native child.
            self.assertEqual((await send_cmd("add u0 p0 1 0")).get("type"), "error")
            # quota < 1 MUST be rejected.
            self.assertEqual((await send_cmd("add u0 p0 0 60000")).get("type"), "error")
            # bad token chars MUST be rejected.
            self.assertEqual((await send_cmd("add u! p0 1 60000")).get("type"), "error")
            # Excessive quota / lifetime gets clamped safely and succeeds.
            self.assertEqual((await send_cmd("add user1 pass1 99 9999999")).get("type"), "ok")
        finally:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                proc.kill()


if __name__ == "__main__":
    unittest.main()
