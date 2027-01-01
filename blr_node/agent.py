"""`run`: supervises dedicated BLR.exe servers and maintains the Main Server WebSocket link."""
from __future__ import annotations

import asyncio
import contextlib
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__, log
from .clientpack import KNOWN_EXE_SHA256, sha256
from .config import Config
from .identity import code_for, ensure
from .link import Link
from .panel import Panel
from .ping import serve as serve_ping
from .release import RELEASE
from .shim import Shim
from .supervisor import Supervisor
from .turn import TurnServer

logger = log.get("Node")
RESTART_EXIT_CODE = 75


def respawn(argv: list[str]) -> int:
    """`run --respawn`: runs the node as a child and restarts it if it exits with RESTART_EXIT_CODE or crashes
    (non-zero, after 5 s). A clean exit (0) stops it."""
    while True:
        code = subprocess.call([sys.executable, "-m", "blr_node", *argv])
        if code == 0:
            return 0
        if code == RESTART_EXIT_CODE:
            logger.info("node requested a restart; starting it again")
        else:
            logger.warning(f"node exited with code {code}; starting it again in 5 s")
            time.sleep(5)


def _stdin_closed() -> asyncio.Event:
    """Set once nobody holds the other end of stdin: the Windows service closes it to ask for a clean stop."""
    closed, loop = asyncio.Event(), asyncio.get_running_loop()

    def watch() -> None:
        with contextlib.suppress(OSError, ValueError):
            while sys.stdin.buffer.read(1):
                pass
        with contextlib.suppress(RuntimeError):     # the loop has ended already
            loop.call_soon_threadsafe(closed.set)

    threading.Thread(target=watch, name="stdin", daemon=True).start()
    return closed


async def run(cfg: Config, stop_on_stdin: bool = False) -> None:
    if not Path(cfg.blr_exe).is_file():
        raise SystemExit(f"[game] exe not found: {cfg.blr_exe}")
    if not cfg.allow_unknown_exe:
        found = await asyncio.to_thread(sha256, Path(cfg.blr_exe))
        if found != KNOWN_EXE_SHA256:
            raise SystemExit(f"[game] exe {cfg.blr_exe} is not the v1.40 depot build (sha256 {found[:16]}...); set "
                             "allow_unknown_exe = true under [game] to run it anyway")
    from .navmesh_bundle import apply_navmesh_fixes
    await asyncio.to_thread(apply_navmesh_fixes, cfg.blr_exe)
    stop = _stdin_closed() if stop_on_stdin else asyncio.Event()
    pub_hex, _ = ensure(cfg.data_dir)
    onboard_code = code_for(pub_hex)
    if not cfg.public_host:
        cfg.public_host = "127.0.0.1"
        logger.warning("[node] public_host was empty; defaulting to 127.0.0.1 (set your host IP/domain in config.toml or Web Panel > Settings for remote players)")
    logger.info(f"{RELEASE} ({__version__}) '{cfg.name}' ({cfg.region or 'no region'}), code {onboard_code}, "
                f"public host {cfg.public_host or '-'}, ports {cfg.port_range[0]}-{cfg.port_range[1]}, "
                f"{len(cfg.servers)} persistent server(s)")
    link = Link(cfg)
    supervisor = Supervisor(cfg, link.emit)
    link.supervisor = supervisor
    shim = None
    if cfg.data_source == "shim":
        shim = Shim(link.tickets, cfg.shim_host, server_user_id=cfg.shim_user_id)
        await shim.start()
    logger.info(f"game servers read player data from {'the local shim (join tickets)' if shim else 'a Main Server address'}")
    ping = await serve_ping()
    turn = TurnServer(cfg)
    await turn.start()
    link.turn = turn
    panel = Panel(cfg, supervisor, link)
    await panel.start()
    await link.maps.prepare()
    work = asyncio.ensure_future(asyncio.gather(link.run(), supervisor.run(), link.maps.run()))
    restart = asyncio.ensure_future(link.restart.wait())
    stopped = asyncio.ensure_future(stop.wait())
    exit_code = 0
    try:
        await asyncio.wait({work, restart, stopped}, return_when=asyncio.FIRST_COMPLETED)
        if stopped.done():
            logger.info("stopping the node")
        elif restart.done():
            logger.warning("restarting the node")
            exit_code = RESTART_EXIT_CODE
        else:
            work.result()
    finally:
        for task in (work, restart, stopped):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await supervisor.stop_all()
        if ping is not None:
            ping.close()
        await link.nat.stop()
        await turn.stop()
        await panel.stop()
        if shim:
            await shim.stop()
    if exit_code:
        sys.exit(exit_code)
