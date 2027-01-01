"""Outbound WebSocket to the Main Server's node API: hello, heartbeats, events, and orders (acked by id)."""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import ssl
import time
from dataclasses import asdict, is_dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from . import __version__, log
from .config import Config, save_nat, validate_bot_difficulty
from .custom_maps import MapLibrary, listed
from .dlc import DlcStore, NodeDlcError, is_fs_lock_error
from .fsutil import atomic_write
from .identity_sync import IdentitySync
from .nat import SIGNALS, NatPipes
from .shim import Tickets

if TYPE_CHECKING:
    from .supervisor import Supervisor

logger = log.get("Link")
RECONNECT_DELAYS = (1, 2, 5, 10, 30)
# Once this node has been approved, Request Onboarding stays off until the link has been down this long.
ONBOARD_LOCK_SECONDS = 600
# Events that must reach the Main Server: written to the outbox file, resent until the Main Server acks them.
RELIABLE = {"match_end"}
# Orders that restart or reconfigure servers: executed one at a time, in arrival order.
SERIAL_ORDERS = {"configure_server", "reset_match", "restart_server", "set_servers", "turn_grant",
                 "dlc_chunk", "dlc_apply", "dlc_remove"}
WS_MAX_SIZE = 16 * 2 ** 20                           # a trimmed DLC zip (base64) travels in one message
OUTBOX_MAX = 500
RESEND_AFTER = 30  # seconds before an unacked report is sent again on a live link


class Outbox:
    """Reports not yet acknowledged by the Main Server, kept in `data/outbox.jsonl` so a node restart or an outage of
    up to `max_items` matches loses nothing (beyond that see the retention policy below). Entries are keyed by `match_uid`; the Main Server pays each uid once, so resending is safe
    and it acks (match_ack) duplicates too."""

    # Retention policy. At most `max_items` unacked reports are kept for resending. When more arrive (the Main Server
    # has been away for hundreds of matches) the OLDEST are moved to `outbox-overflow.jsonl` next to the outbox: not
    # resent automatically, but not lost either, an operator can feed them back; the count is raised as an alarm in
    # the heartbeat (`node.outbox`). This is a bounded buffer, not unlimited lossless outage recovery.
    #
    # Storage faults never reach the caller: a failed write (disk full, permissions) keeps the report in memory,
    # flags `degraded` (also in the heartbeat) and is retried on the next change, so a full disk degrades reward
    # durability, not gameplay.
    def __init__(self, path: Path, max_items: int = OUTBOX_MAX):
        self.path = path
        self.max_items = max_items
        self.items: dict[str, dict] = {}
        self.sent: dict[str, float] = {}
        self.overflowed = 0       # reports moved to the overflow file since this process started
        self.lost = 0             # reports that could be neither kept nor spilled
        self.degraded = False     # the last attempt to write the outbox file failed
        self.last_error = ""
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    message = json.loads(line)
                    self.items[str(message["match_uid"])] = message
                except (json.JSONDecodeError, KeyError):
                    logger.warning(f"outbox: skipped a damaged line in {path}")
            if self.items:
                logger.info(f"outbox: {len(self.items)} unsent report(s) from an earlier run")

    @property
    def overflow_path(self) -> Path:
        return self.path.with_name(self.path.stem + "-overflow" + self.path.suffix)

    def stats(self) -> dict:
        return {"pending": len(self.items), "overflowed": self.overflowed, "lost": self.lost,
                "degraded": self.degraded, "error": self.last_error}

    def _rewrite(self) -> None:
        """Persist the pending reports (temp file + replace). Never raises: see the policy above."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                f.write("".join(json.dumps(m) + "\n" for m in self.items.values()))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            if self.degraded:
                logger.info("outbox: storage works again, reports are on disk")
            self.degraded, self.last_error = False, ""
        except OSError as ex:
            if not self.degraded:
                logger.error(f"outbox: cannot write {self.path} ({ex}); keeping {len(self.items)} report(s) in memory "
                             f"only, they are lost if the node restarts before the Main Server acks them")
            self.degraded, self.last_error = True, str(ex)

    def _spill(self, uid: str, message: dict) -> None:
        try:
            with self.overflow_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(message) + "\n")
            self.overflowed += 1
            logger.error(f"outbox full ({self.max_items}): report {uid} moved to {self.overflow_path.name}; it will "
                         f"not be resent automatically")
        except OSError as ex:
            self.lost += 1
            logger.error(f"outbox full ({self.max_items}) and {self.overflow_path.name} is not writable ({ex}): "
                         f"report {uid} is LOST: {json.dumps(message)[:500]}")

    def add(self, message: dict) -> None:
        self.items[str(message["match_uid"])] = message
        while len(self.items) > self.max_items:
            uid = next(iter(self.items))
            self._spill(uid, self.items.pop(uid))
            self.sent.pop(uid, None)
        self._rewrite()

    def ack(self, uid: str) -> None:
        if self.items.pop(uid, None) is not None:
            self.sent.pop(uid, None)
            self._rewrite()

    def due(self, now: float, force: bool = False) -> list[dict]:
        """Reports to (re)send: all of them after a reconnect, otherwise the ones last sent RESEND_AFTER ago."""
        return [m for uid, m in self.items.items() if force or now - self.sent.get(uid, 0) >= RESEND_AFTER]

    def mark_sent(self, message: dict, now: float) -> None:
        self.sent[str(message["match_uid"])] = now


def _tls_context(url: str) -> ssl.SSLContext | None:
    if not url.startswith("wss://"):
        return None
    ctx = ssl.create_default_context()
    with contextlib.suppress(ImportError, OSError):
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    return ctx


def _connect(cfg: Config):
    url = cfg.effective_main_url()
    return connect(url, ssl=_tls_context(url), open_timeout=15, ping_interval=20,
                   ping_timeout=20, max_size=WS_MAX_SIZE)


# Version of the node <-> Main Server messages. 2: get_config / set_servers / restart_server / tail_log orders,
# per-server rss / cpu_seconds / uptime and a `node` block in heartbeats. A Main Server that does not know the field
# treats the node as protocol 1 (start_server / stop_server / kick only).
# 3: every server description, player_joined and match_end carries `instance` (new per game process) and `epoch`
# (match counter); the Main Server only pays reports that have them (checked against that match's participants).
# 4: private node software updates; not part of the community node, so it does not list those orders.
# 5: match_end players carry `counters` (Kill, Assist, and any FoxScoring event the node can read).
# 6: hello may include `turn` (STUN/TURN beside the game servers). `turn_grant` adds short-lived credentials.
PROTOCOL = 6
# Bounded remote-control orders. Main Server can configure existing servers, reset matches, kick players, and
# inspect logs/config when the node has opted in — it can never create or delete server instances remotely.
ORDERS = ["kick", "configure_server", "reset_match", "restart_server", "get_config", "set_servers", "tail_log",
          "get_bots", "set_bots",
          "dlc_chunk", "dlc_apply", "dlc_remove", "dlc_status",
          "turn_grant"]
REMOTE_ORDERS = {"kick", "configure_server", "reset_match", "restart_server", "get_config", "set_servers", "tail_log",
                 "get_bots", "set_bots",
                 "dlc_chunk", "dlc_apply", "dlc_remove", "dlc_status"}


def _hello(cfg: Config, servers: list[dict], dlc: dict | None = None,
           propose: dict | None = None) -> dict:
    return {"type": "hello", "nat": cfg.nat_enabled, "dlc": dlc or {}, "name": cfg.name, "region": cfg.region,
            "public_host": cfg.public_host, "version": __version__, "protocol": PROTOCOL, "orders": ORDERS,
            "max_servers": cfg.max_servers, "port_range": list(cfg.port_range), "data_source": cfg.data_source,
            "servers": servers, "remote_control": cfg.remote_control_enabled(),
            "turn": dict(getattr(cfg, "turn_advertised", {}) or {}), "identity": {"propose": propose or {}}}


async def _handshake(ws: ClientConnection, cfg: Config, servers: list[dict],
                     dlc: dict | None = None, propose: dict | None = None) -> dict:
    """Challenge, then a signed hello. A welcome with no challenge is an older Main Server."""
    from .identity import ensure, sign
    first = json.loads(await asyncio.wait_for(ws.recv(), 15))
    if first.get("type") == "welcome":
        return first
    if first.get("type") != "challenge":
        raise ConnectionError(first.get("error") or "no challenge")
    public, private = ensure(cfg.data_dir)
    hello = _hello(cfg, servers, dlc, propose)
    hello["pubkey"] = public
    hello["signature"] = sign(private, str(first.get("nonce") or ""))
    await ws.send(json.dumps(hello))
    return json.loads(await asyncio.wait_for(ws.recv(), 15))


DEFAULT_ONBOARD_TTL = 172_800  # 48 hours (2 days)


async def request_auth(url: str, name: str, public_host: str, region: str, data_dir,
                       *, wait: bool = True, keep_waiting_on_close: bool = False) -> dict:
    """Asks Main Server to pair this node's Ed25519 public key (auto-approved immediately or queued for 2 days)."""
    from .identity import code_for, ensure
    public, _ = ensure(Path(data_dir))
    local_code = code_for(public)
    base = url.rstrip("/")
    join = base[:-len("/node")] + "/node/join" if base.endswith("/node") else base + "/node/join"
    async with connect(join, ssl=_tls_context(join), open_timeout=15, ping_interval=20, ping_timeout=20,
                       max_size=WS_MAX_SIZE) as ws:
        await ws.send(json.dumps({"pubkey": public, "name": name, "public_host": public_host,
                                  "region": region, "version": __version__}))
        reply = json.loads(await asyncio.wait_for(ws.recv(), 30))
        if reply.get("type") == "error":
            raise RuntimeError(reply.get("error") or "rejected")
        if reply.get("type") == "approved":
            return {
                "state": "approved",
                "code": reply.get("code") or local_code,
                "name": reply.get("name") or name,
                "auto": bool(reply.get("auto")),
            }
        code = str(reply.get("code") or local_code)
        expires_in = max(60, int(reply.get("expires_in") or DEFAULT_ONBOARD_TTL))
        if not wait:
            return {"state": "waiting", "code": code, "expires_in": expires_in}
        try:
            deadline = time.time() + expires_in
            while True:
                remaining = max(1.0, deadline - time.time())
                reply = json.loads(await asyncio.wait_for(ws.recv(), remaining))
                if reply.get("type") == "approved":
                    return {"state": "approved", "code": code, "name": reply.get("name") or name, "auto": False}
                if reply.get("type") in ("expired", "error"):
                    raise RuntimeError(reply.get("error") or "the onboarding request expired")
        except (ConnectionClosed, asyncio.TimeoutError):
            if keep_waiting_on_close and time.time() < deadline:
                return {"state": "waiting", "code": code, "expires_in": max(60, int(deadline - time.time()))}
            raise


async def check_token(cfg: Config) -> tuple[bool, str]:
    """Connects with the node key and waits for the welcome."""
    try:
        async with _connect(cfg) as ws:
            reply = await _handshake(ws, cfg, [])
            return reply.get("type") == "welcome", reply.get("name") or reply.get("error", "")
    except InvalidStatus as ex:
        return False, f"HTTP {ex.response.status_code}"
    except (OSError, asyncio.TimeoutError, ConnectionClosed) as ex:
        return False, str(ex) or type(ex).__name__


class Link:
    EMPTY_POLL = 5.0   # seconds between checks while a staged DLC reload waits for servers to empty

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.supervisor: Supervisor | None = None
        self._ws: ClientConnection | None = None
        self.onboarded = (cfg.data_dir / "onboarded").is_file()
        self.onboard_state: str = "approved" if self.onboarded else "idle"
        self.onboard_expires_at: float = 0.0
        self.onboard_error: str = ""
        self._wake_connect = asyncio.Event()
        self._identity_reply = asyncio.Event()
        self._last_auto_join: float = 0.0
        # A restart of an already-approved node starts the 10-minute clock immediately. A node that has never
        # been approved leaves this empty, so the onboarding card stays available.
        self.down_since: float | None = time.time() if self.onboarded else None
        self.outbox = Outbox(cfg.data_dir / "outbox.jsonl")
        self.tickets = Tickets(self.request_ticket, cfg.ticket_ttl)
        self.identity = IdentitySync(cfg)
        self._requests: dict[int, asyncio.Future] = {}
        self._request_ids = itertools.count(1)
        self._order_lock = asyncio.Lock()
        self.dlc = DlcStore.from_config(cfg)
        self.maps = MapLibrary(cfg)
        self._restarts: set[asyncio.Task] = set()
        self.local_main = False     # the Main Server of a launcher, which only the players of this PC can reach
        self.nat = NatPipes(cfg, self._signal, self._listed_port)
        self.restart = asyncio.Event()
        self._dlc_restart_task: asyncio.Task | None = None

    def mark_onboarded(self) -> None:
        """The Main Server has accepted this key. Written once; the private key is a different file."""
        self.onboarded = True
        path = self.cfg.data_dir / "onboarded"
        if path.is_file():
            return
        atomic_write(path, f"{int(time.time())}\n")

    async def force_reconnect(self) -> None:
        """Immediately wake or cycle the Main Server link."""
        self._wake_connect.set()
        ws = self._ws
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    def note_up(self) -> None:
        self.down_since = None
        self.onboard_state = "approved"
        self.onboard_expires_at = 0.0
        self.onboard_error = ""
        self.mark_onboarded()

    def note_down(self, reset: bool = False) -> None:
        """Starts the outage clock. A later failure must not move it forward; `reset` does, from approval."""
        if reset or self.down_since is None:
            self.down_since = time.time()

    def down_seconds(self, now: float | None = None) -> int:
        if self._ws is not None or self.down_since is None:
            return 0
        now = time.time() if now is None else now
        return max(0, int(now - self.down_since))

    def onboarding_locked(self, now: float | None = None) -> bool:
        """True while an approved node is up, or has been unable to reach Main Server for under 10 minutes."""
        if not self.onboarded:
            return False
        if self._ws is not None or self.down_since is None:
            return True
        now = time.time() if now is None else now
        return (now - self.down_since) < ONBOARD_LOCK_SECONDS

    async def request_ticket(self, user_id: int) -> dict | None:
        """Asks the Main Server for a player's join ticket; None when the link is down, it refuses or is too slow."""
        ws = self._ws
        if ws is None:
            return None
        req = next(self._request_ids)
        future = asyncio.get_running_loop().create_future()
        self._requests[req] = future
        key = ""
        supervisor = self.supervisor
        if supervisor is not None:
            for slot in supervisor.slots.values():
                if any(tracked.left is None and tracked.state.user_id == user_id for tracked in slot.players.values()):
                    key = slot.key
                    break
        body = {"type": "ticket_request", "req": req, "user_id": user_id}
        if key:
            body["key"] = key
        try:
            await ws.send(json.dumps(body))
            return await asyncio.wait_for(future, self.cfg.ticket_timeout)
        except (ConnectionClosed, asyncio.TimeoutError):
            logger.warning(f"no join ticket for user {user_id} from the Main Server")
            return None
        finally:
            self._requests.pop(req, None)

    def reported(self) -> list[dict]:
        """The servers the Main Server hears about: not the ones with a custom map that is not approved, unless it is
        the one of a launcher on this PC."""
        servers = self.supervisor.describe() if self.supervisor is not None else []
        return servers if self.local_main else listed(servers)

    def _listed_port(self, key: str) -> int | None:
        """The game port of a server that the Main Server lists."""
        return next((int(s["port"]) for s in self.reported() if s["key"] == key), None)

    async def _signal(self, message: dict) -> None:
        ws = self._ws
        if ws is not None:
            with contextlib.suppress(ConnectionClosed):
                await ws.send(json.dumps(message))

    async def set_nat(self, enabled: bool) -> None:
        """Main Server lists the servers the other way at once. Players who are connected the old way are dropped."""
        if enabled and not self.nat.check():
            raise ValueError(f"NAT traversal is not available: {self.nat.error}")
        save_nat(self.cfg, enabled)
        if not enabled:
            await self.nat.stop()
        await self.advertise_turn()

    def _unlisted(self, key: str) -> bool:
        if self.local_main:
            return False
        slot = getattr(self.supervisor, "slots", {}).get(key)
        return slot is not None and bool(slot.unapproved_maps())

    async def emit(self, message: dict) -> None:
        holder = str(message.get("key", ""))   # the game server: one holder per server the player is on
        if message["type"] == "player_left":
            self.tickets.evict(int(message.get("user_id") or 0), holder)
        elif message["type"] == "player_joined":
            self.tickets.hold(int(message.get("user_id") or 0), holder)
        elif message["type"] == "server_stopped":
            self.tickets.release_holder(holder)
        if self._unlisted(holder) and message["type"] != "server_stopped":
            return   # the Main Server does not know this server, and nothing played on it is paid
        reliable = message["type"] in RELIABLE
        if reliable:
            self.outbox.add(message)  # on disk before anything is sent (a storage fault is contained there)
        ws = self._ws
        if ws is not None:
            try:
                await ws.send(json.dumps(message))
                if reliable:
                    self.outbox.mark_sent(message, time.time())
            except ConnectionClosed:
                pass
            except Exception as ex:   # reporting must never take a game server's supervision down with it
                logger.warning(f"could not send {message['type']}: {ex!r}")

    async def _flush(self, ws: ClientConnection, force: bool = False) -> None:
        now = time.time()
        for message in self.outbox.due(now, force):
            await ws.send(json.dumps(message))
            self.outbox.mark_sent(message, now)

    async def run(self) -> None:
        attempt = 0
        while True:
            try:
                async with _connect(self.cfg) as ws:
                    welcome = await _handshake(ws, self.cfg, self.reported(),
                                               self.dlc.scan(), self.identity.proposal())
                    if welcome.get("type") != "welcome":
                        raise ConnectionError(welcome.get("error", "no welcome"))
                    if welcome.get("data_source") == "shim":
                        self.cfg.data_source = "shim"
                    self.cfg.tier = str(welcome.get("tier") or "community")
                    self.identity.accept(welcome.get("identity"))
                    self.nat.supported = welcome.get("nat") is True
                    self.local_main = welcome.get("local") is True and ws.remote_address[0] in ("127.0.0.1", "::1")
                    logger.info(f"connected to {self.cfg.effective_main_url()} as node {welcome.get('node_id')} "
                                f"'{welcome.get('name')}' ({self.cfg.tier})")
                    attempt = 0
                    if self.local_main and self.maps.mods:
                        await self._forget_approved()
                    self._ws = ws
                    self.note_up()
                    if self.supervisor is not None:
                        await ws.send(json.dumps({"type": "heartbeat", "servers": self.reported(),
                                                  "node": {**self.supervisor.node_stats(),
                                                           "outbox": self.outbox.stats(),
                                                           "dlc": self.dlc.scan(),
                                                           "remote_control": self.cfg.remote_control_enabled()}}))
                    await self._flush(ws, force=True)
                    if self.supervisor is not None:
                        await self.supervisor.relogin_game_servers()
                    beat = asyncio.create_task(self._heartbeat(ws))
                    try:
                        async for raw in ws:
                            asyncio.create_task(self._order(ws, json.loads(raw)))
                    finally:
                        beat.cancel()
                        self._ws = None
                logger.warning("Main Server closed the connection")
            except InvalidStatus as ex:
                logger.error(f"Main Server refused this node (HTTP {ex.response.status_code})")
            except ConnectionError as ex:
                msg = str(ex) or type(ex).__name__
                if ("not approved" in msg.lower() and self.cfg.auto_onboard and not self.onboarded):
                    if time.time() - self._last_auto_join >= 600:
                        self._last_auto_join = time.time()
                        try:
                            res = await request_auth(
                                self.cfg.main_server, self.cfg.name, self.cfg.public_host,
                                self.cfg.region, self.cfg.data_dir, wait=False,
                            )
                            if res.get("state") == "approved":
                                logger.info(f"automatic onboarding succeeded as '{res.get('name') or self.cfg.name}'")
                                self.mark_onboarded()
                                self.onboard_state = "approved"
                                self.onboard_error = ""
                                attempt = 0
                            else:
                                ttl = int(res.get("expires_in") or DEFAULT_ONBOARD_TTL)
                                self.onboard_state = "waiting"
                                self.onboard_expires_at = time.time() + ttl
                                self.onboard_error = ""
                                logger.info(f"onboarding request {res.get('code')} queued on Main Server "
                                            f"(valid for {ttl // 3600}h); waiting for approval")
                        except Exception as jex:
                            self.onboard_error = str(jex) or type(jex).__name__
                            logger.warning(f"automatic onboarding request failed: {self.onboard_error}")
                else:
                    logger.warning(f"Main Server link: {msg}")
            except (OSError, asyncio.TimeoutError, ConnectionClosed, json.JSONDecodeError) as ex:
                logger.warning(f"Main Server link: {ex or type(ex).__name__}")
            except Exception as ex:   # a bug here must not end the node (gather would stop every game server)
                logger.exception(f"Main Server link failed unexpectedly: {ex!r}")
            self.note_down()
            self.local_main = False
            delay = RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)]
            attempt += 1
            self._wake_connect.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake_connect.wait(), delay)

    async def _forget_approved(self) -> None:
        """The node came from a Main Server with an approved list. The game of a player loads copied maps in another way than
        approved ones, so the servers that started with approved maps start again."""
        running = self.supervisor.describe() if self.supervisor is not None else []
        await self.maps.forget()
        for server in running:
            if server.get("mods"):
                task = asyncio.create_task(self.supervisor.restart(server["key"]))
                self._restarts.add(task)
                task.add_done_callback(self._restarts.discard)

    async def advertise_turn(self) -> None:
        """Tell Main Server the relay or NAT traversal is on or off without dropping the game servers."""
        ws = self._ws
        if ws is None:
            return
        servers = self.reported()
        dlc = self.dlc.scan() if self.dlc is not None else {}
        try:
            await ws.send(json.dumps(_hello(self.cfg, servers, dlc, self.identity.proposal())))
        except Exception as ex:
            logger.warning(f"could not advertise TURN: {ex}")

    async def send_identity(self, *fields: str) -> None:
        """The operator saved name / region / public host: tell the Main Server now, or in the next hello."""
        self.identity.edited(*fields)
        propose = self.identity.proposal()
        if self._ws is None or not propose:
            return
        self._identity_reply.clear()
        try:
            await self._ws.send(json.dumps({"type": "identity", "propose": propose}))
            await asyncio.wait_for(self._identity_reply.wait(), 4)   # an older Main Server never answers
        except (ConnectionClosed, asyncio.TimeoutError) as ex:
            logger.warning(f"the Main Server has not confirmed {propose}: {ex or type(ex).__name__}")

    async def _heartbeat(self, ws: ClientConnection) -> None:
        while True:
            await asyncio.sleep(self.cfg.heartbeat)
            await ws.send(json.dumps({"type": "heartbeat", "servers": self.reported(),
                                      "node": {**self.supervisor.node_stats(), "outbox": self.outbox.stats(),
                                               "dlc": self.dlc.scan(),
                                               "remote_control": self.cfg.remote_control_enabled()}}))
            await self._flush(ws)  # reports the Main Server has not acked yet (e.g. its database was down)

    async def _order(self, ws: ClientConnection, m: dict) -> None:
        kind, order_id = m.get("type"), m.get("id")
        if kind == "match_ack":
            if m.get("status") == "rejected":   # dropped for good, not paid: say why, there is no retry
                logger.warning(f"match report {m.get('match_uid')} was rejected by the Main Server: {m.get('reason')}")
            self.outbox.ack(str(m.get("match_uid", "")))
            return
        if kind == "join_ticket":
            future = self._requests.get(m.get("req"))
            if future is not None and not future.done():
                future.set_result(m)  # the shim stores it
            else:
                self.tickets.put(m)  # pushed by the Main Server, or the request already timed out
            return
        if kind == "match_assigned" and self.supervisor is not None:
            for slot in self.supervisor.slots.values():
                if slot.key == str(m.get("key")):
                    slot.match_id = str(m.get("match_id") or "")
            return
        if kind == "ping":
            try:
                await ws.send(json.dumps({"type": "pong", "t": m.get("t")}))
            except ConnectionClosed:
                pass
            return
        if kind in SIGNALS:
            await self.nat.handle(m)
            return
        if kind in ("identity", "welcome"):   # a manager edit, the answer to ours, or the welcome of a repeated hello
            if kind == "welcome":
                self.nat.supported = m.get("nat") is True
            self.identity.accept(m if kind == "identity" else m.get("identity"))
            self._identity_reply.set()
            return
        if order_id is None:
            if kind == "error":
                logger.warning(f"Main Server: {m.get('error')}")
            return
        reply = {"type": "ack", "id": order_id, "ok": True}
        # Orders that change the server set run one at a time in arrival order (a `stop` must not overtake the
        # `start` before it, two `set_servers` must not diff against each other's half-applied list); reads and kicks
        # do not wait behind a slow boot.
        async with (self._order_lock if kind in SERIAL_ORDERS else contextlib.nullcontext()):
            await self._run_order(ws, kind, order_id, m, reply)

    def _humans(self) -> int:
        return sum(int(s.get("players") or 0) for s in self.supervisor.describe())

    @staticmethod
    def _slot_occupied(slot) -> bool:
        return bool(slot.snapshot.occupied or any(t.left is None for t in slot.players.values()))

    @staticmethod
    def _normalize_dlc_restart_mode(raw: Any) -> str:
        mode = str(raw or "when_empty").strip().lower()
        if mode in ("now", "immediate"):
            return "now"
        if mode in ("when_empty", "none"):
            return mode
        return "when_empty"

    async def _execute_dlc_order(self, action: str, bundle_dir: str, restart_raw: Any, op) -> dict:
        """Run a DLC apply/remove, stopping running BLR.exe servers BEFORE swapping when the restart policy allows so
        Windows/Wine does not fail with WinError 5 (open .upk handles). Stopped servers are always started back up in
        `finally` even if the DLC operation raises."""
        mode = self._normalize_dlc_restart_mode(restart_raw)
        if self._dlc_restart_task is not None and not self._dlc_restart_task.done():
            self._dlc_restart_task.cancel()
            await asyncio.gather(self._dlc_restart_task, return_exceptions=True)

        sup = self.supervisor
        slots = list(sup.slots.values()) if sup is not None else []
        occupied = [s for s in slots if self._slot_occupied(s)]
        stop_before = bool(slots) and (mode == "now" or (mode == "when_empty" and not occupied))

        stopped_specs: list[tuple[str, Any]] = []
        restarted_keys: list[str] = []
        try:
            if stop_before and sup is not None:
                logger.info(
                    f"DLC {action} ({bundle_dir}): stopping {len(slots)} server(s) before swap (restart={mode})"
                )
                stop_targets = [
                    (s.key, replace(s.spec, port=s.port) if is_dataclass(s.spec) else s.spec)
                    for s in slots
                ]
                stop_results = await asyncio.gather(
                    *(sup.stop(key, f"DLC {action}: {bundle_dir}") for key, _spec in stop_targets),
                    return_exceptions=True,
                )
                first_stop_err: BaseException | None = None
                for (key, spec), res_item in zip(stop_targets, stop_results):
                    if key not in sup.slots:
                        stopped_specs.append((key, spec))
                    if isinstance(res_item, BaseException) and first_stop_err is None:
                        first_stop_err = res_item
                if first_stop_err is not None:
                    raise first_stop_err

            try:
                res = await asyncio.to_thread(op)
            except OSError as ex:
                if is_fs_lock_error(ex) and slots and not stop_before:
                    if mode == "when_empty" and occupied:
                        raise NodeDlcError(
                            f"Cannot {action} DLC bundle '{bundle_dir}' while game servers have active players "
                            f"({len(occupied)}/{len(slots)} occupied; Windows/Wine locks open DLC files): {ex}. "
                            f"Wait until all servers are empty or retry with Restart policy = 'Restart immediately'."
                        ) from ex
                    raise NodeDlcError(
                        f"Cannot {action} DLC bundle '{bundle_dir}' while {len(slots)} game server(s) are running "
                        f"(Windows/Wine locks open DLC files): {ex}. "
                        f"Retry with Restart policy = 'When server empty' (when empty) or 'Restart immediately'."
                    ) from ex
                raise
        finally:
            if stopped_specs and sup is not None and not getattr(sup, "_stopping", False):
                for key, spec in stopped_specs:
                    active_ports = {s.port for s in sup.slots.values()}
                    spec_port = getattr(spec, "port", 0)
                    if key in sup.slots or (spec_port and spec_port in active_ports):
                        continue
                    try:
                        new_slot = await sup.start(spec, wait=False)
                        restarted_keys.append(getattr(new_slot, "key", key))
                    except Exception as ex:
                        name = getattr(spec, "name", key)
                        logger.error(f"DLC reload: failed to restart {name} ({key}): {ex!r}")

        if stop_before:
            reload_info = {"scheduled": restarted_keys, "deferred": []}
        else:
            reload_info = await self._reload_servers_for_dlc(mode)
        return {**res, "restarted_servers": reload_info["scheduled"], "deferred_servers": reload_info["deferred"]}

    async def _reload_servers_for_dlc(self, mode: str = "when_empty") -> dict[str, list[str]]:
        """Schedule game-server restarts in the background so `dlc_apply` acks immediately instead of blocking across all slots."""
        mode = self._normalize_dlc_restart_mode(mode)
        if self.supervisor is None or mode == "none":
            return {"scheduled": [], "deferred": []}
        immediate: list[str] = []
        deferred: list[str] = []
        for slot in list(self.supervisor.slots.values()):
            if mode == "now" or not self._slot_occupied(slot):
                immediate.append(slot.key)
            else:
                deferred.append(slot.key)
        if immediate or deferred:
            if self._dlc_restart_task is not None and not self._dlc_restart_task.done():
                self._dlc_restart_task.cancel()
            self._dlc_restart_task = asyncio.create_task(self._restart_slots_for_dlc_bg(immediate, deferred, mode))
        return {"scheduled": immediate, "deferred": deferred}

    async def _restart_slots_for_dlc_bg(self, immediate: list[str], deferred: list[str], mode: str = "when_empty") -> None:
        try:
            still_deferred = list(deferred)
            for key in immediate:
                if self.supervisor is None:
                    return
                slot = self.supervisor.slots.get(key)
                if slot is None:
                    continue
                # Re-check occupancy right before restarting each slot: sequential boot across 8 slots takes ~4 min,
                # during which a player may join an earlier-idle server. Never drop an active match unless mode=='now'.
                if mode != "now" and self._slot_occupied(slot):
                    logger.info(f"DLC reload: {key} now occupied, deferring until empty")
                    still_deferred.append(key)
                    continue
                try:
                    logger.info(f"DLC reload: restarting {key}")
                    await self.supervisor.restart(key)
                except Exception as ex:
                    logger.warning(f"DLC restart of {key} failed: {ex}")
            if still_deferred:
                await self._restart_slots_when_empty(still_deferred)
        except asyncio.CancelledError:
            return

    async def _restart_slots_when_empty(self, keys: list[str]) -> None:
        pending = set(keys)
        while pending and self.supervisor is not None:
            await asyncio.sleep(self.EMPTY_POLL)
            for key in list(pending):
                slot = self.supervisor.slots.get(key)
                if slot is None:
                    pending.discard(key)
                    continue
                if not self._slot_occupied(slot):
                    try:
                        await self.supervisor.restart(key)
                    except Exception as ex:
                        logger.warning(f"deferred DLC restart of {key} failed: {ex}")
                    pending.discard(key)

    async def _run_order(self, ws: ClientConnection, kind: str, order_id, m: dict, reply: dict) -> None:
        if kind in {"start_server", "stop_server"}:
            reply |= {"ok": False, "error": "remote instance creation and deletion are disabled; manage slots on the node panel"}
            try:
                await ws.send(json.dumps(reply))
            except ConnectionClosed:
                pass
            return
        if not self.cfg.remote_control_enabled() and kind in REMOTE_ORDERS and not str(kind).startswith("dlc_"):
            reply |= {"ok": False, "error": "Main Server remote control is disabled on this node"}
            try:
                await ws.send(json.dumps(reply))
            except ConnectionClosed:
                pass
            return
        try:
            if kind == "configure_server":
                key = str(m.get("key") or "")
                spec = dict(m.get("spec") or {})
                logger.info(f"order: configure {key} ({spec.get('name', '')})")
                reply |= await self.supervisor.configure_server(key, spec)
            elif kind == "reset_match":
                key = str(m.get("key") or "")
                hard = bool(m.get("hard"))
                logger.info(f"order: reset match on {key} (hard={hard})")
                reply |= await self.supervisor.reset_match(key, hard=hard)
            elif kind == "restart_server":
                logger.info(f"order: restart {m.get('key')}")
                slot = await self.supervisor.restart(str(m.get("key")))
                reply |= {"key": slot.key, "port": slot.port}
            elif kind == "get_config":
                reply |= self.supervisor.get_config()
            elif kind == "set_servers":
                # Remote set_servers may update existing persistent servers, never add or delete instances.
                incoming = list(m.get("servers") or [])
                existing = {s.name: s for s in self.supervisor.cfg.servers}
                by_port = {s.port: s for s in self.supervisor.cfg.servers if s.port}
                if len(incoming) != len(self.supervisor.cfg.servers):
                    raise ValueError("remote control cannot add or remove server instances")
                # Orders are applied sequentially. Reject an invalid preset before editing any slot.
                for item in incoming:
                    if "bot_difficulty" in item:
                        validate_bot_difficulty(item["bot_difficulty"])
                updated, restarted = [], []
                for item in incoming:
                    port = int(item.get("port") or 0)
                    name = str(item.get("name") or "")
                    slot = next((sl for sl in self.supervisor.slots.values()
                                 if (port and sl.port == port) or sl.spec.name == name), None)
                    if slot is None and (name not in existing and port not in by_port):
                        raise ValueError("remote control cannot add or remove server instances")
                    if slot is not None:
                        res = await self.supervisor.configure_server(slot.key, item)
                        if res.get("restarted"):
                            restarted.append(res["server"]["name"])
                        elif res.get("updated"):
                            updated.append(res["server"]["name"])
                reply |= {"servers": [asdict(s) for s in self.supervisor.cfg.servers],
                          "started": [], "restarted": restarted, "updated": updated}
            elif kind == "get_bots":
                reply |= self.supervisor.get_bots()
            elif kind == "set_bots":
                logger.info(f"order: settings of the {m.get('bot')} depot bot: {m.get('values')}")
                reply |= self.supervisor.set_bots(str(m.get("bot") or ""), dict(m.get("values") or {}))
            elif kind == "tail_log":
                reply["lines"] = self.supervisor.tail_log(int(m.get("lines") or 200))
            elif kind == "dlc_status":
                reply["dlc"] = await asyncio.to_thread(self.dlc.scan)
            elif kind == "dlc_chunk":
                import base64
                data = base64.b64decode(str(m.get("data_b64") or ""), validate=True)
                reply |= await asyncio.to_thread(
                    self.dlc.stage_chunk,
                    str(m.get("bundle_dir") or ""),
                    int(m.get("offset") or 0),
                    int(m.get("total") or 0),
                    data,
                )
            elif kind == "dlc_apply":
                import base64
                dlc_id = str(m.get("dlc_id") or "")
                bundle_dir = str(m.get("bundle_dir") or "")
                sha256 = str(m.get("sha256") or "")
                manifest = m.get("manifest") if isinstance(m.get("manifest"), dict) else None
                if m.get("pack_staged"):
                    staged = self.dlc.staged_pack_path(bundle_dir)
                    await asyncio.to_thread(self.dlc.validate_pack_file, bundle_dir, staged, sha256)
                    apply = lambda: self.dlc.apply_file(dlc_id, bundle_dir, staged, sha256, manifest)
                else:
                    pack_raw = base64.b64decode(str(m.get("pack_b64") or ""), validate=True)
                    validate_pack = getattr(self.dlc, "validate_pack", None)
                    if callable(validate_pack):
                        await asyncio.to_thread(validate_pack, bundle_dir, pack_raw, sha256)
                    apply = lambda: self.dlc.apply(dlc_id, bundle_dir, pack_raw, sha256, manifest)
                reply |= await self._execute_dlc_order("apply", bundle_dir, m.get("restart"), apply)
            elif kind == "dlc_remove":
                bundle_dir = str(m.get("bundle_dir") or "")
                validate_dir = getattr(self.dlc, "validate_bundle_dir", None)
                if callable(validate_dir):
                    await asyncio.to_thread(validate_dir, bundle_dir)
                reply |= await self._execute_dlc_order(
                    "remove",
                    bundle_dir,
                    m.get("restart"),
                    lambda: self.dlc.remove(bundle_dir),
                )
            elif kind == "turn_grant":
                turn = getattr(self, "turn", None)
                if turn is None:
                    raise RuntimeError("this node is not running a TURN server")
                await turn.add_credentials(
                    str(m.get("username") or ""),
                    str(m.get("password") or ""),
                    int(m.get("quota") or 1),
                    int(m.get("lifetime_ms") or 0),
                    user_id=m.get("user_id") or "",
                )
                reply["ok"] = True
            elif kind == "kick":
                logger.info(f"order: kick player {m.get('player_id')} / user {m.get('user_id')} from "
                            f"{m.get('key')}: {m.get('reason', '')}")
                reply["ok"] = await self.supervisor.kick(str(m.get("key")), str(m.get("reason", "")),
                                                         int(m.get("player_id") or 0), int(m.get("user_id") or 0))
            else:
                reply |= {"ok": False, "error": f"unknown order {kind}"}
        except Exception as ex:
            reply |= {"ok": False, "error": str(ex) or type(ex).__name__}
        if not reply["ok"] and "error" not in reply:
            reply["error"] = f"{kind} failed"
        try:
            await ws.send(json.dumps(reply))
        except ConnectionClosed:
            pass
