"""Asyncio HTTP panel on the node loop. Serves `panel/dist` and `/api/*`. No FastAPI.

Port 5176 stays on localhost / LAN: do not forward it to the public internet.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import mimetypes
import time
from pathlib import Path

from .. import config as config_mod
from .. import log
from ..config import DEFAULT_MAIN
from ..custom_maps import listed
from ..release import RELEASE
from .auth import COOKIE, SESSION_IDLE, PanelStore, password_problem

logger = log.get("Panel")

DIST = Path(__file__).resolve().parent / "dist"
JSON_LIMIT = 1024 * 1024
_STATUS = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 409: "Conflict",
           413: "Payload Too Large", 423: "Locked", 500: "Internal Server Error", 503: "Service Unavailable"}


class HttpError(Exception):
    def __init__(self, status: int, detail: str):
        self.status = status
        self.detail = detail


def _cookie(header: str) -> str:
    for part in (header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE:
            return value
    return ""


def _set_cookie(token: str, clear: bool = False) -> str:
    if clear:
        return f"{COOKIE}=; HttpOnly; Path=/; SameSite=Lax; Max-Age=0"
    return f"{COOKIE}={token}; HttpOnly; Path=/; SameSite=Lax; Max-Age={SESSION_IDLE}"


class Panel:
    def __init__(self, cfg, supervisor, link, updates=None):
        self.cfg = cfg
        self.supervisor = supervisor
        self.link = link
        self.store = PanelStore(Path(cfg.data_dir) / "panel.json")
        self._server = None
        self._tasks: set[asyncio.Task] = set()
        self._onboard = {"state": "idle", "code": "", "error": ""}
        self._onboard_task: asyncio.Task | None = None

    async def start(self) -> bool:
        code = self.store.ensure_setup_code()
        host, port = self.cfg.panel_host, self.cfg.panel_port
        try:
            self._server = await asyncio.start_server(self._client, host, port)
        except OSError as ex:
            logger.warning(f"panel port {port} is not available ({ex}); the page is not served")
            return False
        bound = self._server.sockets[0].getsockname()[1]
        logger.info(f"panel listening on http://{host}:{bound}")
        if code and self.store.setup_code_chosen():
            logger.info("panel waits for its owner; the installer has the setup code")
        elif code:
            logger.info(f"panel setup code: {code}  (open the page and enter it once; it is not a game password)")
        elif not DIST.is_dir():
            logger.warning(f"panel has no UI build at {DIST}; /api works, the page does not")
        return True

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        extra = {}
        try:
            req = await self._read(reader)
            if req is None:
                return
            status, extra, body, ctype = await self._dispatch(req)
        except HttpError as ex:
            status, body, ctype = ex.status, json.dumps({"detail": ex.detail}).encode(), "application/json"
        except Exception:
            logger.exception("panel request failed")
            status, body, ctype = 500, b'{"detail":"internal error"}', "application/json"
        try:
            head = [f"HTTP/1.1 {status} {_STATUS.get(status, 'Error')}", f"Content-Type: {ctype}",
                    f"Content-Length: {len(body)}", "Connection: close", "Cache-Control: no-store"]
            if extra.get("set_cookie"):
                head.append("Set-Cookie: " + extra["set_cookie"])
            writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + body)
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _read(self, reader: asyncio.StreamReader) -> dict | None:
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError):
            return None
        except asyncio.LimitOverrunError:
            raise HttpError(400, "request headers are too large")
        text = raw.decode("iso-8859-1", "replace")
        lines = text.split("\r\n")
        try:
            method, target, _ = lines[0].split(" ", 2)
        except ValueError:
            raise HttpError(400, "bad request")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        path, _, query = target.partition("?")
        length = int(headers.get("content-length") or 0)
        if length < 0 or length > JSON_LIMIT:
            raise HttpError(413, "the body is too large")
        try:
            body = await reader.readexactly(length) if length else b""
        except asyncio.IncompleteReadError:
            return None
        return {"method": method.upper(), "path": path, "query": query, "headers": headers, "body": body,
                "token": _cookie(headers.get("cookie", ""))}

    async def _dispatch(self, req: dict):
        method, path = req["method"], req["path"]
        if path.startswith("/api/"):
            return await self._api(req)
        if method != "GET":
            raise HttpError(404, "not found")
        return self._static(path)

    def _static(self, path: str):
        rel = path.lstrip("/") or "index.html"
        if ".." in rel.split("/"):
            raise HttpError(404, "not found")
        file = (DIST / rel).resolve()
        if not _inside(file, DIST) or not file.is_file():
            file = DIST / "index.html"
            if not file.is_file():
                body = b"The node panel has no UI build yet."
                return 200, {}, body, "text/plain; charset=utf-8"
        ctype = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        return 200, {}, file.read_bytes(), ctype

    async def _api(self, req: dict):
        method, path = req["method"], req["path"]
        public = method == "GET" and path in ("/api/auth/status", "/api/health")
        if not public:
            if path.startswith("/api/setup/") or path == "/api/auth/login":
                pass
            else:
                user = self.store.user_for(req["token"])
                if not user:
                    raise HttpError(401, "Sign in")
                req["user"] = user
        if path == "/api/auth/status" and method == "GET":
            return self._ok(self._status(req), req)
        if path == "/api/health" and method == "GET":
            return self._ok(self._health())
        if path == "/api/setup/verify" and method == "POST":
            return self._ok(self._setup_verify(req))
        if path == "/api/setup/owner" and method == "POST":
            token = self._setup_owner(req)
            return self._ok(self._status(req, token), set_cookie=token)
        if path == "/api/auth/login" and method == "POST":
            token = self._login(req)
            return self._ok(self._status(req, token), set_cookie=token)
        if path == "/api/auth/logout" and method == "POST":
            self.store.logout(req["token"])
            return self._ok({"ok": True}, set_cookie="")
        if path == "/api/auth/password" and method == "POST":
            token = self._change_password(req)
            return self._ok({"ok": True}, set_cookie=token)
        if path == "/api/status" and method == "GET":
            return self._ok(self._dashboard())
        if path == "/api/servers" and method == "GET":
            return self._ok(self._servers())
        if path == "/api/rotation" and method == "GET":
            return self._ok(self._rotation())
        if path == "/api/rotation" and method == "PUT":
            return self._ok(await self._set_rotation(req))
        if path == "/api/catalog" and method == "GET":
            return self._ok(await self._catalog())
        if path == "/api/settings" and method == "GET":
            return self._ok(self._settings())
        if path == "/api/settings" and method == "PUT":
            return self._ok(await self._save_settings(req))
        if path == "/api/onboarding" and method == "GET":
            return self._ok(self._onboarding())
        if path == "/api/onboarding/request" and method == "POST":
            return self._ok(self._onboarding_request(req))
        if path == "/api/onboarding/register" and method == "POST":
            return self._ok(await self._onboarding_register(req))
        if path.startswith("/api/servers/") and method == "DELETE":
            key = path[len("/api/servers/"):].strip("/")
            return self._ok(await self._delete_server(key))
        if path.startswith("/api/servers/") and method == "POST":
            key, _, action = path[len("/api/servers/"):].partition("/")
            return self._ok(await self._server_action(key, action, req))
        if path == "/api/dlc" and method == "GET":
            return self._ok(await asyncio.to_thread(self._dlc_view))
        if path == "/api/dlc/rescan" and method == "POST":
            return self._ok(await self._dlc_rescan())
        if path == "/api/dlc/reload" and method == "POST":
            return self._ok(await self._dlc_reload(req))
        raise HttpError(404, "not found")

    def _json(self, req: dict) -> dict:
        if not req["body"]:
            return {}
        try:
            data = json.loads(req["body"].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HttpError(400, "invalid JSON")
        if not isinstance(data, dict):
            raise HttpError(400, "expected an object")
        return data

    def _status(self, req: dict, token: str | None = None) -> dict:
        name = None
        if token:
            name = self.store.user_for(token)
        elif req.get("user"):
            name = req["user"]
        else:
            name = self.store.user_for(req.get("token") or "")
        return {"setup_complete": self.store.setup_complete(),
                "user": {"username": name, "role": "owner"} if name else None,
                "version": RELEASE}

    def _health(self) -> dict:
        """For the launcher, without signing in: only what the in-game server browser shows about this node anyway."""
        servers = self.supervisor.describe() if self.supervisor is not None else []
        return {"version": RELEASE, "name": self.cfg.name, "setup_complete": self.store.setup_complete(),
                "onboarded": bool(getattr(self.link, "onboarded", False)),
                "connected": getattr(self.link, "_ws", None) is not None,
                "servers_running": sum(1 for s in servers if s.get("state") == "running"),
                "servers_total": len(servers),
                "players_online": sum(int(s.get("players") or 0) for s in servers),
                "nat": self._nat()}

    def _nat(self) -> dict:
        nat = getattr(self.link, "nat", None)
        return nat.describe() if nat is not None else {"enabled": False, "supported": False, "error": "", "players": 0}

    def _setup_verify(self, req: dict) -> dict:
        if self.store.setup_complete():
            raise HttpError(400, "An owner already exists")
        if not self.store.code_ok(self._json(req).get("code", "")):
            raise HttpError(400, "That setup code is not right")
        return {"ok": True}

    def _setup_owner(self, req: dict) -> str:
        body = self._json(req)
        try:
            return self.store.create_owner(body.get("code", ""), body.get("username", ""), body.get("password", ""))
        except ValueError as ex:
            raise HttpError(400, str(ex))

    def _login(self, req: dict) -> str:
        if not self.store.setup_complete():
            raise HttpError(423, "Set up the panel first")
        body = self._json(req)
        problem = password_problem(body.get("password", ""))
        if problem:
            raise HttpError(400, problem)
        token = self.store.login(body.get("username", ""), body.get("password", ""))
        if not token:
            raise HttpError(401, "Wrong username or password")
        return token

    def _ok(self, data, req: dict | None = None, set_cookie: str | None = None):
        extra = {}
        if set_cookie is not None:
            extra["set_cookie"] = _set_cookie(set_cookie, clear=set_cookie == "")
        elif req and req.get("user") and req.get("token"):
            extra["set_cookie"] = _set_cookie(req["token"])
        return 200, extra, json.dumps(data).encode(), "application/json"

    def _change_password(self, req: dict) -> str:
        body = self._json(req)
        try:
            return self.store.change_password(str(body.get("current_password") or ""),
                                              str(body.get("new_password") or ""))
        except ValueError as ex:
            raise HttpError(400, str(ex)) from ex

    def _dashboard(self) -> dict:
        servers = self.supervisor.describe() if self.supervisor is not None else []
        uptime = int(time.time() - self.supervisor.started) if self.supervisor is not None else 0
        tier = str(getattr(self.cfg, "tier", "community") or "community")
        return {"name": self.cfg.name, "region": self.cfg.region or "",
                "public_host": self.cfg.public_host or "", "release": RELEASE,
                "tier": tier, "tag": "[OFFICIAL]" if tier == "official" else "[COMMUNITY]",
                "main_server": getattr(self.link, "_ws", None) is not None,
                "remote_control": self.cfg.remote_control_enabled(),
                "servers_running": sum(1 for s in servers if s.get("state") == "running"),
                "servers_total": len(servers), "max_servers": self.cfg.max_servers,
                "port_range": list(self.cfg.port_range), "boot_concurrency": self.cfg.boot_concurrency,
                "data_source": self.cfg.data_source, "uptime": uptime,
                "rss": sum(int(s.get("rss") or 0) for s in servers),
                "cpu_seconds": round(sum(float(s.get("cpu_seconds") or 0.0) for s in servers), 1),
                "crashes": sum(int(s.get("crashes") or 0) for s in servers),
                "players_online": sum(int(s.get("players") or 0) for s in servers),
                "dlc": self.link.dlc.scan() if getattr(self.link, "dlc", None) else {}}

    def _servers(self) -> dict:
        if self.supervisor is None:
            return {"servers": [], "log": "", "max_servers": self.cfg.max_servers,
                    "port_range": list(self.cfg.port_range), "tier": getattr(self.cfg, "tier", "community")}
        lines = self.supervisor.tail_log(200)
        return {"servers": self.supervisor.describe(), "log": "\n".join(lines),
                "max_servers": self.cfg.max_servers, "port_range": list(self.cfg.port_range),
                "tier": getattr(self.cfg, "tier", "community")}

    def _rotation(self) -> dict:
        if self.supervisor is None:
            raise HttpError(503, "node is not running servers")
        from dataclasses import asdict
        return {"servers": [asdict(s) for s in self.supervisor.cfg.servers],
                "max_servers": self.cfg.max_servers}

    async def _catalog(self) -> dict:
        from ..catalog import catalog_payload
        library = getattr(self.link, "maps", None)
        if library is not None:      # a map pack copied in a moment ago shows up when the editor opens
            await asyncio.to_thread(library.rescan)
        return {**catalog_payload(), "problems": list(library.problems) if library is not None else []}

    def _turn_status(self) -> dict:
        turn = getattr(self.link, "turn", None)
        if turn is not None and hasattr(turn, "describe"):
            return turn.describe()
        return {"enabled": bool(self.cfg.turn_enabled), "running": False,
                "port": int(self.cfg.turn_port), "relay_begin": self.cfg.turn_relay_begin,
                "relay_end": self.cfg.turn_relay_end, "public_host": self.cfg.public_host or "",
                "error": ""}

    async def _apply_turn(self, enabled: bool) -> None:
        config_mod.save_turn(self.cfg, enabled)
        turn = getattr(self.link, "turn", None)
        if turn is None:
            return
        if enabled:
            await turn.start()
        else:
            await turn.stop()
        advertise = getattr(self.link, "advertise_turn", None)
        if advertise is not None:
            await advertise()

    def _settings(self) -> dict:
        enabled = self.cfg.remote_control_enabled()
        low, high = self.cfg.port_range
        return {"name": self.cfg.name, "region": self.cfg.region or "",
                "public_host": self.cfg.public_host or "",
                "main_server": self.cfg.main_server or DEFAULT_MAIN,
                "identity_error": getattr(getattr(self.link, "identity", None), "error", ""),
                "max_servers": self.cfg.max_servers,
                "boot_concurrency": self.cfg.boot_concurrency,
                "port_start": low, "port_end": high,
                "tier": getattr(self.cfg, "tier", "community"),
                "remote_control": enabled,
                "disable_remote_control": not enabled,
                "turn": self._turn_status(),
                "nat": self._nat()}

    async def _save_settings(self, req: dict) -> dict:
        body = self._json(req)
        try:
            port_range = None
            if "port_start" in body or "port_end" in body:
                low = int(body.get("port_start", self.cfg.port_range[0]))
                high = int(body.get("port_end", self.cfg.port_range[1]))
                port_range = (low, high)
            elif isinstance(body.get("port_range"), list) and len(body["port_range"]) == 2:
                port_range = (int(body["port_range"][0]), int(body["port_range"][1]))
            before = {k: getattr(self.cfg, k) for k in ("name", "region", "public_host")}
            config_mod.save_node_settings(
                self.cfg,
                name=str(body["name"]) if "name" in body else None,
                region=str(body["region"]) if "region" in body else None,
                public_host=str(body["public_host"]) if "public_host" in body else None,
                max_servers=int(body["max_servers"]) if "max_servers" in body else None,
                boot_concurrency=int(body["boot_concurrency"]) if "boot_concurrency" in body else None,
                port_range=port_range,
            )
            if "main_server" in body:
                new_main = config_mod.normalize_main(str(body["main_server"]))
                if new_main != self.cfg.main_server:
                    config_mod.save_main_url(self.cfg, new_main)
                    ws_cur = getattr(self.link, "_ws", None)
                    if ws_cur is not None:
                        with contextlib.suppress(Exception):
                            await ws_cur.close()
            edited = [k for k in ("name", "region", "public_host") if k in body and getattr(self.cfg, k) != before[k]]
            if edited and hasattr(self.link, "send_identity"):
                await self.link.send_identity(*edited)
            if self.supervisor is not None and "boot_concurrency" in body:
                self.supervisor.update_boot_concurrency(self.cfg.boot_concurrency)
        except (TypeError, ValueError) as ex:
            raise HttpError(400, str(ex)) from ex
        if "remote_control" in body:
            config_mod.save_remote_control_enabled(self.cfg, bool(body.get("remote_control")))
        elif "disable_remote_control" in body:
            config_mod.save_remote_control(self.cfg, bool(body.get("disable_remote_control")))
        if isinstance(body.get("nat_enabled"), bool) and getattr(self.link, "nat", None):
            try:
                await self.link.set_nat(body["nat_enabled"])
            except ValueError as ex:
                raise HttpError(400, str(ex)) from ex
        if "turn_enabled" in body:
            await self._apply_turn(bool(body.get("turn_enabled")))
        ws = getattr(self.link, "_ws", None)
        if ws is not None and self.supervisor is not None:
            with contextlib.suppress(Exception):
                await ws.send(json.dumps({"type": "heartbeat", "servers": listed(self.supervisor.describe()),
                                          "node": {**self.supervisor.node_stats(),
                                                   "outbox": self.link.outbox.stats(),
                                                   "dlc": self.link.dlc.scan(),
                                                   "remote_control": self.cfg.remote_control_enabled()}}))
        return self._settings()

    def _onboarding(self) -> dict:
        from ..identity import code_for, ensure
        public, _private = ensure(self.cfg.data_dir)
        saved = (self.cfg.main_server or DEFAULT_MAIN).rstrip("/")
        connected = getattr(self.link, "_ws", None) is not None
        onboarded = bool(getattr(self.link, "onboarded", False)) or self._onboard.get("state") == "approved"
        locked_fn = getattr(self.link, "onboarding_locked", None)
        down_fn = getattr(self.link, "down_seconds", None)
        locked = bool(locked_fn()) if onboarded and locked_fn else onboarded
        now = time.time()
        state = self._onboard.get("state") or "idle"
        error = self._onboard.get("error") or getattr(self.link, "onboard_error", "") or ""
        expires_at = float(self._onboard.get("expires_at") or getattr(self.link, "onboard_expires_at", 0.0) or 0.0)
        if connected:
            state, error, expires_at = "approved", "", 0.0
        elif state == "idle":
            link_state = getattr(self.link, "onboard_state", "idle")
            if link_state == "waiting" and expires_at > now:
                state = "waiting"
            elif onboarded:
                state = "approved"
        expires_in = max(0, int(expires_at - now)) if state == "waiting" and expires_at > now else 0
        if state == "waiting" and expires_at > 0 and expires_in == 0 and (self._onboard_task is None or self._onboard_task.done()):
            state = "idle"
        return {"default_main": DEFAULT_MAIN, "main": saved, "code": code_for(public),
                "state": state, "error": error, "expires_in": expires_in,
                "name": self.cfg.name, "public_host": self.cfg.public_host or "",
                "connected": connected, "onboarded": onboarded, "locked": locked,
                "down_seconds": int(down_fn()) if down_fn else 0}

    def _onboarding_request(self, req: dict) -> dict:
        if self._onboard_task is not None and not self._onboard_task.done():
            raise HttpError(409, "An onboarding request is already waiting")
        if self._onboarding().get("locked"):
            raise HttpError(409, "This node is already onboarded")
        target = (self.cfg.main_server or DEFAULT_MAIN).strip() or DEFAULT_MAIN
        self._onboard.update(state="waiting", error="", expires_at=time.time() + 172_800)
        self._onboard_task = asyncio.create_task(self._join(target))
        return self._onboarding()

    async def _join(self, url: str) -> None:
        from ..link import request_auth
        try:
            res = await request_auth(
                url, self.cfg.name, self.cfg.public_host, self.cfg.region, self.cfg.data_dir,
                wait=True, keep_waiting_on_close=True,
            )
        except asyncio.CancelledError:
            self._onboard.update(state="idle", error="", expires_at=0.0)
            raise
        except Exception as ex:
            self._onboard.update(state="error", error=str(ex) or type(ex).__name__, expires_at=0.0)
            return
        if res.get("state") == "waiting":
            ttl = int(res.get("expires_in") or 172_800)
            exp = time.time() + ttl
            self._onboard.update(state="waiting", error="", expires_at=exp)
            if hasattr(self.link, "onboard_state"):
                self.link.onboard_state = "waiting"
                self.link.onboard_expires_at = exp
            return
        config_mod.save_main_url(self.cfg, url)
        mark = getattr(self.link, "mark_onboarded", None)
        if mark:
            mark()
        ws = getattr(self.link, "_ws", None)
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        elif getattr(self.link, "note_down", None):
            self.link.note_down(reset=True)
            await self.link.force_reconnect()     # the next try can be 30 seconds away
        self._onboard.update(state="approved", error="", expires_at=0.0)

    async def _onboarding_register(self, req: dict) -> dict:
        raise HttpError(400, "this node pairs with its key; there is no token to paste")

    async def _set_rotation(self, req: dict) -> dict:
        if self.supervisor is None:
            raise HttpError(503, "node is not running servers")
        data = self._json(req)
        servers = data.get("servers")
        if not isinstance(servers, list):
            raise HttpError(400, "servers must be a list")
        if data.get("existing_only"):
            # A sparse preset save is not a request to recreate, remove, or reorder slots.
            names = [s.name for s in self.supervisor.cfg.servers]
            live = {s.spec.name for s in self.supervisor.slots.values() if s.spec.persistent and not s.stopping}
            if (not all(isinstance(row, dict) for row in servers)
                    or [row.get("name") for row in servers] != names
                    or set(names) != live
                    or not any("bot_difficulty" in row for row in servers)):
                raise HttpError(409, "The server list changed. Reopen the editor and try again.")
        try:
            return await self.supervisor.set_servers(servers)
        except ValueError as ex:
            raise HttpError(400, str(ex)) from ex

    async def _delete_server(self, key: str) -> dict:
        if self.supervisor is None:
            raise HttpError(503, "The supervisor is not running")
        slot = self.supervisor.slots.get(key)
        if slot is None:
            raise HttpError(404, "no such server")
        await self.supervisor.stop(key, "deleted from the panel", forget=True)
        return {"ok": True}

    async def _server_action(self, key: str, action: str, req: dict | None = None) -> dict:
        if self.supervisor is None:
            raise HttpError(503, "The supervisor is not running")
        key = key.strip("/")
        if not any(s.get("key") == key for s in self.supervisor.describe()):
            raise HttpError(404, "no such server")
        if action == "stop":
            self._spawn(self._stop(key))
            return {"ok": True, "state": "stopping"}
        if action == "restart":
            self._spawn(self._restart(key))
            return {"ok": True, "state": "restarting"}
        if action == "reset-match":
            body = self._json(req) if req else {}
            try:
                res = await self.supervisor.reset_match(key, hard=bool(body.get("hard")))
            except ValueError as ex:
                raise HttpError(400, str(ex)) from ex
            return {"ok": True, **res}
        if action == "kick":
            body = self._json(req) if req else {}
            player_id = int(body.get("player_id") or 0)
            user_id = int(body.get("user_id") or 0)
            reason = str(body.get("reason") or "Kicked by node owner")
            if not player_id and not user_id:
                raise HttpError(400, "player_id or user_id is required")
            ok = await self.supervisor.kick(key, reason, player_id=player_id, user_id=user_id)
            if not ok:
                raise HttpError(404, "player is no longer on this server")
            return {"ok": True}
        raise HttpError(404, "not found")

    async def _stop(self, key: str) -> None:
        try:
            await self.supervisor.stop(key, "stopped from the panel")
        except Exception:
            logger.exception(f"panel stop {key}")

    async def _restart(self, key: str) -> None:
        try:
            await self.supervisor.restart(key)
        except Exception:
            logger.exception(f"panel restart {key}")

    def _dlc_store(self):
        from ..dlc import DlcStore
        store = getattr(self.link, "dlc", None)
        if store is None or store.live_root is None:
            store = DlcStore.from_config(self.cfg)
            if self.link is not None:
                self.link.dlc = store
        return store

    @staticmethod
    def _dlc_logical_names(bundles: dict) -> list[str]:
        """Logical UE3 package names that must appear in MasterMap (strip `_SF`, skip GuidCache)."""
        names: list[str] = []
        seen: set[str] = set()
        for bundle in bundles.values():
            if not isinstance(bundle, dict):
                continue
            for stem in (bundle.get("packages") or {}):
                logical = stem[:-3] if stem.endswith("_SF") else stem
                if logical.startswith("GuidCache_") or logical in seen:
                    continue
                seen.add(logical)
                names.append(logical)
        return names

    def _dlc_view(self) -> dict:
        store = self._dlc_store()
        scanned = store.scan(detailed=True)
        bundles = scanned.get("bundles") or {}
        latest_installed = max(
            (float(b.get("installed_at") or 0.0) for b in bundles.values() if isinstance(b, dict)),
            default=0.0,
        )
        required = self._dlc_logical_names(bundles)
        slots_view: list[dict] = []
        if self.supervisor is not None:
            for slot in self.supervisor.slots.values():
                online = sum(1 for t in slot.players.values() if t.left is None)
                booted = float(slot.booted or 0.0)
                boot_ok = bool(slot.state == "running" and (not bundles or booted >= latest_installed))
                mastermap: dict = {}
                missing: list[str] = []
                mastermap_ok = True
                if slot.state == "running" and getattr(slot, "game", None) is not None and required:
                    try:
                        mastermap = slot.game.mounted_dlc_packages() or {}
                    except Exception:
                        mastermap = {}
                    missing = [name for name in required if name not in mastermap]
                    mastermap_ok = not missing
                elif slot.state == "running" and required and getattr(slot, "game", None) is None:
                    mastermap_ok = False
                    missing = list(required)
                mounted = bool(boot_ok and mastermap_ok)
                mount_reason = ""
                if slot.state == "running" and bundles:
                    if not boot_ok:
                        mount_reason = "Restart needed (booted before latest DLC install)"
                    elif missing:
                        mount_reason = f"Not in MasterMap: {', '.join(missing)}"
                slots_view.append({
                    "key": slot.key,
                    "name": slot.spec.name,
                    "port": slot.port,
                    "state": slot.state,
                    "map": slot.snapshot.level or slot.pending_map or slot.spec.map,
                    "mode": slot.spec.mode,
                    "players": online,
                    "bots": slot.snapshot.bots,
                    "booted": round(booted, 3) if booted else 0.0,
                    "mounted": mounted,
                    "boot_ok": boot_ok,
                    "mastermap_ok": mastermap_ok,
                    "mastermap_missing": missing,
                    "mastermap": {
                        name: mastermap[name]
                        for name in required
                        if name in mastermap
                    },
                    "mount_reason": mount_reason,
                })
        return {
            **scanned,
            "blr_exe": str(getattr(self.cfg, "blr_exe", "") or ""),
            "latest_installed_at": latest_installed,
            "required_packages": required,
            "connected_to_main": getattr(self.link, "_ws", None) is not None,
            "remote_control": self.cfg.remote_control_enabled(),
            "servers": slots_view,
        }

    async def _dlc_rescan(self) -> dict:
        store = self._dlc_store()
        library = getattr(self.link, "maps", None)
        if library is not None:
            await library.refresh()
        compact = await asyncio.to_thread(store.scan, False)
        ws = getattr(self.link, "_ws", None)
        if ws is not None and self.supervisor is not None:
            with contextlib.suppress(Exception):
                await ws.send(json.dumps({
                    "type": "heartbeat",
                    "servers": listed(self.supervisor.describe()),
                    "node": {
                        **self.supervisor.node_stats(),
                        "outbox": self.link.outbox.stats(),
                        "dlc": compact,
                        "remote_control": self.cfg.remote_control_enabled(),
                    },
                }))
        return await asyncio.to_thread(self._dlc_view)

    async def _dlc_reload(self, req: dict) -> dict:
        body = self._json(req)
        mode = str(body.get("mode") or "when_empty")
        if mode not in ("when_empty", "now"):
            raise HttpError(400, "mode must be 'when_empty' or 'now'")
        restarted: list[str] = []
        deferred: list[str] = []
        if self.link is not None and hasattr(self.link, "_reload_servers_for_dlc"):
            info = await self.link._reload_servers_for_dlc(mode)
            restarted = list(info.get("scheduled") or [])
            deferred = list(info.get("deferred") or [])
        elif self.supervisor is not None:
            for slot in list(self.supervisor.slots.values()):
                online = sum(1 for t in slot.players.values() if t.left is None)
                if mode == "now" or online == 0:
                    self._spawn(self._restart(slot.key))
                    restarted.append(slot.key)
                else:
                    deferred.append(slot.key)
        view = await asyncio.to_thread(self._dlc_view)
        return {"ok": True, "mode": mode, "restarted": restarted, "deferred": deferred, "dlc": view}


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root.resolve())
        return True
    except ValueError:
        return False
