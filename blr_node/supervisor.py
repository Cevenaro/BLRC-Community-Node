"""Runs the node's game servers: persistent ones from config plus ordered ones, restarts crashes, and turns state
snapshots into events (player_joined / player_left / match_end) for the Main Server."""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Awaitable, Callable

from . import config as config_mod
from . import crashlog
from . import log
from .catalog import find_map, find_mode, launch_options_key, launch_url, map_by_index, same_map, validate_rotation
from .config import Config, ServerSpec
from .game.process import BootCancelled, GameProcess, PlayerState, Snapshot

logger = log.get("Servers")

Emit = Callable[[dict], Awaitable[None]]
RESTART_DELAYS = (5, 10, 30, 60)
STABLE_SECONDS = 300  # running this long resets the restart backoff
CRASHLOG_PURGE_INTERVAL = 3600.0  # hourly sweep of FoxGame/Logs crash dumps and rotated backups
OS_EMPTY_RESET_SECONDS = 10.0  # continuous empty time before resetting an abandoned Onslaught match
# A FoxEntry intermission holds until two humans arrive, then counts 60s. That is the game waiting,
# not a hung process. The watchdog still kills a server whose engine tick counter has stopped.


@dataclass
class Tracked:
    """A player in the current match, kept after they leave so the match report still has them."""
    state: PlayerState
    joined: float
    left: float | None = None
    played: bool = True   # seen as a real player (not only as a spectator) at some point of this match


@dataclass
class Slot:
    key: str
    spec: ServerSpec
    port: int
    game: GameProcess | None = None
    state: str = "starting"  # starting, running, restarting, stopping
    snapshot: Snapshot = field(default_factory=Snapshot)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    crashes: int = 0
    booted: float = 0.0
    match_started: float = field(default_factory=time.time)
    match_reported: bool = False
    empty_over: float = 0.0  # since when the match is over with no human on the server
    intermission_until: float = 0.0  # wall time when the countdown expires and the next map is loaded
    last_menu_time: int | None = None  # last FoxGRI.MenuTimeRemaining we observed
    holding_travel: bool = False  # the travel for this ended match has already been issued
    match_id: str = ""  # issued by the Main Server; a report without one is not paid
    match_requested: bool = False
    players: dict[int, Tracked] = field(default_factory=dict)
    task: asyncio.Task | None = None
    # Identity of the current match as the Main Server sees it: `instance` is new for every game process we boot,
    # `epoch` counts the matches that process has run. A match report carries both, so the Main Server can check it
    # against the players admitted to exactly that match, however late it arrives.
    instance: str = ""
    epoch: int = 0
    stopping: bool = False                    # stop() has begun: no new boot, poll or restart may touch this slot
    stopper: asyncio.Future | None = None     # the one run of Supervisor._stop_slot
    # Health (F17). Times are time.monotonic(). One poll task per slot runs at a time (`poll_task`), independent of
    # the other slots, so a slow or hung server cannot delay the rest.
    poll_task: asyncio.Task | None = None
    poll_started: float = 0.0
    last_snapshot: float = 0.0                # last successful snapshot
    last_tick: int = -1
    last_tick_change: float = 0.0             # when the engine tick counter last moved
    failures: int = 0                         # polls failed in a row
    last_error: str = ""
    kill_reason: str = ""                     # set when the watchdog ended the process, read by the restart path
    os_empty_since: float = 0.0               # monotonic time since an active Onslaught map became empty
    # FoxEntry rotation. The game unloads streams and swaps GameInfo; the node only writes the next
    # map and class, and only advances this list once that map has actually streamed in.
    pending_map: str = ""
    played_level: str = ""
    matches_started: int = 0
    match_latched: bool = False
    steered_round: bool = False
    last_flow: tuple = ()
    last_steer: str = ""
    countdown_since: float = 0.0
    transition_warned: bool = False
    last_transition: str = ""

    def describe(self, stale_after: float = 10.0) -> dict:
        s = self.snapshot
        online = [t.state for t in self.players.values() if t.left is None]
        age = time.monotonic() - self.last_snapshot if self.last_snapshot else 0.0
        # `stale`: what is reported here (players, map, score) is older than it looks, because polls are failing or
        # taking too long; the Main Server should not trust it more than the age says.
        stale = self.state == "running" and (self.failures > 0 or age > stale_after)
        nxt_info = map_by_index(s.next_map_index)
        return {"key": self.key, "port": self.port, "name": self.spec.name,
                "map": s.level or self.pending_map or self.spec.map,
                "mode": self.spec.mode,
                "world": s.map, "level": s.level, "levels": list(s.levels),
                "game_status": s.game_status, "game_flow": s.game_flow,
                "menu_time": s.menu_time, "next_map": s.next_map_index,
                "next_map_name": nxt_info.name if nxt_info else "",
                "next_game_class": s.next_game_class,
                "player_wait": round(s.player_wait, 1) if s.player_wait is not None else None,
                "min_to_start": s.min_to_start, "countdown_started": s.countdown_started,
                "last_transition": self.last_transition, "matches_started": self.matches_started,
                "playlist": self.spec.playlist, "min_players": self.spec.min_players,
                "goal_score": self.spec.goal_score, "time_limit": self.spec.time_limit,
                "min_level": self.spec.min_level, "max_level": self.spec.max_level,
                "maps": list(self.spec.maps or [self.spec.map]),
                "modes": list(self.spec.modes or [self.spec.mode]),
                "repeat_maps": self.spec.repeat_maps, "repeat_modes": self.spec.repeat_modes,
                "players": len(online), "bots": s.bots, "max_players": self.spec.max_players,
                "has_password": bool(self.spec.password), "persistent": self.spec.persistent, "state": self.state,
                "pid": self.game.pid if self.game else 0,
                "rss": self.game.proc.working_set() if self.game and self.game.proc and self.game.alive() else 0,
                "cpu_seconds": round(self.game.proc.cpu_seconds(), 1) if self.game and self.game.proc else 0,
                "uptime": int(time.time() - self.booted) if self.booted and self.state == "running" else 0,
                "crashes": self.crashes, "instance": self.instance, "epoch": self.epoch,
                "stale": stale, "snapshot_age": round(age, 1), "poll_failures": self.failures,
                "last_error": self.last_error,
                "player_list": [{"user_id": p.user_id, "name": p.name, "team": p.team, "player_id": p.player_id,
                                 "kills": p.kills, "deaths": p.deaths, "assists": p.assists, "score": p.score,
                                 "spectator": p.spectator}
                                for p in online]}


class Supervisor:
    def __init__(self, cfg: Config, emit: Emit):
        self.cfg = cfg
        self.emit = emit
        self.slots: dict[str, Slot] = {}
        self._stopping = False
        self.started = time.time()
        self.game_factory = GameProcess   # tests substitute a fake process
        self._background: set[asyncio.Task] = set()
        limit = int(getattr(cfg, "boot_concurrency", 0) or 0)
        self._boot_gate = asyncio.Semaphore(limit) if limit > 0 else None

    async def relogin_game_servers(self) -> None:
        """After the Main Server link comes back, log each running game server in again. Shim mode does not: those
        processes talk to the local shim, which never dropped. A failed login is logged and the process stays up."""
        if self.cfg.data_source != "main":
            return
        for slot in list(self.slots.values()):
            game = slot.game
            if slot.state != "running" or game is None or not game.alive():
                continue
            try:
                ok = await asyncio.to_thread(game.login_main)
            except Exception as ex:
                logger.warning(f"{slot.spec.name}: re-login failed: {ex!r}")
                continue
            logger.info(f"{slot.spec.name}: re-login to the Main Server started: {ok}")

    def describe(self) -> list[dict]:
        stale_after = max(10.0, 5 * self.cfg.poll)
        return [s.describe(stale_after) for s in self.slots.values()]

    def node_stats(self) -> dict:
        """Node-level numbers for the heartbeat (the manager's Nodes page)."""
        servers = self.describe()
        return {"rss": sum(s["rss"] for s in servers), "servers": len(servers), "max_servers": self.cfg.max_servers,
                "persistent": len(self.cfg.servers), "uptime": int(time.time() - self.started),
                "data_source": self.cfg.data_source, "login_host": self.cfg.login_host}

    def get_config(self) -> dict:
        cfg = self.cfg
        return {"name": cfg.name, "region": cfg.region, "public_host": cfg.public_host, "max_servers": cfg.max_servers,
                "port_range": list(cfg.port_range), "tick_rate": cfg.tick_rate, "data_source": cfg.data_source,
                "login_host": cfg.login_host, "servers": [asdict(s) for s in cfg.servers]}

    def _remember(self, spec: ServerSpec) -> None:
        """Keeps a persistent spec in data/servers.json so it is restarted after a node restart."""
        if spec.persistent and not any(s.name == spec.name for s in self.cfg.servers):
            self.cfg.servers.append(spec)
            config_mod.save_servers(self.cfg)

    def _forget(self, spec: ServerSpec) -> None:
        kept = [s for s in self.cfg.servers if s.name != spec.name]
        if len(kept) != len(self.cfg.servers):
            self.cfg.servers = kept
            config_mod.save_servers(self.cfg)

    def update_boot_concurrency(self, limit: int) -> None:
        limit = max(0, int(limit or 0))
        self.cfg.boot_concurrency = limit
        self._boot_gate = asyncio.Semaphore(limit) if limit > 0 else None

    @staticmethod
    def _validate_spec(spec: ServerSpec) -> None:
        unknown = [name for name in spec.maps if find_map(name) is None]
        unknown += [name for name in spec.modes if find_mode(name) is None]
        if unknown:
            raise ValueError(f"unknown map or mode: {', '.join(unknown)}")
        validate_rotation(
            spec.maps or [spec.map],
            spec.modes or [spec.mode],
            spec.playlist,
            repeat_maps=spec.repeat_maps,
            repeat_modes=spec.repeat_modes,
        )
        launch_url(spec)

    @staticmethod
    def _can_hot_steer(slot: Slot, new_spec: ServerSpec) -> bool:
        """True when an update to `slot` can take effect in FoxEntry without restarting BLR.exe."""
        old = slot.spec
        if new_spec.port not in (0, slot.port):
            return False
        if launch_options_key(old) != launch_options_key(new_spec):
            return False
        # Before the first streamed match, the initial GameInfo class came from launch_url. Changing the initial
        # mode while still in the very first intermission requires spawning that GameInfo (restart).
        if slot.matches_started == 0:
            old_mode = find_mode(old.mode)
            new_mode = find_mode(new_spec.mode)
            if (old_mode.game_class if old_mode else "") != (new_mode.game_class if new_mode else ""):
                return False
        return True

    def _apply_hot_spec(self, slot: Slot, new_spec: ServerSpec) -> None:
        new_spec.port = slot.port
        new_spec.persistent = slot.spec.persistent
        slot.spec = new_spec
        slot.last_steer = ""
        slot.steered_round = False

    async def set_servers(self, raw: list[dict]) -> dict:
        """Local node panel CRUD: replaces the persistent server list. Steerable edits apply live without dropping
        matches; launch-URL or port edits restart only that slot; removed slots stop; added slots start."""
        specs = [ServerSpec.from_dict(r, persistent=True) for r in raw]
        names = [s.name for s in specs]
        if len(set(names)) != len(names):
            raise ValueError("server names must be unique")
        if len(specs) > self.cfg.max_servers:
            raise ValueError(f"{len(specs)} servers exceed max_servers ({self.cfg.max_servers})")
        for spec in specs:
            self._validate_spec(spec)
        by_port = {slot.port: slot for slot in self.slots.values() if slot.spec.persistent}
        by_name = {slot.spec.name: slot for slot in self.slots.values() if slot.spec.persistent}
        matched: dict[str, Slot] = {}
        claimed: set[str] = set()
        for spec in specs:
            slot = by_name.get(spec.name)
            if slot is None and spec.port and spec.port in by_port and by_port[spec.port].key not in claimed:
                slot = by_port[spec.port]
            if slot is not None and slot.key not in claimed:
                matched[spec.name] = slot
                claimed.add(slot.key)
        self.cfg.servers = specs
        config_mod.save_servers(self.cfg)
        for slot in list(self.slots.values()):
            if slot.spec.persistent and slot.key not in claimed:
                await self.stop(slot.key, "removed from server list")
        restarted, updated, started = [], [], []
        for spec in specs:
            slot = matched.get(spec.name)
            if slot is None:
                continue
            if asdict(spec) == asdict(slot.spec):
                continue
            if slot.state == "running" and self._can_hot_steer(slot, spec):
                self._apply_hot_spec(slot, spec)
                updated.append(spec.name)
                logger.info(f"{spec.name}: updated rotation/intermission settings live (no restart)")
            else:
                spec.port = spec.port or slot.port
                await self.stop(slot.key, "server launch options changed")
                restarted.append(spec.name)
        for spec in specs:
            if not any(s.spec.name == spec.name for s in self.slots.values()):
                await self.start(spec, wait=False)
                if spec.name not in restarted:
                    started.append(spec.name)
        return {"servers": [asdict(s) for s in self.cfg.servers], "started": started,
                "restarted": restarted, "updated": updated}

    async def configure_server(self, key: str, raw: dict, *, allow_rename: bool = True) -> dict:
        """Updates one existing server slot in place (or restarts that same slot if launch options changed). Never
        creates or deletes instances — safe for bounded Main Server remote control."""
        slot = self.slots.get(str(key))
        if slot is None:
            raise ValueError("no such server")
        merged = {**asdict(slot.spec), **(raw or {})}
        # Remote control cannot rebind ports or turn persistent off.
        merged["port"] = slot.port
        if not allow_rename:
            merged["name"] = slot.spec.name
        new_spec = ServerSpec.from_dict(merged, persistent=slot.spec.persistent)
        new_spec.port = slot.port
        if new_spec.name != slot.spec.name and any(
            s.name == new_spec.name for s in self.cfg.servers if s.name != slot.spec.name
        ):
            raise ValueError(f"a server named '{new_spec.name}' already exists")
        self._validate_spec(new_spec)
        old_name = slot.spec.name
        hot = slot.state == "running" and self._can_hot_steer(slot, new_spec)
        if slot.spec.persistent:
            self.cfg.servers = [new_spec if (s.name == old_name or (s.port and s.port == slot.port)) else s
                                for s in self.cfg.servers]
            config_mod.save_servers(self.cfg)
        if hot:
            self._apply_hot_spec(slot, new_spec)
            logger.info(f"{new_spec.name}: configured live without restart")
            return {"key": slot.key, "port": slot.port, "restarted": False, "updated": True,
                    "server": slot.describe()}
        slot.spec = new_spec
        restarted_slot = await self.restart(slot.key)
        return {"key": restarted_slot.key, "port": restarted_slot.port, "restarted": True, "updated": False,
                "server": restarted_slot.describe()}

    async def reset_match(self, key: str, hard: bool = False) -> dict:
        """Resets the current match on an existing slot. In FoxEntry during an active match (gs 2 or 3), triggers
        DelayedBeginRoundEnd so streams unload and connected players return to intermission; otherwise (or with
        hard=True) restarts that slot."""
        slot = self.slots.get(str(key))
        if slot is None:
            raise ValueError("no such server")
        await self._end_match(slot, aborted=True)
        game = slot.game
        snap = slot.snapshot
        if not hard and slot.state == "running" and game is not None and snap.game_status in (2, 3):
            try:
                async with slot.lock:
                    ok = await asyncio.to_thread(game.end_round_to_intermission)
                if ok:
                    slot.steered_round = False
                    slot.last_steer = ""
                    logger.info(f"{slot.spec.name}: match reset to FoxEntry intermission (clients kept)")
                    return {"key": slot.key, "port": slot.port, "mode": "intermission", "restarted": False}
            except Exception as ex:
                logger.warning(f"{slot.spec.name}: soft match reset failed ({ex!r}), restarting process")
        restarted_slot = await self.restart(slot.key)
        return {"key": restarted_slot.key, "port": restarted_slot.port, "mode": "restarted", "restarted": True}

    async def restart(self, key: str) -> Slot:
        slot = self.slots.get(key)
        if slot is None:
            raise ValueError("no such server")
        spec = slot.spec
        spec.port = slot.port
        await self.stop(key, "restarted by order")
        return await self.start(spec)

    def tail_log(self, lines: int = 200) -> list[str]:
        path = self.cfg.log_dir / "node.log"
        if not path.exists():
            return []
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            data = f.read().decode("utf-8", "replace")
        return data.splitlines()[-max(1, min(lines, 2000)):]

    def _free_port(self, wanted: int) -> int:
        used = {s.port for s in self.slots.values()}
        if wanted:
            if wanted in used:
                raise ValueError(f"port {wanted} is in use")
            return wanted
        low, high = self.cfg.port_range
        port = next((p for p in range(low, high + 1) if p not in used), 0)
        if not port:
            raise ValueError("no free port in port_range")
        return port

    async def _purge_crashlogs(self) -> None:
        try:
            deleted, reclaimed = await asyncio.to_thread(crashlog.purge_crash_files, self.cfg.blr_exe)
        except Exception as ex:
            logger.warning(f"crash log purge failed: {ex!r}")
            return
        if deleted or reclaimed:
            logger.info(f"purged {deleted} crash/backup log file(s), reclaimed {crashlog.format_bytes(reclaimed)}")

    async def _collect_crash_context(self, slot: Slot, since_ts: float | None, uptime: float) -> str:
        summary, deleted, reclaimed = "", 0, 0
        try:
            summary, deleted, reclaimed = await asyncio.to_thread(
                crashlog.collect_and_purge, self.cfg.blr_exe, since_ts=since_ts
            )
        except Exception as ex:
            logger.warning(f"{slot.spec.name}: crash log collection failed: {ex!r}")
        snap = slot.snapshot
        last_map = snap.level or snap.map or slot.played_level or slot.spec.map or "-"
        parts = [
            f"map={last_map}",
            f"mode={slot.spec.mode or '-'}",
            f"gs={snap.game_status}",
            f"uptime={int(max(0.0, uptime))}s",
        ]
        if summary:
            parts.append(summary)
        if deleted or reclaimed:
            parts.append(f"purged={deleted} ({crashlog.format_bytes(reclaimed)})")
        return " ".join(parts)

    async def run(self) -> None:
        await self._purge_crashlogs()
        last_purge = time.monotonic()
        for spec in self.cfg.servers:
            try:
                await self.start(spec, wait=False)
            except ValueError as ex:
                logger.error(f"{spec.name}: {ex}")
        while not self._stopping:
            await asyncio.sleep(self.cfg.poll)
            if time.monotonic() - last_purge >= CRASHLOG_PURGE_INTERVAL:
                last_purge = time.monotonic()
                await self._purge_crashlogs()
            for slot in list(self.slots.values()):
                try:
                    self._supervise(slot)
                except Exception:   # supervision of one slot must never end the loop (gather would stop the node)
                    logger.exception(f"{slot.spec.name}: supervision error")

    def _supervise(self, slot: Slot) -> None:
        """Called every `poll` seconds for every slot; never blocks. Each running slot gets its own poll task (at most
        one at a time), so a slot stuck in a 30 s relisten or a 120 s `open` does not delay the others. A poll that
        is still in flight past `operation_deadline` means the game thread or our job path is wedged: end the process
        and let the normal crash path restart it."""
        if slot.state != "running" or slot.stopping:
            return
        task = slot.poll_task
        if task is not None and not task.done():
            stuck = time.monotonic() - slot.poll_started
            if stuck > self.cfg.operation_deadline:
                self._kill_hung(slot, f"a poll or admin operation has been running for {stuck:.0f}s")
            return
        slot.poll_started = time.monotonic()
        slot.poll_task = asyncio.create_task(self._poll_guarded(slot))

    async def _poll_guarded(self, slot: Slot) -> None:
        try:
            await self._poll(slot)
        except asyncio.CancelledError:
            raise
        except Exception as ex:   # e.g. emitting an event failed: contained, counted, never fatal for the node
            logger.exception(f"{slot.spec.name}: poll error")
            self._failed(slot, repr(ex))

    def _failed(self, slot: Slot, error: str) -> None:
        slot.failures += 1
        slot.last_error = error
        if slot.failures >= self.cfg.max_poll_failures:
            self._kill_hung(slot, f"{slot.failures} polls failed in a row ({error})")

    def _kill_hung(self, slot: Slot, reason: str) -> None:
        """Ends a live but unresponsive game server. The restart itself is the crash path in `_poll` (backoff,
        match abort, server_stopped event), which sees the dead process on the next poll."""
        game = slot.game
        if slot.kill_reason or game is None or slot.stopping:
            return
        slot.kill_reason = reason
        logger.error(f"{slot.spec.name}: unresponsive ({reason}); killing pid {game.pid}")
        game.cancel()   # waits inside jobs give up at once instead of running out their timeouts

        async def kill() -> None:
            try:
                await asyncio.to_thread(game.stop)
            except Exception as ex:
                logger.error(f"{slot.spec.name}: could not end the unresponsive process: {ex!r}")
                slot.kill_reason = ""   # try again at the next deadline

        task = asyncio.create_task(kill())
        self._background.add(task)   # keep a reference: a task nobody holds can be garbage-collected mid-run
        task.add_done_callback(self._background.discard)

    async def start(self, spec: ServerSpec, wait: bool = True) -> Slot:
        """Boots a server; with wait, returns once it listens (raises if it fails to boot)."""
        if len(self.slots) >= self.cfg.max_servers:
            raise ValueError(f"node is full ({self.cfg.max_servers} servers)")
        launch_url(spec)  # validates map and mode
        port = self._free_port(spec.port)
        slot = Slot(key=str(port), spec=spec, port=port)
        self.slots[slot.key] = slot
        self._remember(spec)
        slot.task = asyncio.create_task(self._boot(slot))
        if wait:
            try:
                await asyncio.shield(slot.task)
            except asyncio.CancelledError:
                if slot.stopping:   # the boot task was cancelled by stop(), not this caller
                    raise ValueError(f"{spec.name} was stopped while starting") from None
                raise
            if slot.state != "running":
                raise ValueError(f"{spec.name} failed to start")
        return slot

    async def _boot_worker(self, game: GameProcess) -> None:
        """Runs `game.boot` in a thread and does not return until that thread is finished, also when this task is
        cancelled (stop / shutdown). Cancelling an `await to_thread(...)` only abandons the wait, the thread keeps
        running and would go on creating or patching a process nobody owns any more; so on cancellation the game
        is asked to give up (`GameProcess.cancel`) and the thread is joined before the CancelledError goes on."""
        worker = asyncio.ensure_future(asyncio.to_thread(game.boot, self.cfg.boot_timeout))
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            game.cancel()
            while not worker.done():
                try:
                    await asyncio.wait({worker})
                except asyncio.CancelledError:
                    pass   # a second cancel must not abandon the join
            if not worker.cancelled():
                worker.exception()   # retrieved: a BootCancelled from the unwinding boot is expected
            raise

    async def _boot(self, slot: Slot) -> None:
        spec = slot.spec
        while not self._stopping and not slot.stopping:
            slot.state = "starting" if not slot.crashes else "restarting"
            game = self.game_factory(Path(self.cfg.blr_exe), slot.port, launch_url(spec), self.cfg.args,
                                     self.cfg.tick_rate, self.cfg.data_dir / "layout.json", self.cfg.login_host)
            slot.game = game
            playlist = f" playlist {spec.playlist}" if spec.playlist else ""
            logger.info(f"{spec.name}: booting FoxEntry ({spec.mode}), first map {spec.map}{playlist} "
                        f"on udp {slot.port}")
            started = time.time()
            try:
                if self._boot_gate is not None:
                    # Booting many instances at once starves each of CPU (under Wine, ten at once all ran into
                    # `timed out during DLC`); `[game] boot_concurrency` lets only N boot, the rest wait here.
                    async with self._boot_gate:
                        await self._boot_worker(game)
                else:
                    await self._boot_worker(game)
                slot.state = "running"
                slot.instance, slot.epoch = uuid.uuid4().hex, 0
                slot.booted = time.time()
                slot.failures, slot.last_error, slot.kill_reason = 0, "", ""
                slot.last_tick, slot.last_tick_change = -1, time.monotonic()
                slot.last_snapshot = time.monotonic()
                slot.match_started, slot.match_reported, slot.players = time.time(), False, {}
                slot.pending_map, slot.played_level = "", ""
                slot.matches_started, slot.match_latched, slot.steered_round = 0, False, False
                slot.last_flow, slot.last_steer = (), ""
                slot.countdown_since, slot.transition_warned, slot.last_transition = 0.0, False, ""
                slot.intermission_until, slot.holding_travel = 0.0, False
                slot.os_empty_since = 0.0
                logger.info(f"{spec.name}: running (pid {game.pid}) after {time.time() - started:.0f}s")
                await self.emit({"type": "server_started", "server": slot.describe()})
                return
            except BootCancelled:
                return   # stop() is waiting for this task and terminates whatever is left
            except Exception as ex:
                ctx = await self._collect_crash_context(slot, since_ts=started, uptime=time.time() - started)
                logger.error(f"{spec.name}: boot failed: {ex} [{ctx}]")
                try:
                    await asyncio.to_thread(game.stop)
                except Exception as stop_error:   # still alive and holding its port: say so, do not die silently
                    logger.error(f"{spec.name}: could not end the failed process: {stop_error!r}")
                if not spec.persistent:
                    self.slots.pop(slot.key, None)
                    await self.emit({"type": "server_stopped", "key": slot.key, "reason": f"boot failed: {ex}"})
                    return
                await self._backoff(slot)

    async def _backoff(self, slot: Slot) -> None:
        delay = RESTART_DELAYS[min(slot.crashes, len(RESTART_DELAYS) - 1)]
        slot.crashes += 1
        slot.state = "restarting"
        logger.info(f"{slot.spec.name}: restarting in {delay}s")
        await asyncio.sleep(delay)

    async def stop(self, key: str, reason: str = "stopped", forget: bool = False) -> bool:
        """`forget`: also drop a persistent server from data/servers.json (an operator stopped it for good).

        The slot (and so its port and its place under max_servers) is released only after the boot task has unwound,
        its worker thread has finished and the process is terminated. Concurrent stops of one slot share one run."""
        slot = self.slots.get(key)
        if slot is None:
            return False
        if forget:
            self._forget(slot.spec)
        if slot.stopper is not None and slot.stopper.done() and (slot.stopper.cancelled()
                                                                    or slot.stopper.exception() is not None):
            slot.stopper = None   # the last attempt failed (the process would not die): this call tries again
        if slot.stopper is None:
            slot.stopping = True
            slot.state = "stopping"
            slot.stopper = asyncio.ensure_future(self._stop_slot(slot, reason))
        await asyncio.shield(slot.stopper)
        return True

    async def _stop_slot(self, slot: Slot, reason: str) -> None:
        game = slot.game
        if game:
            game.cancel()   # a boot or a job waiting in the poll gives up within a step instead of running out
        task = slot.task
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)   # returns after the boot worker thread is done
        game = slot.game
        if game:
            async with slot.lock:   # not while a poll still reads the process
                for attempt in range(3):
                    try:
                        await asyncio.to_thread(game.stop)
                        break
                    except Exception as ex:
                        logger.error(f"{slot.spec.name}: could not end pid {game.pid} (attempt {attempt + 1}): {ex!r}")
                        if attempt == 2:
                            # Still running, so it still owns this port and its place under max_servers: keep the
                            # slot, in a state that says so; a later stop() tries again.
                            slot.state = "stuck"
                            raise
                        await asyncio.sleep(1)
        self.slots.pop(slot.key, None)
        logger.info(f"{slot.spec.name}: {reason}")
        await self.emit({"type": "server_stopped", "key": slot.key, "reason": reason})

    async def stop_all(self) -> None:
        self._stopping = True
        for key in list(self.slots):
            await self.stop(key, "node shutting down")

    async def kick(self, key: str, reason: str, player_id: int = 0, user_id: int = 0) -> bool:
        """By in-game player id, or by account id when only that is known."""
        slot = self.slots.get(key)
        if slot is None or slot.state != "running":
            return False
        if not player_id:
            player_id = next((pid for pid, t in slot.players.items()
                              if t.left is None and t.state.user_id == user_id and user_id > 0), 0)
        if not player_id:
            return False
        async with slot.lock:
            return await asyncio.to_thread(slot.game.kick, player_id, reason)

    async def _poll(self, slot: Slot) -> None:
        game = slot.game
        if slot.crashes and time.time() - slot.booted > STABLE_SECONDS:
            slot.crashes = 0
        if not game.alive():
            code = game.exit_code()
            killed, slot.kill_reason = slot.kill_reason, ""
            uptime = (time.time() - slot.booted) if slot.booted else 0.0
            ctx = await self._collect_crash_context(slot, since_ts=slot.booted or None, uptime=uptime)
            logger.error(
                f"{slot.spec.name}: BLR.exe "
                + (f"was killed by the watchdog ({killed})" if killed else f"exited (code {code})")
                + f" [{ctx}]"
            )
            await self._end_match(slot, aborted=True)
            await self.emit({"type": "server_stopped", "key": slot.key,
                             "reason": f"hung ({killed})" if killed else f"crashed (code {code})"})
            if slot.spec.persistent:
                await self._backoff(slot)
                if not slot.stopping:   # stopped during the backoff: do not boot a server nobody wants any more
                    slot.task = asyncio.create_task(self._boot(slot))
            else:
                self.slots.pop(slot.key, None)
            return
        try:
            async with slot.lock:
                if await asyncio.to_thread(game.relisten):
                    logger.info(f"{slot.spec.name}: map changed, listening again on udp {slot.port}")
                snap = await asyncio.to_thread(game.snapshot)
                if snap.game == "FoxGameMP_OS" and snap.level and snap.game_status == 2 and not snap.match_over:
                    if await asyncio.to_thread(game.ensure_onslaught_ready):
                        logger.info(f"{slot.spec.name}: Onslaught gs=2 fallback triggered on {snap.level}")
        except Exception as ex:
            logger.warning(f"{slot.spec.name}: poll failed: {ex!r}")
            self._failed(slot, repr(ex))
            return
        slot.failures, slot.last_error, slot.last_snapshot = 0, "", time.monotonic()
        if snap.ticks != slot.last_tick:
            slot.last_tick, slot.last_tick_change = snap.ticks, time.monotonic()
        elif time.monotonic() - slot.last_tick_change > self.cfg.watchdog_seconds:
            self._kill_hung(slot, f"engine ticks stopped for {time.monotonic() - slot.last_tick_change:.0f}s")
            return
        previous, slot.snapshot = slot.snapshot, snap
        if snap.level:
            slot.played_level = snap.level
        self._note_flow(slot, previous, snap)
        await self._steer(slot, game, snap)
        # A change of the persistent world is a real LoadMap. FoxEntry stays put across streamed maps.
        if previous.map and snap.map and previous.map != snap.map:
            await self._end_match(slot, aborted=not previous.match_over)
        elif slot.match_reported and self._new_round(previous, snap):
            await self._end_match(slot)
        now = time.time()
        # Connected humans only (spectators included, the game's inactive records of departed players excluded: those
        # are not connections, so they must not hide a departure or keep a ticket alive).
        current = {p.player_id: p for p in snap.humans}
        for player_id, p in current.items():
            tracked = slot.players.get(player_id)
            if tracked is None or tracked.left is not None:
                slot.players[player_id] = Tracked(p, joined=now, played=not p.spectator)
                logger.info(f"{slot.spec.name}: {p.name} (user {p.user_id}, player {player_id}) joined")
                if p.user_id > 0:
                    try:
                        async with slot.lock:
                            await asyncio.to_thread(game.read_profile, player_id)
                    except Exception as ex:
                        logger.warning(f"{slot.spec.name}: reading the profile of user {p.user_id} failed: {ex!r}")
                await self.emit({"type": "player_joined", "key": slot.key, "player_id": player_id,
                                 "user_id": p.user_id, "name": p.name, "team": p.team,
                                 "instance": slot.instance, "epoch": slot.epoch})
            else:
                tracked.state = p
                tracked.played = tracked.played or not p.spectator
        # A player who left leaves an inactive record with their final numbers: prefer it over the last live poll.
        final = {p.user_id: p for p in snap.inactive if p.user_id > 0}
        for tracked in slot.players.values():
            record = final.get(tracked.state.user_id) if tracked.left is not None else None
            if record is not None:
                tracked.state = replace(
                    tracked.state,
                    kills=max(tracked.state.kills, record.kills),
                    deaths=max(tracked.state.deaths, record.deaths),
                    assists=max(tracked.state.assists, record.assists),
                    score=max(tracked.state.score, record.score),
                    round_xp=max(tracked.state.round_xp, record.round_xp),
                    end_xp=max(tracked.state.end_xp, record.end_xp),
                    bonus_xp=max(tracked.state.bonus_xp, record.bonus_xp),
                    game_gp=max(tracked.state.game_gp, record.game_gp),
                    bonus_gp=max(tracked.state.bonus_gp, record.bonus_gp),
                    suicides=max(tracked.state.suicides, record.suicides),
                    on_winning_team=tracked.state.on_winning_team or record.on_winning_team,
                )
        for player_id, tracked in slot.players.items():
            if tracked.left is None and player_id not in current:
                tracked.left = now
                logger.info(f"{slot.spec.name}: {tracked.state.name} (user {tracked.state.user_id}) left")
                await self.emit({"type": "player_left", "key": slot.key, "player_id": player_id,
                                 "user_id": tracked.state.user_id, "instance": slot.instance})
        # GameStatus 4 is the round end. bMatchIsOver is not cleared on the dedicated server between
        # matches (ResetActors runs at GRI spawn), so a later match is a status change, not a cleared flag.
        round_over = snap.game_status == 4 or (not snap.game_status_known and snap.match_over)
        if round_over and not slot.match_reported:
            await self._end_match(slot, snapshot=snap)
        elif slot.state == "running" and not slot.match_id and not slot.match_requested:
            slot.match_requested = True
            await self.emit({"type": "match_start", "key": slot.key, "instance": slot.instance, "epoch": slot.epoch})
        if slot.holding_travel and (snap.game_status in (1, 4) or not snap.level):
            slot.holding_travel = False
        os_abandoned = (
            snap.game == "FoxGameMP_OS"
            and bool(snap.level)
            and snap.game_status in (2, 3)
            and not snap.match_over
            and not snap.occupied
            and not snap.humans
            and (bool(slot.players) or snap.match_has_begun)
        )
        if os_abandoned and not slot.holding_travel:
            mono = time.monotonic()
            if slot.os_empty_since <= 0.0:
                slot.os_empty_since = mono
            elif mono - slot.os_empty_since >= OS_EMPTY_RESET_SECONDS:
                logger.info(
                    f"{slot.spec.name}: Onslaught on {snap.level} abandoned for "
                    f"{mono - slot.os_empty_since:.0f}s; resetting to FoxEntry intermission"
                )
                await self._end_match(slot, aborted=True)
                try:
                    async with slot.lock:
                        ok = await asyncio.to_thread(game.end_round_to_intermission)
                except Exception as ex:
                    logger.warning(f"{slot.spec.name}: abandoned Onslaught reset failed: {ex!r}")
                    ok = False
                if ok:
                    slot.holding_travel = True
                    slot.steered_round = False
                    slot.last_steer = ""
                    slot.os_empty_since = 0.0
                else:
                    slot.os_empty_since = mono
        else:
            slot.os_empty_since = 0.0

    @staticmethod
    def _new_round(previous: Snapshot, snap: Snapshot) -> bool:
        if previous.game_status == 4 and snap.game_status in (1, 2, 3):
            return True
        return not snap.game_status_known and previous.match_over and not snap.match_over

    def _note_flow(self, slot: Slot, previous: Snapshot, snap: Snapshot) -> None:
        # MenuTimeRemaining ticks down every poll. It stays in the line, not in the change key.
        key = (snap.game_status, snap.game_flow, snap.map, snap.level, tuple(snap.levels), snap.game,
               snap.next_map_index, snap.next_next_map_index, snap.next_game_class,
               snap.connections, tuple(snap.connection_ids),
               tuple((p.player_id, p.pri, p.controller, p.user_id) for p in snap.humans),
               snap.gri_addr, snap.game_addr, snap.net_driver, snap.countdown_started)
        if key == slot.last_flow:
            return
        slot.last_flow = key
        if snap.level and snap.level != previous.level and snap.game_status in (2, 3):
            slot.last_transition = f"{previous.level or 'none'}->{snap.level}"
        humans = ",".join(f"{p.player_id}:{p.name}@pc={p.controller:#x}/pri={p.pri:#x}" for p in snap.humans)
        conns = ",".join(f"{c:#x}" for c in snap.connection_ids)
        logger.info(
            f"{slot.spec.name}: flow gs={snap.game_status} {snap.game_flow or '-'} "
            f"world={snap.map or '-'} level={snap.level or '-'} levels={','.join(snap.levels) or '-'} "
            f"game={snap.game or '-'}@{snap.game_addr:#x} gri={snap.gri_addr:#x} driver={snap.net_driver:#x} "
            f"conns=[{conns}] players=[{humans}] "
            f"next={snap.next_map_index}/{snap.next_next_map_index}/{snap.next_game_class or '-'} "
            f"menu={snap.menu_time} wait={snap.player_wait} min={snap.min_to_start} "
            f"countdown={int(snap.countdown_started)} last={slot.last_transition or '-'}")

    async def _steer(self, slot: Slot, game: GameProcess, snap: Snapshot) -> None:
        """Writes the next map during intermission and the next GameInfo class during round end.

        SetMapIndex has already run by the time a poll sees GameStatus 1, so NextMapIndex is overwritten
        until the match countdown starts. NextGameClass is written once in the 20s before LaunchRoundEnd.
        Nothing here calls servertravel or open.
        """
        spec = slot.spec
        if snap.game_status in (2, 3) and snap.level and not slot.match_latched:
            slot.match_latched = True
            slot.steered_round = False
            slot.last_steer = ""
            # Reset match_started when leaving FoxEntry intermission into the streamed map so idle
            # intermission wait time never inflates match duration.
            latch_now = time.time()
            slot.match_started = latch_now
            for t in slot.players.values():
                if t.left is None and t.joined < latch_now:
                    t.joined = latch_now
            wanted = slot.pending_map or spec.map
            if spec.playlist:
                logger.info(f"{spec.name}: playlist streamed {snap.level}")
            elif same_map(snap.level, wanted):
                if slot.matches_started > 0:
                    spec.advance()
                    if spec.persistent:
                        self.cfg.servers = [spec if s.name == spec.name else s for s in self.cfg.servers]
                        config_mod.save_servers(self.cfg)
                    logger.info(f"{spec.name}: rotation now {spec.map} {spec.mode}")
                slot.matches_started += 1
                logger.info(f"{spec.name}: match map {snap.level} ({spec.mode}), world {snap.map}")
            else:
                logger.warning(f"{spec.name}: streamed {snap.level}, wanted {wanted}; rotation not advanced")
        if snap.game_status == 4:
            slot.match_latched = False
        if snap.game_status == 1 and snap.countdown_started:
            if slot.countdown_since <= 0:
                slot.countdown_since = time.time()
                logger.info(f"{spec.name}: intermission countdown, next index {snap.next_map_index} "
                            f"class {snap.next_game_class or '-'}")
            elif (not slot.transition_warned and not snap.level
                  and time.time() - slot.countdown_since > 45):
                slot.transition_warned = True
                logger.warning(f"{spec.name}: no streamed map 45s after the intermission countdown "
                               f"(index {snap.next_map_index})")
        else:
            slot.countdown_since = 0.0
            if snap.level:
                slot.transition_warned = False
        note = ""
        if snap.game_status == 4 and not spec.playlist and not slot.steered_round:
            mode = find_mode(spec.mode_after(1))
            note = await asyncio.to_thread(game.steer_rotation, None, None,
                                           mode.game_class if mode else None, 0)
            slot.steered_round = True
        elif snap.game_status == 1 and not snap.countdown_started and not spec.playlist:
            if slot.matches_started == 0:
                target, nxt = spec.map, spec.map_after(1)
            else:
                target, nxt = spec.map_after(1), spec.map_after(2)
            slot.pending_map = target
            note = await asyncio.to_thread(game.steer_rotation, target, nxt, None, int(spec.min_players or 0))
        elif snap.game_status == 1 and spec.min_players and not snap.countdown_started:
            note = await asyncio.to_thread(game.steer_rotation, None, None, None, int(spec.min_players))
        if note and note != slot.last_steer:
            logger.info(f"{spec.name}: {note}")
            slot.last_steer = note

    async def _end_match(self, slot: Slot, snapshot: Snapshot | None = None, aborted: bool = False) -> None:
        """Reports the match once (unless nobody played or it was aborted) and starts tracking the next one."""
        if (not slot.match_reported and not aborted
                and any(t.state.user_id > 0 and t.played for t in slot.players.values())):
            now = time.time()
            snap = snapshot or slot.snapshot
            started = slot.match_started
            if snap.elapsed > 0 and (now - started) > snap.elapsed + 60:
                started = now - snap.elapsed
            if started >= now:
                started = now - max(1, snap.elapsed or 1)
            players = []
            for t in slot.players.values():
                p = t.state
                if p.user_id <= 0 or not t.played:   # bots, guests, and people who only ever watched
                    continue
                seconds = int((t.left or now) - max(t.joined, started))
                if snap.elapsed > 0 and t.left is None and seconds <= 0:
                    seconds = snap.elapsed
                won = (snap.winner_user == p.user_id) if snap.winner_user else (
                    (snap.winner_team >= 0 and p.team == snap.winner_team) or p.on_winning_team
                )
                placement = ""
                if snap.winner_team < 0:
                    if snap.first_place_id >= 0 and p.player_id == snap.first_place_id:
                        placement = "1st"
                    elif snap.second_place_id >= 0 and p.player_id == snap.second_place_id:
                        placement = "2nd"
                    elif snap.third_place_id >= 0 and p.player_id == snap.third_place_id:
                        placement = "3rd"
                    elif snap.first_place_id >= 0:
                        placement = "other"
                players.append({
                    "user_id": p.user_id, "name": p.name, "team": p.team,
                    "kills": p.kills, "deaths": p.deaths, "assists": p.assists, "suicides": p.suicides,
                    "score": p.score, "seconds": max(0, seconds), "seconds_alive": max(0, seconds),
                    "won": won, "placement": placement,
                    "round_xp": p.round_xp, "end_xp": p.end_xp, "bonus_xp": p.bonus_xp,
                    "game_gp": p.game_gp, "bonus_gp": p.bonus_gp,
                    "counters": {"Kill": p.kills, "Assist": p.assists},
                })
            played = slot.played_level or snap.level or snap.map
            logger.info(f"{slot.spec.name}: match over on {played}, {len(players)} player(s), "
                        f"winner team {snap.winner_team}")
            # The Main Server issued match_id. A node-made id is not paid.
            if slot.match_id:
                await self.emit({"type": "match_end", "match_uid": slot.match_id, "key": slot.key,
                             "instance": slot.instance, "epoch": slot.epoch, "name": slot.spec.name, "map": played, "mode": slot.spec.mode,
                             "started": started, "ended": now, "elapsed": max(0, snap.elapsed),
                             "winner": snap.winner_team, "players": players})
        slot.match_reported = True
        if aborted or snapshot is None:
            slot.epoch += 1   # a new match begins: the Main Server records its participants separately
            slot.match_id, slot.match_requested = "", False
            roll_now = time.time()
            slot.match_started, slot.match_reported = roll_now, False
            kept: dict[int, Tracked] = {}
            for u, t in slot.players.items():
                if t.left is None:
                    fresh = replace(t.state, kills=0, deaths=0, assists=0, score=0,
                                    round_xp=0, end_xp=0, bonus_xp=0, game_gp=0, bonus_gp=0,
                                    suicides=0, on_winning_team=False)
                    kept[u] = Tracked(fresh, joined=roll_now, played=not fresh.spectator)
            slot.players = kept
            for player_id, t in kept.items():
                if t.state.user_id > 0:
                    await self.emit({"type": "player_joined", "key": slot.key, "player_id": player_id,
                                     "user_id": t.state.user_id, "name": t.state.name, "team": t.state.team,
                                     "instance": slot.instance, "epoch": slot.epoch})
