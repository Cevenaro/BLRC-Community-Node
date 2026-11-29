"""config.toml for a node."""
from __future__ import annotations

import json
import os
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

# Longest host the client's region table has room for (see game/engine.py REGION_HOSTS); kept here so loading a
# config does not import the Windows-only game package.
MAX_LOGIN_HOST = 25
# Default Main Server WebSocket API.
DEFAULT_MAIN = "ws://127.0.0.1:9010/node"


@dataclass
class ServerSpec:
    """A game server to run: from [[servers]] (persistent) or a start_server order.

    `maps` and `modes` are the rotation. `map` and `mode` are the entry that is loaded now.
    Repeat walks the list and starts again; without it the server stays on the last entry.
    """
    name: str = "BLR Server"
    map: str = "HeloDeck"
    mode: str = "TDM"
    maps: list = field(default_factory=list)
    modes: list = field(default_factory=list)
    repeat_maps: bool = True
    repeat_modes: bool = True
    map_index: int = 0
    mode_index: int = 0
    max_players: int = 16
    bots: int = 0
    goal_score: int = 0  # 0: game mode default
    time_limit: int = 0  # minutes, 0: game mode default
    min_level: int = 0
    max_level: int = 0
    password: str = ""
    port: int = 0  # 0: first free port in port_range
    persistent: bool = False
    # Empty: the node list is the rotation (NextMapIndex / NextGameClass). A name such as "TDM" is
    # `?Playlist=` and the game's own cycle chooses the maps. 0 leaves FoxIntermission's minimum (2 humans).
    playlist: str = ""
    min_players: int = 0

    @staticmethod
    def _names(value) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            value = value.split(",")
        return [str(item).strip() for item in value if str(item).strip()]

    @classmethod
    def from_dict(cls, raw: dict, persistent: bool = False) -> "ServerSpec":
        known = {f.name for f in fields(cls)}
        values = {}
        for key, value in raw.items():
            if key not in known or key in ("maps", "modes", "persistent"):
                continue
            sample = getattr(cls, key)
            if isinstance(sample, bool):
                values[key] = bool(value)
            elif isinstance(sample, int):
                values[key] = int(value or 0)
            else:
                values[key] = str(value)
        spec = cls(**values)
        spec.maps = cls._names(raw.get("maps")) or [spec.map]
        spec.modes = cls._names(raw.get("modes")) or [spec.mode]
        spec.repeat_maps = bool(raw.get("repeat_maps", True))
        spec.repeat_modes = bool(raw.get("repeat_modes", True))
        spec.map_index = int(raw.get("map_index", 0) or 0) % len(spec.maps)
        spec.mode_index = int(raw.get("mode_index", 0) or 0) % len(spec.modes)
        spec.map = spec.maps[spec.map_index]
        spec.mode = spec.modes[spec.mode_index]
        spec.persistent = persistent or spec.persistent
        return spec

    def _step_pair(self, mi: int, gi: int) -> tuple[int, int]:
        maps = self.maps or [self.map]
        modes = self.modes or [self.mode]
        def step(index: int, items: list[str], repeat: bool) -> int:
            if len(items) <= 1:
                return 0
            nxt = index + 1
            if nxt >= len(items):
                return 0 if repeat else index
            return nxt
        return step(mi, maps, self.repeat_maps), step(gi, modes, self.repeat_modes)

    def _next_valid_indices(self, start_mi: int, start_gi: int, steps: int) -> tuple[int, int]:
        from .catalog import compatible_maps_for_mode, is_compatible
        maps = self.maps or [self.map]
        modes = self.modes or [self.mode]
        mi = start_mi % len(maps)
        gi = start_gi % len(modes)
        max_tries = max(len(maps) * len(modes), 1)
        for _ in range(max(0, steps)):
            mi, gi = self._step_pair(mi, gi)
            # Self-healing guard for legacy hand-edited configs: skip incompatible (map, mode) combinations if a valid one exists in the list.
            for _ in range(max_tries):
                if is_compatible(maps[mi], modes[gi]):
                    break
                n_mi, n_gi = self._step_pair(mi, gi)
                if (n_mi, n_gi) == (mi, gi):
                    break
                mi, gi = n_mi, n_gi
        return mi, gi

    def heal_compatibility(self) -> list[str]:
        """Sanitizes legacy startup specs from config.toml / servers.json so boot never fails on an incompatible pair."""
        from .catalog import compatible_maps_for_mode, find_map, find_mode, is_compatible
        notes: list[str] = []
        if not self.maps:
            self.maps = [self.map]
        if not self.modes:
            self.modes = [self.mode]
        if (self.playlist or "").strip():
            m0, g0 = find_map(self.map), find_mode(self.mode)
            if m0 and g0 and not is_compatible(m0.package, g0.abbreviation):
                compat = compatible_maps_for_mode(g0.abbreviation)
                if compat:
                    notes.append(f"coerced initial map {self.map!r} -> {compat[0].package!r} for mode {g0.abbreviation}")
                    self.map = compat[0].package
                    self.maps[0] = self.map
            return notes
        if len(self.modes) == 1:
            g0 = find_mode(self.modes[0])
            if g0 is not None:
                kept = [m for m in self.maps if is_compatible(m, g0.abbreviation)]
                if not kept:
                    compat = compatible_maps_for_mode(g0.abbreviation)
                    if compat:
                        kept = [compat[0].package]
                if kept and kept != self.maps:
                    notes.append(f"pruned incompatible maps for {g0.abbreviation}: kept {kept}")
                    self.maps = kept
                    self.map_index = self.map_index % len(self.maps)
                    self.map = self.maps[self.map_index]
        elif len(self.maps) == len(self.modes):
            pairs = [(m, g) for m, g in zip(self.maps, self.modes) if is_compatible(m, g)]
            if pairs and len(pairs) != len(self.maps):
                notes.append(f"pruned incompatible steps from paired queue: kept {len(pairs)}/{len(self.maps)}")
                self.maps = [p[0] for p in pairs]
                self.modes = [p[1] for p in pairs]
                self.map_index = self.map_index % len(self.maps)
                self.mode_index = self.map_index
                self.map = self.maps[self.map_index]
                self.mode = self.modes[self.mode_index]
        return notes

    def advance(self) -> None:
        """Move to the next map and the next mode. A list of one entry stays put. Repeat wraps; otherwise the last entry sticks."""
        if not self.maps:
            self.maps = [self.map]
        if not self.modes:
            self.modes = [self.mode]
        self.map_index, self.mode_index = self._next_valid_indices(self.map_index, self.mode_index, 1)
        self.map = self.maps[self.map_index]
        self.mode = self.modes[self.mode_index]

    def map_after(self, steps: int) -> str:
        """The map `steps` advances from now would load. Does not change the current entry."""
        maps = self.maps or [self.map]
        mi, _ = self._next_valid_indices(self.map_index, self.mode_index, steps)
        return maps[mi]

    def mode_after(self, steps: int) -> str:
        """The mode `steps` advances from now would run. Does not change the current entry."""
        modes = self.modes or [self.mode]
        _, gi = self._next_valid_indices(self.map_index, self.mode_index, steps)
        return modes[gi]


@dataclass
class Config:
    name: str = "node"
    region: str = ""
    public_host: str = ""  # address players connect to
    main_server: str = "ws://127.0.0.1:9010/node"
    token: str = ""
    blr_exe: str = ""
    args: str = "-unattended"
    tick_rate: int = 30
    port_range: tuple[int, int] = (7777, 7790)
    max_servers: int = 4
    boot_timeout: int = 180
    boot_concurrency: int = 0  # game servers allowed to boot at the same time (0 = no limit); see supervisor._boot_worker
    heartbeat: int = 10
    poll: float = 2.0
    # Health checks (supervisor): a running server whose engine tick counter does not move for `watchdog_seconds` is
    # frozen (map loads block the game thread for ~15 s, so keep this well above that); one poll or admin operation
    # that has not returned after `operation_deadline` s is stuck (the longest job is `open` with 120 s); this many
    # failed polls in a row mean the process cannot be read any more. Each ends in a kill + the normal restart backoff.
    watchdog_seconds: float = 90.0
    operation_deadline: float = 240.0
    max_poll_failures: int = 15
    allow_unknown_exe: bool = False  # accept a BLR.exe that is not the v1.40 depot build (see setup.py)
    # Where the game servers get player profiles and inventories: "main" (they log in to a Main Server address, which
    # the hosts file must point at) or "shim" (a local stand-in on 127.0.0.1:9000-9003 serves join tickets that the
    # Main Server sends over the link, see blr_node/shim).
    data_source: str = "main"
    login_host: str = ""
    shim_host: str = "127.0.0.1"
    shim_user_id: int = 1004  # user id the shim reports to the game server for its own login
    ticket_ttl: float = 300.0  # seconds a join ticket is reused for the same player
    ticket_timeout: float = 8.0  # seconds to wait for the Main Server's ticket before refusing the player
    # The browser panel (status, this node's game servers, update-server pairing). LAN only: do not forward 5176.
    panel_host: str = "0.0.0.0"
    panel_port: int = 5176
    # Opt-in Main Server remote control (edit existing servers' maps/modes/settings, kick, reset match — never spawn/delete
    # instances). When `remote_control` is None (unset in config.toml), `community` defaults to False (opt-in) and
    # `official` defaults to True (on unless disabled). `disable_remote_control` is kept in sync for compatibility.
    remote_control: bool | None = None
    disable_remote_control: bool = False
    auto_onboard: bool = True           # automatically submit /node/join when this node's key is not yet approved
    tier: str = "community"
    servers: list[ServerSpec] = field(default_factory=list)
    path: Path = Path("config.toml")
    data_dir: Path = Path("data")

    def remote_control_enabled(self) -> bool:
        if self.remote_control is not None:
            return bool(self.remote_control)
        if self.disable_remote_control:
            return False
        return self.tier == "official"


    @property
    def log_dir(self) -> Path:
        return self.data_dir.parent / "logs"


def normalize_main(text: str) -> str:
    """A host, host:port, or ws(s):// URL, always ending in /node. Empty means DEFAULT_MAIN."""
    text = (text or "").strip()
    if not text:
        return DEFAULT_MAIN
    if text.startswith(("ws://", "wss://")):
        base = text.rstrip("/")
        return base if base.endswith("/node") else base + "/node"
    if "://" in text:
        raise ValueError("a main server address is a host or a ws:// URL")
    host = text.rstrip("/")
    if ":" not in host.split("/")[0]:
        host += ":9010"
    if host.endswith("/node"):
        return f"ws://{host}"
    return f"ws://{host}/node"


def set_toml_key(path: Path, section: str, key: str, value: str) -> None:
    """Replace or insert `key = value` inside [section]. `value` is the TOML right-hand side, already rendered."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()
    header = f"[{section}]"
    assignment = f"{key} = {value}"
    start = next((i for i, line in enumerate(lines) if line.strip() == header), None)
    if start is None:
        if lines and lines[-1] != "":
            lines.append("")
        lines.extend([header, assignment])
    else:
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].strip().startswith("[") and lines[i].strip().endswith("]")), len(lines))
        for i in range(start + 1, end):
            stripped = lines[i].strip()
            if stripped.startswith(f"{key} ") or stripped.startswith(f"{key}="):
                lines[i] = assignment
                break
        else:
            lines.insert(end, assignment)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def save_main_url(cfg: Config, url: str) -> None:
    cfg.main_server = url
    set_toml_key(cfg.path, "main_server", "url", json.dumps(url))


def save_token(cfg: Config, token: str) -> None:
    cfg.token = token
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "token").write_text(token, encoding="utf-8")
    set_toml_key(cfg.path, "main_server", "token", json.dumps(token))


def save_remote_control(cfg: Config, disabled: bool) -> None:
    enabled = not bool(disabled)
    cfg.remote_control = enabled
    cfg.disable_remote_control = not enabled
    set_toml_key(cfg.path, "node", "remote_control", "true" if enabled else "false")
    set_toml_key(cfg.path, "node", "disable_remote_control", "true" if not enabled else "false")


def save_remote_control_enabled(cfg: Config, enabled: bool) -> None:
    save_remote_control(cfg, disabled=not bool(enabled))


def save_node_settings(cfg: Config, *, name: str | None = None, region: str | None = None,
                       public_host: str | None = None, max_servers: int | None = None,
                       boot_concurrency: int | None = None, port_range: tuple[int, int] | None = None) -> None:
    """Validates and persists node identity and capacity keys in config.toml."""
    if name is not None:
        cleaned = name.strip()
        if not cleaned or len(cleaned) > 64:
            raise ValueError("Node name must be 1-64 characters")
        cfg.name = cleaned
        set_toml_key(cfg.path, "node", "name", json.dumps(cleaned))
    if region is not None:
        cleaned = region.strip()[:32]
        cfg.region = cleaned
        set_toml_key(cfg.path, "node", "region", json.dumps(cleaned))
    if public_host is not None:
        cleaned = public_host.strip()
        if len(cleaned) > 128 or any(c.isspace() for c in cleaned):
            raise ValueError("Public host must not contain spaces")
        cfg.public_host = cleaned
        set_toml_key(cfg.path, "node", "public_host", json.dumps(cleaned))
    if max_servers is not None:
        val = int(max_servers)
        if not 1 <= val <= 64:
            raise ValueError("Max servers must be between 1 and 64")
        cfg.max_servers = val
        set_toml_key(cfg.path, "game", "max_servers", str(val))
    if boot_concurrency is not None:
        val = int(boot_concurrency)
        if not 0 <= val <= 32:
            raise ValueError("Boot concurrency must be between 0 and 32")
        cfg.boot_concurrency = val
        set_toml_key(cfg.path, "game", "boot_concurrency", str(val))
    if port_range is not None:
        low, high = int(port_range[0]), int(port_range[1])
        if not (1024 <= low <= high <= 65535):
            raise ValueError("Port range must be within 1024-65535 with start <= end")
        cfg.port_range = (low, high)
        set_toml_key(cfg.path, "game", "port_range", f"[{low}, {high}]")


def save_servers(cfg: Config) -> None:
    """Writes the persistent server list to data/servers.json (atomically)."""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    target = cfg.data_dir / "servers.json"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps([asdict(s) for s in cfg.servers], indent=2), encoding="utf-8")
    os.replace(tmp, target)


def load(path: str | Path) -> Config:
    path = Path(path).resolve()
    cfg = Config(path=path, data_dir=path.parent / "data")
    raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    node, main, game = raw.get("node", {}), raw.get("main_server", {}), raw.get("game", {})
    cfg.name = node.get("name", cfg.name)
    cfg.region = node.get("region", cfg.region)
    cfg.public_host = node.get("public_host", cfg.public_host)
    if "remote_control" in node:
        cfg.remote_control = bool(node["remote_control"])
        cfg.disable_remote_control = not cfg.remote_control
    elif "disable_remote_control" in node:
        cfg.disable_remote_control = bool(node["disable_remote_control"])
        cfg.remote_control = not cfg.disable_remote_control
    cfg.auto_onboard = bool(node.get("auto_onboard", cfg.auto_onboard))
    cfg.main_server = main.get("url", cfg.main_server)
    cfg.token = main.get("token", cfg.token)
    cfg.heartbeat = int(main.get("heartbeat", cfg.heartbeat))
    cfg.blr_exe = game.get("exe", cfg.blr_exe)
    cfg.args = game.get("args", cfg.args)
    cfg.tick_rate = int(game.get("tick_rate", cfg.tick_rate))
    cfg.port_range = tuple(game.get("port_range", cfg.port_range))
    cfg.max_servers = int(game.get("max_servers", cfg.max_servers))
    cfg.boot_timeout = int(game.get("boot_timeout", cfg.boot_timeout))
    cfg.boot_concurrency = max(0, int(game.get("boot_concurrency", cfg.boot_concurrency)))
    cfg.poll = float(game.get("poll", cfg.poll))
    cfg.watchdog_seconds = float(game.get("watchdog_seconds", cfg.watchdog_seconds))
    cfg.operation_deadline = float(game.get("operation_deadline", cfg.operation_deadline))
    cfg.max_poll_failures = int(game.get("max_poll_failures", cfg.max_poll_failures))
    cfg.allow_unknown_exe = bool(game.get("allow_unknown_exe", cfg.allow_unknown_exe))
    cfg.data_source = str(game.get("data_source", cfg.data_source)).lower()
    if cfg.data_source not in ("main", "shim"):
        raise SystemExit(f"[game] data_source must be \"main\" or \"shim\", not \"{cfg.data_source}\"")
    # Where the game server finds its login services. Written into the suspended BLR.exe (no hosts-file entry); empty
    # keeps the compiled-in blwest1 names, which then need hosts-file entries. Shim mode defaults to the shim's own
    # address and needs no game-server account, so the login args are filled in.
    cfg.login_host = str(game.get("login_host", ""))
    if cfg.data_source == "shim":
        cfg.login_host = cfg.login_host or str(raw.get("shim", {}).get("host", cfg.shim_host))
        if "?user=" not in cfg.args:
            cfg.args = f"?user=gameserver?password=shim {cfg.args}".strip()
    if len(cfg.login_host) > MAX_LOGIN_HOST:
        raise SystemExit(f"[game] login_host '{cfg.login_host}' is longer than {MAX_LOGIN_HOST} characters")
    shim = raw.get("shim", {})
    cfg.shim_host = str(shim.get("host", cfg.shim_host))
    cfg.shim_user_id = int(shim.get("server_user_id", cfg.shim_user_id))
    cfg.ticket_ttl = float(shim.get("ticket_ttl", cfg.ticket_ttl))
    cfg.ticket_timeout = float(shim.get("ticket_timeout", cfg.ticket_timeout))
    panel = raw.get("panel", {})
    cfg.panel_host = str(panel.get("host", cfg.panel_host))
    try:
        cfg.panel_port = int(panel.get("port", cfg.panel_port))
    except (TypeError, ValueError):
        raise SystemExit("[panel] port must be a number")
    # The persistent server list: config.toml [[servers]] is the initial seed; once edited via the Web Panel,
    # data/servers.json is the source of truth and survives restarts.
    cfg.servers = [ServerSpec.from_dict(s, persistent=True) for s in raw.get("servers", [])]
    servers_file = cfg.data_dir / "servers.json"
    if servers_file.exists():
        try:
            cfg.servers = [ServerSpec.from_dict(s, persistent=True)
                           for s in json.loads(servers_file.read_text(encoding="utf-8"))]
        except (json.JSONDecodeError, TypeError, ValueError) as ex:
            raise SystemExit(f"{servers_file} is damaged ({ex}); fix or delete it to fall back to config.toml")
    for s in cfg.servers:
        s.heal_compatibility()
    token_file = cfg.data_dir / "token"
    if not cfg.token and token_file.exists():
        cfg.token = token_file.read_text(encoding="utf-8").strip()
    env = os.environ
    cfg.token = env.get("BLR_NODE_TOKEN", cfg.token)
    if env.get("BLR_NODE_NAME", "").strip():
        cfg.name = env["BLR_NODE_NAME"].strip()[:64]
    if env.get("BLR_NODE_REGION", "").strip():
        cfg.region = env["BLR_NODE_REGION"].strip()[:32]
    if env.get("BLR_NODE_PUBLIC_HOST", "").strip():
        cfg.public_host = env["BLR_NODE_PUBLIC_HOST"].strip()[:128]
    if env.get("BLR_MAIN_SERVER", "").strip():
        cfg.main_server = normalize_main(env["BLR_MAIN_SERVER"])
    if env.get("BLR_EXE", "").strip():
        cfg.blr_exe = env["BLR_EXE"].strip()
    if env.get("BLR_MAX_SERVERS", "").strip():
        cfg.max_servers = max(1, min(64, int(env["BLR_MAX_SERVERS"])))
    if env.get("BLR_BOOT_CONCURRENCY", "").strip():
        cfg.boot_concurrency = max(0, min(32, int(env["BLR_BOOT_CONCURRENCY"])))
    if env.get("BLR_PORT_RANGE", "").strip():
        raw_ports = env["BLR_PORT_RANGE"].replace("-", ",").split(",")
        if len(raw_ports) == 2:
            cfg.port_range = (int(raw_ports[0].strip()), int(raw_ports[1].strip()))
    if env.get("BLR_PANEL_HOST", "").strip():
        cfg.panel_host = env["BLR_PANEL_HOST"].strip()
    if env.get("BLR_PANEL_PORT", "").strip():
        cfg.panel_port = int(env["BLR_PANEL_PORT"].strip())
    if env.get("BLR_AUTO_ONBOARD", "").strip():
        cfg.auto_onboard = env["BLR_AUTO_ONBOARD"].strip().lower() in ("1", "true", "yes", "on")
    return cfg
