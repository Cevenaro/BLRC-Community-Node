"""blr-node: runs BLR.exe dedicated servers and reports them to a BLRC Main Server.

  python -m blr_node run [--respawn]     connect to Main Server and supervise configured game servers
  python -m blr_node service ...         install, remove or run the node as a Windows service (see service.py)
  python -m blr_node build-client ...    copy a trimmed dedicated-server client (~0.9 GB) from a full Live depot
  python -m blr_node request ...         request onboarding on Main Server; prints this node's 8-char code
  python -m blr_node probe [map] [mode]  boot one local server without Main Server and print its state
  python -m blr_node probe-all           boot every map once (acceptance test for a client copy)
  python -m blr_node diagnose            log the UDP packets a client sends to a game server
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from . import config as config_mod
from . import log
from .catalog import launch_url
from .config import ServerSpec


def _probe(cfg: config_mod.Config, game_map: str, mode: str, seconds: int) -> None:
    from .game.process import GameProcess
    spec = ServerSpec(name="probe", map=game_map, mode=mode, bots=4)
    port = cfg.port_range[0]
    game = GameProcess(Path(cfg.blr_exe), port, launch_url(spec), cfg.args, cfg.tick_rate,
                       cfg.data_dir / "layout.json", bot_difficulty=spec.bot_difficulty)
    game.killer_aim = cfg.killcam_aim
    started = time.time()
    try:
        game.boot(cfg.boot_timeout)
        print(f"pid {game.pid} listening on udp {port} after {time.time() - started:.1f}s")
        end = time.time() + seconds
        while time.time() < end and game.alive():
            snap = game.snapshot()
            print(json.dumps({k: v for k, v in asdict(snap).items() if k != "players"}),
                  [f"{p.name}({p.user_id}) t{p.team} {p.kills}/{p.deaths}{' bot' if p.bot else ''}"
                   for p in snap.players])
            game.relisten()
            time.sleep(5)
    finally:
        game.stop()


def _build_client(args) -> None:
    from . import clientpack
    source, dest = Path(args.source), Path(args.dest)
    if args.dry_run:
        p = clientpack.plan(source, args.textures, args.audio, args.exclude)
        print(f"would keep {len(p.keep)} files ({p.kept_bytes / 1e9:.2f} GB), {len(p.stub)} stubs, "
              f"{p.skipped_bytes / 1e9:.2f} GB left out")
        return
    clientpack.build(source, dest, args.textures, args.audio, args.link, args.exclude)
    print(f"set [game] exe = '{dest / clientpack.EXE}' in config.toml")


def _probe_all(cfg: config_mod.Config, args) -> None:
    """Boots each map in turn (one game server at a time) and prints PASS/FAIL with load time and RAM."""
    from .catalog import all_maps
    from .game.process import GameProcess
    exe = Path(args.exe or cfg.blr_exe)
    port = cfg.port_range[0]
    wanted = {m.lower() for m in args.maps} if args.maps else None
    failed = 0
    for info in all_maps():
        if wanted and info.package.lower() not in wanted and info.provider.lower() not in wanted:
            continue
        spec = ServerSpec(name="probe", map=info.package, mode=args.mode, bots=4)
        game = GameProcess(exe, port, launch_url(spec), cfg.args, cfg.tick_rate, cfg.data_dir / "layout.json",
                           bot_difficulty=spec.bot_difficulty)
        game.killer_aim = cfg.killcam_aim
        started = time.time()
        try:
            game.boot(args.timeout)
            time.sleep(3)
            snap = game.snapshot()
            ok = game.alive() and snap.listening
            mem = game.proc.working_set() if hasattr(game.proc, "working_set") else 0
            print(f"{'PASS' if ok else 'FAIL'} {info.package:18s} {time.time() - started:5.1f}s "
                  f"map={snap.map} players={len(snap.players)} {mem / 1e6:.0f} MB", flush=True)
            failed += 0 if ok else 1
        except Exception as ex:
            failed += 1
            print(f"FAIL {info.package:18s} {time.time() - started:5.1f}s {ex}", flush=True)
        finally:
            game.stop()
            time.sleep(2)
    print(f"{failed} failure(s)")


def _diagnose(advertised: int, shift: int, seconds: int) -> None:
    """Logging UDP relay in front of a game server whose real port is advertised+shift."""
    import select
    import socket
    real = ("127.0.0.1", advertised + shift)
    front = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    front.bind(("0.0.0.0", advertised))
    back = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    clients: set[tuple] = set()
    print(f"relay udp {advertised} -> {real[1]} for {seconds}s", flush=True)
    end = time.time() + seconds
    while time.time() < end:
        ready, _, _ = select.select([front, back], [], [], 1)
        for s in ready:
            try:
                data, addr = s.recvfrom(65536)
            except ConnectionResetError:
                print(f"{time.strftime('%X')} (icmp port unreachable)", flush=True)
                continue
            if s is front:
                print(f"{time.strftime('%X')} {addr[0]}:{addr[1]} -> server {len(data):4d}  {data[:40].hex()}", flush=True)
                clients.add(addr)
                back.sendto(data, real)
            else:
                print(f"{time.strftime('%X')} server -> client        {len(data):4d}  {data[:40].hex()}", flush=True)
                for c in clients:
                    front.sendto(data, c)


def main() -> None:
    parser = argparse.ArgumentParser(prog="blr_node")
    parser.add_argument("-c", "--config", default="config.toml")
    sub = parser.add_subparsers(dest="command", required=True)
    run_cmd = sub.add_parser("run")
    run_cmd.add_argument("--respawn", action="store_true",
                         help="restart the node automatically if it exits unexpectedly")
    run_cmd.add_argument("--stop-on-stdin", action="store_true", help="stop when stdin closes (the Windows service)")
    service = sub.add_parser("service", help="the node as a Windows service")
    service.add_argument("action", choices=("install", "uninstall", "run"))
    service.add_argument("--home", required=True, help="folder with config.toml, data, logs and client")
    service.add_argument("--source", default="", help="install: the game's 'Live' folder to copy the server files from")
    service.add_argument("--main", default="", help="install: Main Server address")
    service.add_argument("--user-sid", default="", help="install: who may start and stop it without administrator rights")
    service.add_argument("--setup-code-stdin", action="store_true", help="install: read the page's setup code from stdin")
    service.add_argument("--delete-data", action="store_true", help="uninstall: also delete the settings and the key")
    ask = sub.add_parser("request", help="request onboarding on Main Server; prints a short code and waits")
    ask.add_argument("--main", default="", help="Main Server node API (default ws://127.0.0.1:9010/node)")
    ask.add_argument("--name", required=True)
    ask.add_argument("--public-host", default="")
    ask.add_argument("--region", default="")
    probe = sub.add_parser("probe")
    probe.add_argument("map", nargs="?", default="HeloDeck")
    probe.add_argument("mode", nargs="?", default="TDM")
    probe.add_argument("--seconds", type=int, default=60)
    probe.add_argument("--exe", help="BLR.exe to use instead of [game] exe")
    probe_all = sub.add_parser("probe-all", help="boot every map once (acceptance test for a trimmed client)")
    probe_all.add_argument("--exe")
    probe_all.add_argument("--mode", default="TDM")
    probe_all.add_argument("--maps", nargs="*", help="only these maps (default: all)")
    probe_all.add_argument("--timeout", type=int, default=120)
    bc = sub.add_parser("build-client", help="copy a trimmed client (BLR.exe + cooked packages) for this node")
    bc.add_argument("--source", required=True, help="the depot's 'Live' folder")
    bc.add_argument("--dest", required=True)
    bc.add_argument("--textures", choices=("keep", "stub", "drop"), default="drop")
    bc.add_argument("--audio", choices=("keep", "stub", "drop"), default="drop")
    bc.add_argument("--exclude", action="append", default=[], help="extra glob (lower-case, relative to Live)")
    bc.add_argument("--link", action="store_true", help="hard-link instead of copying (same volume)")
    bc.add_argument("--dry-run", action="store_true")
    diag = sub.add_parser("diagnose")
    diag.add_argument("--port", type=int, default=7777)
    diag.add_argument("--shift", type=int, default=2)
    diag.add_argument("--seconds", type=int, default=180)
    args = parser.parse_args()

    if args.command == "request":
        from .config import normalize_main
        from .identity import code_for, ensure
        from .link import request_auth
        data = Path("data")
        public, _private = ensure(data)
        code = code_for(public)
        main_url = normalize_main(args.main)
        print(f"code {code}")
        print(f"waiting for {main_url} to approve this key (automatic if enabled, or up to 48h manual window)")
        try:
            res = asyncio.run(request_auth(main_url, args.name, args.public_host, args.region, data,
                                           wait=True, keep_waiting_on_close=True))
        except (OSError, asyncio.TimeoutError, RuntimeError) as ex:
            sys.exit(str(ex) or type(ex).__name__)
        if res.get("state") == "waiting":
            hrs = int(res.get("expires_in") or 172_800) // 3600
            print(f"queued on Main Server (code {res.get('code') or code}, valid for {hrs}h); "
                  "start `python -m blr_node run` and it will connect automatically once approved")
        else:
            print(f"approved as '{res.get('name') or args.name}'")
        return
    if args.command == "service":
        from .service import main as service_main
        sys.exit(service_main(args))
    if args.command == "run" and args.respawn:
        from .agent import respawn
        sys.exit(respawn(["-c", args.config, "run"]))
    cfg = config_mod.load(args.config)
    log.setup(cfg.data_dir.parent / "logs")
    if args.command == "build-client":
        _build_client(args)
    elif args.command == "probe-all":
        _probe_all(cfg, args)
    elif args.command == "probe":
        if args.exe:
            cfg.blr_exe = args.exe
        _probe(cfg, args.map, args.mode, args.seconds)
    elif args.command == "diagnose":
        _diagnose(args.port, args.shift, args.seconds)
    else:
        from .agent import run
        try:
            asyncio.run(run(cfg, stop_on_stdin=args.stop_on_stdin))
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
