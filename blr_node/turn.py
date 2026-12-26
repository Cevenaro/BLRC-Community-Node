"""libjuice STUN/TURN as its own child, beside the dedicated game servers.

A relay fault stays in this process. The game ports 7777-7790 and the browser ping 8999 are never used.
Main Server pushes a short-lived username and password with the `turn_grant` order; this writes one
`add` line to the child, which calls juice_server_add_credentials.

libjuice 1.7.6 API boundary:
- libjuice 1.7.6 exposes `juice_server_add_credentials(server, &cred, lifetime_ms)` only.
- `lifetime_ms == 0` means NEVER EXPIRE in libjuice 1.7.6; therefore `lifetime_ms < MIN_LIFETIME_MS` is rejected.
- There is no public credential-removal or per-allocation bandwidth-cap API in libjuice 1.7.6; abuse is bounded
  by clamping `quota` to 1..4, capping `lifetime_ms` to 1_000..300_000 ms, capping `max_allocations`/`max_peers`,
  and tracking active unexpired grants in memory.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from . import log
from .config import Config

logger = log.get("Turn")

GAME_PORTS = range(7777, 7791)
PING_PORT = 8999
NATIVE = Path(__file__).resolve().parent.parent / "native"

MIN_QUOTA = 1
MAX_QUOTA = 4
MIN_LIFETIME_MS = 1_000
MAX_LIFETIME_MS = 300_000
MIN_ALLOCATIONS = 1
MAX_ALLOCATIONS = 256
MIN_PEERS = 1
MAX_PEERS = 64
MAX_ACTIVE_GRANTS_PER_USER = 2


def _reserved(port: int) -> bool:
    return port in GAME_PORTS or port == PING_PORT


def child_path() -> Path | None:
    exe = NATIVE / "turn-child.exe"
    dll = NATIVE / "juice.dll"
    if not (exe.is_file() and dll.is_file()):
        from .turn_bundle import write_native
        write_native(NATIVE)
    if exe.is_file() and dll.is_file():
        return exe
    return None


class TurnServer:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.proc: asyncio.subprocess.Process | None = None
        self.port = 0
        self.last_error = ""
        self._reader: asyncio.Task | None = None
        # username -> (quota, expires_at_monotonic, user_tag)
        self._active_grants: dict[str, tuple[int, float, str]] = {}

    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def prune_grants(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        for username in [u for u, (_q, exp, _tag) in self._active_grants.items() if now >= exp]:
            self._active_grants.pop(username, None)

    def active_grants(self) -> int:
        self.prune_grants()
        return len(self._active_grants)

    def _max_total_grants(self) -> int:
        allocs = max(MIN_ALLOCATIONS, min(int(self.cfg.turn_max_allocations), MAX_ALLOCATIONS))
        return max(16, allocs * 4)

    def describe(self) -> dict:
        up = self.running()
        return {
            "enabled": bool(self.cfg.turn_enabled),
            "running": up,
            "port": self.port if up else int(self.cfg.turn_port),
            "relay_begin": self.cfg.turn_relay_begin,
            "relay_end": self.cfg.turn_relay_end,
            "public_host": self.cfg.public_host or "",
            "active_grants": self.active_grants(),
            "error": self.last_error,
        }

    def _refuse(self, message: str) -> None:
        self.last_error = message
        self.cfg.turn_advertised = {}
        logger.warning(message)

    async def start(self) -> None:
        """Start the relay when it is enabled. A failure is logged and does not stop the game servers."""
        if self.running():
            return
        self.last_error = ""
        if not self.cfg.turn_enabled:
            return
        if not self.cfg.public_host:
            self._refuse("TURN stays off: public_host is empty, so players could not reach it")
            return
        if _reserved(self.cfg.turn_port) or any(_reserved(port) for port in range(self.cfg.turn_relay_begin,
                                                                                  self.cfg.turn_relay_end + 1)):
            self._refuse("TURN stays off: its ports overlap 7777-7790 or 8999")
            return
        try:
            exe = child_path()
        except Exception as ex:
            self._refuse(f"TURN stays off: the relay program could not be unpacked ({ex})")
            return
        if exe is None:
            self._refuse(f"TURN stays off: {NATIVE / 'turn-child.exe'} is not built")
            return
        external = self.cfg.public_host
        max_allocs = max(MIN_ALLOCATIONS, min(int(self.cfg.turn_max_allocations), MAX_ALLOCATIONS))
        max_peers = max(MIN_PEERS, min(int(self.cfg.turn_max_peers), MAX_PEERS))
        try:
            self.proc = await asyncio.create_subprocess_exec(
                str(exe), self.cfg.turn_bind, str(self.cfg.turn_port), external,
                str(self.cfg.turn_relay_begin), str(self.cfg.turn_relay_end),
                str(max_allocs), str(max_peers),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                cwd=str(exe.parent))
            assert self.proc.stdout is not None
            line = await asyncio.wait_for(self.proc.stdout.readline(), 10)
            message = json.loads(line.decode() or "{}")
            if message.get("type") != "ready":
                raise RuntimeError(message.get("error") or "TURN child did not start")
            self.port = int(message["port"])
        except Exception as ex:
            self._refuse(f"TURN stays off: {ex}")
            await self.stop()
            return
        self.cfg.turn_advertised = {
            "enabled": True, "port": self.port, "relay_begin": self.cfg.turn_relay_begin,
            "relay_end": self.cfg.turn_relay_end, "max_allocations": max_allocs,
        }
        self._reader = asyncio.create_task(self._drain())
        logger.info(f"STUN/TURN on {self.cfg.turn_bind}:{self.port}, relay "
                    f"{self.cfg.turn_relay_begin}-{self.cfg.turn_relay_end}, advertised as {external}")

    async def _drain(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    return
                logger.info(f"turn child: {line.decode(errors='replace').strip()}")
        except asyncio.CancelledError:
            return

    async def add_credentials(
        self,
        username: str,
        password: str,
        quota: int,
        lifetime_ms: int,
        *,
        user_id: int | str = "",
    ) -> tuple[int, int]:
        if self.proc is None or self.proc.stdin is None or self.proc.returncode is not None:
            raise RuntimeError("TURN child is not running")
        if (
            not isinstance(username, str)
            or not isinstance(password, str)
            or isinstance(quota, bool)
            or isinstance(lifetime_ms, bool)
        ):
            raise RuntimeError("refused TURN credentials")
        safe = username.isalnum() and password.isalnum() and 0 < len(username) <= 64 and 0 < len(password) <= 64
        try:
            q_val = int(quota)
            life_val = int(lifetime_ms)
        except (TypeError, ValueError):
            raise RuntimeError("refused TURN credentials") from None
        # Explicitly reject lifetime_ms < 1000 (libjuice treats 0 as never-expire).
        if not safe or q_val < MIN_QUOTA or life_val < MIN_LIFETIME_MS:
            raise RuntimeError("refused TURN credentials")

        clamped_quota = max(MIN_QUOTA, min(q_val, MAX_QUOTA))
        clamped_life = max(MIN_LIFETIME_MS, min(life_val, MAX_LIFETIME_MS))

        now = time.monotonic()
        self.prune_grants(now)
        if username not in self._active_grants and len(self._active_grants) >= self._max_total_grants():
            raise RuntimeError("TURN grant capacity reached")
        user_tag = str(user_id).strip()
        if user_tag:
            user_active = sum(1 for u, (_q, _e, tag) in self._active_grants.items() if tag == user_tag and u != username)
            if user_active >= MAX_ACTIVE_GRANTS_PER_USER:
                raise RuntimeError("per-user TURN grant limit reached")

        self.proc.stdin.write(f"add {username} {password} {clamped_quota} {clamped_life}\n".encode())
        await self.proc.stdin.drain()
        self._active_grants[username] = (clamped_quota, now + clamped_life / 1000.0, user_tag)
        return clamped_quota, clamped_life

    async def stop(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            self._reader = None
        self._active_grants.clear()
        proc = self.proc
        self.proc = None
        self.port = 0
        self.cfg.turn_advertised = {}
        if proc is None or proc.returncode is not None:
            return
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            proc.kill()
