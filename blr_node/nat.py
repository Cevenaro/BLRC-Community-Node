"""Players reach the game servers without an open port (NAT traversal, `[nat] enabled`).

Main Server lists the servers like player-hosted matches. The launcher of a player who joins sends an offer through Main
Server, this module answers it, and both sides look for a direct way through their routers (ICE, libjuice 1.7.6, the
same juice.dll the launcher uses). Each player gets one local UDP socket, so that the game server sees separate players.
"""
from __future__ import annotations

import asyncio
import ctypes
import hashlib
import socket
import threading
import time
from ctypes import c_char_p, c_int, c_size_t, c_uint16, c_void_p
from pathlib import Path
from typing import Awaitable, Callable

from . import log
from .config import Config

logger = log.get("Nat")

JUICE = Path(__file__).resolve().parent.parent / "native" / "juice.dll"
SIGNALS = ("ice", "candidate", "ice_done")
STUN_HOST, STUN_PORT = "stun.cloudflare.com", 3478   # only tells this PC its own public address
JUICE_SHA256 = "480ebe75f67f2458a10cd90b28ed0c198b79356e6d6f6ac474a871462e211c54"
DISCONNECTED, CONNECTED, COMPLETED, FAILED = 0, 3, 4, 5
MAX_PIPES = 128
MAX_SDP = 4096
MAX_CANDIDATES = 20
CONNECT_TIMEOUT = 60.0
NO_LOG = 6

STATE_CB = ctypes.CFUNCTYPE(None, c_void_p, c_int, c_void_p)
CANDIDATE_CB = ctypes.CFUNCTYPE(None, c_void_p, c_char_p, c_void_p)
DONE_CB = ctypes.CFUNCTYPE(None, c_void_p, c_void_p)
RECV_CB = ctypes.CFUNCTYPE(None, c_void_p, c_void_p, c_size_t, c_void_p)


class JuiceConfig(ctypes.Structure):
    _fields_ = [("concurrency_mode", c_int), ("stun_server_host", c_char_p), ("stun_server_port", c_uint16),
                ("turn_servers", c_void_p), ("turn_servers_count", c_int), ("bind_address", c_char_p),
                ("local_port_range_begin", c_uint16), ("local_port_range_end", c_uint16),
                ("cb_state_changed", STATE_CB), ("cb_candidate", CANDIDATE_CB), ("cb_gathering_done", DONE_CB),
                ("cb_recv", RECV_CB), ("user_ptr", c_void_p)]


_library = None


def library():
    """juice.dll, loaded once. Raises OSError when it is missing or not the file this was written for."""
    global _library
    if _library is None:
        if not JUICE.is_file():
            raise OSError("native/juice.dll is missing")
        if hashlib.sha256(JUICE.read_bytes()).hexdigest() != JUICE_SHA256:
            raise OSError("native/juice.dll is not the expected file")
        _library = bind(ctypes.CDLL(str(JUICE)))
    return _library


def bind(lib):
    lib.juice_create.argtypes, lib.juice_create.restype = [ctypes.POINTER(JuiceConfig)], c_void_p
    for name, *args in (("juice_destroy",), ("juice_gather_candidates",), ("juice_set_remote_gathering_done",),
                        ("juice_get_local_description", c_char_p, c_size_t), ("juice_set_remote_description", c_char_p),
                        ("juice_add_remote_candidate", c_char_p), ("juice_send", c_char_p, c_size_t)):
        getattr(lib, name).argtypes = [c_void_p, *args]
    lib.juice_destroy.restype = None
    lib.juice_set_log_level(NO_LOG)
    return lib


class Pipe:
    """One player on one game server. libjuice calls back on its own thread; game packets never wait for the loop."""

    def __init__(self, lib, port: int, send: Callable[[dict], None], changed: Callable[[int], None],
                 stun: tuple[str, int] = (STUN_HOST, STUN_PORT)):
        self.lib, self.send = lib, send
        self.up = False
        self.offer = ""             # the player's description; another one means that their launcher started over
        self.candidates: list[tuple[float, bytes]] = []     # with the time they came, they can overtake the description
        self._closed = False
        self._lock = threading.Lock()      # juice_destroy must not overtake a juice_send
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.settimeout(1.0)
        self._socket.connect(("127.0.0.1", port))

        def state(_agent, value, _user):
            self.up = value in (CONNECTED, COMPLETED)
            changed(value)

        def received(_agent, data, size, _user):
            try:
                self._socket.send(ctypes.string_at(data, size))
            except OSError:
                pass        # the game server is between two maps, or the pipe is closing

        self._callbacks = (STATE_CB(state), CANDIDATE_CB(lambda _a, sdp, _u: send({"type": "candidate",
                                                                                     "sdp": sdp.decode()})),
                           DONE_CB(lambda _a, _u: send({"type": "ice_done"})), RECV_CB(received))
        config = JuiceConfig(stun_server_host=stun[0].encode() or None, stun_server_port=stun[1],
                             bind_address=b"0.0.0.0", cb_state_changed=self._callbacks[0],
                             cb_candidate=self._callbacks[1], cb_gathering_done=self._callbacks[2],
                             cb_recv=self._callbacks[3])
        self._agent = lib.juice_create(ctypes.byref(config))
        if not self._agent:
            self._socket.close()
            raise OSError("juice_create failed")
        threading.Thread(target=self._from_game, name=f"nat-{port}", daemon=True).start()

    def signal(self, kind: str, sdp: str) -> None:
        if kind == "ice" and not self.offer:
            self.offer = sdp
            if self.lib.juice_set_remote_description(self._agent, sdp.encode()) != 0:
                raise OSError("the player's launcher sent a description that can't be used")
            text = ctypes.create_string_buffer(MAX_SDP)
            if self.lib.juice_get_local_description(self._agent, text, len(text)) != 0:
                raise OSError("juice_get_local_description failed")
            self.send({"type": "ice", "sdp": text.value.decode()})      # before the candidates that belong to it
            if self.lib.juice_gather_candidates(self._agent) != 0:
                raise OSError("juice_gather_candidates failed")
            for _when, candidate in self.candidates:
                self.lib.juice_add_remote_candidate(self._agent, candidate)
        elif kind == "candidate":
            self.candidates = [*self.candidates[-(MAX_CANDIDATES - 1):], (time.monotonic(), sdp.encode())]
            if self.offer:
                self.lib.juice_add_remote_candidate(self._agent, sdp.encode())
        elif kind == "ice_done" and self.offer:
            self.lib.juice_set_remote_gathering_done(self._agent)

    def _from_game(self) -> None:
        while not self._closed:
            try:
                data = self._socket.recv(4096)
            except TimeoutError:
                continue
            except OSError:         # nothing listens on the game port right now
                if not self._closed:
                    threading.Event().wait(0.05)
                continue
            with self._lock:
                if self.up and not self._closed:
                    self.lib.juice_send(self._agent, data, len(data))

    def close(self) -> None:
        """Waits for libjuice's thread, so never call it from a callback."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self.lib.juice_destroy(self._agent)
        self._socket.close()


class NatPipes:
    def __init__(self, cfg: Config, send: Callable[[dict], Awaitable[None]], port_of: Callable[[str], int | None]):
        self.cfg, self._send, self._port_of = cfg, send, port_of
        self.pipes: dict[tuple[str, int], Pipe] = {}
        self.supported = False      # Main Server said it lists this node's servers for NAT traversal
        self.error = ""
        self._tasks: set[asyncio.Task] = set()
        self._order = asyncio.Lock()      # messages of one player must not overtake each other
        if cfg.nat_enabled:
            self.check()

    def check(self) -> bool:
        try:
            library()
            self.error = ""
        except OSError as ex:
            self.error = str(ex)
            logger.error(f"NAT traversal is not available: {ex}")
        return not self.error

    def active(self) -> bool:
        return self.cfg.nat_enabled and not self.error

    def describe(self) -> dict:
        return {"enabled": self.cfg.nat_enabled, "supported": self.supported, "error": self.error,
                "players": sum(1 for p in self.pipes.values() if p.up)}

    async def handle(self, message: dict) -> None:
        kind, key, sdp = message.get("type"), str(message.get("key") or ""), message.get("sdp") or ""
        peer = message.get("peer")
        if (not self.active() or type(peer) is not int or peer <= 0 or not isinstance(sdp, str) or len(sdp) > MAX_SDP
                or (kind != "ice_done" and not sdp)):
            return
        async with self._order:
            pipe = self.pipes.get((key, peer))
            try:
                if pipe is None:
                    pipe = self._open(key, peer)
                elif kind == "ice" and pipe.offer and pipe.offer != sdp:
                    await self._drop((key, peer), pipe)
                    recent = [c for c in pipe.candidates if c[0] > time.monotonic() - 5]
                    pipe = self._open(key, peer)
                    if pipe is not None:
                        pipe.candidates = recent
                if pipe is not None:
                    await asyncio.to_thread(pipe.signal, kind, sdp)
            except (OSError, ValueError) as ex:
                logger.warning(f"player {peer} could not be connected to server {key}: {ex}")
                if (pipe := self.pipes.get((key, peer))) is not None:
                    await self._drop((key, peer), pipe)

    def _open(self, key: str, peer: int) -> Pipe | None:
        port = self._port_of(key)
        if port is None:
            return None
        if len(self.pipes) >= MAX_PIPES:
            logger.warning(f"player {peer} was not connected: {MAX_PIPES} connections are open")
            return None
        loop = asyncio.get_running_loop()

        def post(call, *args) -> None:
            try:
                loop.call_soon_threadsafe(call, *args)
            except RuntimeError:
                pass        # the node is stopping

        pipe = Pipe(library(), port,
                    lambda m: post(self._spawn, lambda: self._send({**m, "key": key, "peer": peer})),
                    lambda state: post(self._changed, key, peer, pipe, state))
        self.pipes[(key, peer)] = pipe
        loop.call_later(CONNECT_TIMEOUT, lambda: None if pipe.up else self._changed(key, peer, pipe, FAILED))
        return pipe

    def _spawn(self, make: Callable[[], Awaitable[None]]) -> None:
        task = asyncio.ensure_future(make())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _changed(self, key: str, peer: int, pipe: Pipe, state: int) -> None:
        if self.pipes.get((key, peer)) is not pipe:
            return
        if state == CONNECTED:
            logger.info(f"player {peer} is connected to server {key}")
        elif state in (FAILED, DISCONNECTED):
            logger.info(f"player {peer} is no longer connected to server {key}, or never was")
            self._spawn(lambda: self._drop((key, peer), pipe))

    async def _drop(self, slot: tuple[str, int], pipe: Pipe) -> None:
        if self.pipes.get(slot) is pipe:
            del self.pipes[slot]
        await asyncio.to_thread(pipe.close)

    async def stop(self) -> None:
        for slot, pipe in list(self.pipes.items()):
            await self._drop(slot, pipe)
