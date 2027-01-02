"""One BLR.exe dedicated server: boot sequence, state snapshots read from memory, kicks.

Everything here is blocking (process memory access and waiting on the game thread); the supervisor runs it in
worker threads.
"""
from __future__ import annotations

import logging
import re
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..catalog import CUSTOM_MAPS, MODES, find_map
from ..custom_maps import map_folders, pcconsole_of
from . import bot_fill, map_packs
from .career import harvest_pri_career, harvest_weapon_kills, weapon_career_suffix
from .combat import Combatant
from .balance_cdo import (
    BalanceCdoEntry,
    apply_balance_cdo_entries,
    balance_cdo_path_for_exe,
    parse_balance_cdo_file,
)
from .engine import Engine, JOB_DATA, NETDRIVER_MASTERMAP
from .mutators import MutatorRuntime
from .uobject import Layout, Objects
from .win32 import Process

# UPackageMap::List is a TArray<FPackageInfo> (not pointers). Verified: List at +0x3c, stride 0x48,
# Parent (UPackage*) at entry +0x08, Guid at +0x0C (16B), ObjectCount at +0x20. UPackage.NetObjects.Num at +0x74.
PACKAGEMAP_LIST = 0x3C
FPACKAGEINFO_STRIDE = 0x48
FPACKAGEINFO_PARENT = 0x08
FPACKAGEINFO_GUID = 0x0C
FPACKAGEINFO_OBJECT_COUNT = 0x20
UPACKAGE_NETOBJECTS_NUM = 0x74
MASTERMAP_LIST_LIMIT = 1024


@dataclass
class PlayerState:
    player_id: int  # PRI.PlayerID, unique per server process
    user_id: int  # PRI.UniqueId: the account id once the client is logged in to the Main Server, else 0
    name: str
    team: int
    kills: int
    deaths: int
    assists: int
    score: int
    bot: bool
    spectator: bool
    start_time: int
    inactive: bool = False  # bIsInactive: the statistics record the game keeps for a player who has left
    controller: int = 0  # FoxPC object address (PRI.Owner)
    pri: int = 0  # FoxPRI object address
    round_xp: int = 0  # FoxPRI.TotalExperienceGainedThroughRounds (scaled by GRI private/anticheat modifiers)
    end_xp: int = 0  # FoxPRI.MatchEndExperience (win/lose/placement XP bonus)
    bonus_xp: int = 0  # FoxPRI.BonusExperience (personal/team boost XP)
    game_gp: int = 0  # FoxPRI.CurrentGamePoints (time + kill + end-of-match GP)
    bonus_gp: int = 0  # FoxPRI.BonusGP (personal/team boost GP)
    suicides: int = 0  # FoxPRI.Suicides
    on_winning_team: bool = False  # FoxPRI.bOnWinningTeam
    career: dict = field(default_factory=dict)  # career-page counters harvested from PRI stats groups


@dataclass
class Snapshot:
    map: str = ""
    game: str = ""
    listening: bool = False
    match_over: bool = False
    match_has_begun: bool = False
    elapsed: int = 0
    remaining: int = 0
    time_limit: int = 0
    goal_score: int = 0
    winner_team: int = -1
    winner_user: int = 0
    first_place_id: int = -1
    second_place_id: int = -1
    third_place_id: int = -1
    ticks: int = 0  # engine tick counter when the snapshot was taken (the supervisor's watchdog)
    # NetDriver.ClientConnections. None when that property was not in the layout (fall back to live PRIs).
    connections: int | None = None
    # FoxGRI.MenuTimeRemaining. None when that property is not in the layout.
    menu_time: int | None = None
    # FoxGRI.GameStatus: 1 intermission, 2 pregame, 3 playing, 4 round over. 0 when the property was not read.
    game_status: int = 0
    game_status_known: bool = False
    game_flow: str = ""  # class of FoxGRI.GameFlow (FoxIntermission, FoxRoundEnd, ...)
    level: str = ""  # streamed map package, empty while only FoxEntry is loaded
    levels: list[str] = field(default_factory=list)
    next_map_index: int | None = None
    next_next_map_index: int | None = None
    next_game_class: str = ""
    countdown_started: bool = False
    min_to_start: int | None = None
    player_wait: float | None = None
    net_driver: int = 0
    gri_addr: int = 0
    game_addr: int = 0
    connection_ids: list[int] = field(default_factory=list)
    players: list[PlayerState] = field(default_factory=list)

    @property
    def occupied(self) -> bool:
        """Someone is still on the server. Prefer the net driver's connection list: at the end of a match the
        scoreboard keeps the connection and marks the PRI inactive, which `humans` does not count."""
        if self.connections is not None:
            return self.connections > 0
        return bool(self.humans)

    @property
    def humans(self) -> list[PlayerState]:
        """Connected human players: spectators included (they hold a slot and an admission ticket), inactive records
        excluded (that is what the game keeps of someone who already left)."""
        return [p for p in self.players if not p.bot and not p.inactive]

    @property
    def inactive(self) -> list[PlayerState]:
        """Statistics records of players who have left (their final kills / deaths / score)."""
        return [p for p in self.players if not p.bot and p.inactive]

    @property
    def bots(self) -> int:
        return sum(1 for p in self.players if p.bot)


PRI_LIMIT = 512          # PlayerReplicationInfo entries read from the GRI (players, bots, spectators, inactive records)
MAX_KICK_REASON = 200    # characters of a kick reason copied into the job data block


class BootError(Exception):
    pass


class BootCancelled(BootError):
    """`stop()` / `cancel()` arrived while the server was booting."""


def _launch_args(args: str) -> str:
    """Ensure headless BLR.exe gets `-nosplash`, and `-Region=0` unless a Region= flag is already present."""
    text = (args or "").strip()
    if not re.search(r"(?:^|\s)[-/]nosplash(?:\s|$)", text, re.IGNORECASE):
        text = f"{text} -nosplash".strip()
    if re.search(r"(?:^|\s)[-/]?region=", text, re.IGNORECASE):
        return text
    return f"{text} -Region=0".strip()


class GameProcess:
    def __init__(self, exe: Path, port: int, url: str, args: str, tick_rate: int, layout_cache: Path,
                 login_host: str = "", bot_difficulty: str | None = None):
        self.exe, self.port, self.url, self.args = exe, port, url, args
        self.tick_rate, self.layout_cache = tick_rate, layout_cache
        self.login_host = login_host  # service host written into the process (no hosts-file entry needed)
        self._bot_difficulty = bot_difficulty
        self._combat_deaths: dict[int, int] = {}
        self.active_bot_difficulty = "stock"
        self._bots = None
        self._bot_settings_time = 0.0
        self._bot_trace = False
        self.killer_aim = True   # [game] killcam_aim, set before boot
        self._aim = None
        self.proc: Process | None = None
        self.engine: Engine | None = None
        # Held by boot() for its whole run and by stop(); `_cancel` is the cooperative stop request (see boot()).
        self._lifecycle = threading.RLock()
        self._cancel = threading.Event()
        self.objects: Objects | None = None
        self.layout: Layout | None = None
        self._classes: dict[str, int] = {}
        self._providers: dict[str, int] = {}
        self._provider_warned = False
        self._entry_flow_done = False
        self._balance_cdo_entries: list[BalanceCdoEntry] = []
        self._applied_balance_cdos: dict[tuple[str, str], int] = {}
        self._invalid_balance_cdos: set[tuple[str, str]] = set()
        self._last_balance_level = ""
        self._mutators: MutatorRuntime | None = None
        self.map_folders: list[str] = []   # the custom maps of this server, set before boot
        self.loads_all_maps = False        # the game loads all of them by itself, as the game of a player does

    @property
    def pid(self) -> int:
        return self.proc.pid if self.proc else 0

    def alive(self) -> bool:
        return self.proc is not None and self.proc.alive()

    def exit_code(self) -> int | None:
        return self.proc.exit_code() if self.proc else None

    def boot(self, timeout: float = 180.0) -> None:
        """Runs in a worker thread and owns the process until it returns. `stop()` from another thread (or the
        event loop) cannot interrupt it: it raises the cancel flag and waits for the lifecycle lock, i.e. for this
        method to notice the flag at its next step (`_check`, the job waits, between the setup phases), terminate
        what it has created and unwind. So the process handle is never closed under a running boot, and a stop that
        arrives before the process exists leaves nothing behind (boot then refuses to start)."""
        with self._lifecycle:
            if self._cancel.is_set():
                raise BootCancelled("stopped before boot")
            try:
                self._boot(time.time() + timeout)
            except BaseException:
                self._terminate()   # a failed or cancelled boot never leaves a process behind
                raise

    def _boot(self, end: float) -> None:
        self._cancel_point("launch")
        self.proc = Process.launch_suspended(str(self.exe), _launch_args(self.args), str(self.exe.parent))
        self.engine = Engine(self.proc, self._cancel.is_set)
        self._cancel_point("patching")
        self.engine.patch(self.login_host)
        self._cancel_point("hook")
        if self._bot_difficulty is None:
            self.engine.install_hook(self.tick_rate)
        else:
            self.engine.install_hook(self.tick_rate, bots=True)
        self._cancel_point("resume")
        self.proc.resume()
        while not (self.engine.gengine() and self.engine.ticks() >= 30):
            self._check(end, "engine start")
            time.sleep(0.25)
        self.objects = Objects(self.proc)
        self.layout = Layout.resolve(self.proc, self.layout_cache)
        for prop in ("bIsInactive", "bOnlySpectator"):
            if self.layout.off("PlayerReplicationInfo", prop) is None:
                logging.getLogger("blr_node").warning(
                    f"PlayerReplicationInfo.{prop} not found in the layout: departed players' records "
                    f"(bIsInactive) and spectators (bOnlySpectator) cannot be told apart from live players")
        os_cdo_cleared = self._clear_onslaught_tournament_default()
        does_have_players_patched = self._patch_does_game_have_players()
        landing_patched = self._patch_bot_landing()
        self._load_content()
        self._refresh_dlc_unlockables()
        self._refill_map_list()
        self._load_balance_cdo_entries()
        self._apply_balance_cdo_overrides()
        self._check(end, "DLC")
        if not self.engine.mark_dedicated():
            logging.getLogger("blr_node").warning("no WorldInfo yet: the map will open before NetMode is dedicated")
        self.engine.exec(f"open {self.url}")
        target = self.url.split("?")[0].lower()
        while self.objects.outer_name(self.engine.gworld()).lower() != target or not self.engine.world_info():
            self._check(end, "map load")
            time.sleep(0.25)
        # InitGame has already called SetupLobby. Login has not. Record NetMode before listen() overwrites it.
        self._log_netmode("after open")
        self.engine.mark_server()
        time.sleep(1)
        self._patch_bot_fill()   # before the first player can join
        self.login_main()
        self.relisten()
        if not self.engine.net_driver():
            raise BootError("net driver missing after listen")
        if not os_cdo_cleared:
            self._clear_onslaught_tournament_default()
        if not does_have_players_patched:
            self._patch_does_game_have_players()
        if not landing_patched and not self._patch_bot_landing():
            logging.getLogger("blr_node").warning("the hitbox of depot assault bots stays where they dropped from")
        self._clear_world_tournament_mode()
        self._enter_entry_flow()
        if self._bot_difficulty is not None:
            self.set_bot_difficulty(self._bot_difficulty)
        if self.killer_aim:
            self._start_killer_aim()

    def _start_killer_aim(self) -> None:
        """The last step of a boot, and the server is complete without it."""
        try:
            from .killer_aim import KillerAim
            self._aim = KillerAim(self.engine, self.exe, self.objects)
        except Exception as exc:
            logging.getLogger("blr_node").warning("port %d: the killcam does not get the killer's aim: %s", self.port, exc)

    def _log_killer_aim(self) -> None:
        """At the end of a server, when anybody's killcam has asked."""
        try:
            stats = self._aim.stats() if self._aim is not None and self.proc.alive() else {}
        except (OSError, struct.error):
            return
        if stats.get("asked"):
            logging.getLogger("blr_node").info("port %d: killcam, %s", self.port, ", ".join(f"{k} {v}" for k, v in stats.items()))

    def set_bot_difficulty(self, difficulty: str) -> str:
        """Synchronously change the dedicated bot preset at boot/intermission. None opts out entirely (P2P)."""
        with self._lifecycle:
            if self._bot_difficulty is None or not self.engine or self._cancel.is_set():
                return self.active_bot_difficulty
            try:
                from .better_bots import BetterBots, PRESETS
                difficulty = difficulty.lower()
                if difficulty == self.active_bot_difficulty:
                    return difficulty
                if difficulty not in PRESETS:
                    raise ValueError("unknown bot preset")
                if self._bots is None:
                    self._bots = BetterBots(self.engine, self.exe)
                    self._bot_settings_time = 0.0
                self._poll_bot_settings()
                self.active_bot_difficulty = self._bots.set_difficulty(difficulty)
            except Exception as exc:
                logging.getLogger("blr_node").warning(
                    "Better Bots on port %d: could not apply %r, active=%s: %s",
                    self.port, difficulty, self.active_bot_difficulty, exc)
            return self.active_bot_difficulty

    def _poll_bot_settings(self) -> None:
        """Applies <data>/bots.toml when it changed. The first dedicated server with bots writes the default file."""
        from .better_bots import Settings, write_default_settings
        path = self.layout_cache.parent / "bots.toml"
        log = logging.getLogger("blr_node")
        try:
            if not path.exists():
                write_default_settings(path)
            changed = path.stat().st_mtime
            if changed == self._bot_settings_time:
                return
            self._bot_settings_time = changed
            settings = Settings.load(path)
            self._bots.configure(settings)
            self._bot_trace = settings.trace
            log.info("Better Bots on port %d: settings from %s: %s", self.port, path, settings)
        except (OSError, ValueError) as exc:
            log.warning("Better Bots on port %d: %s not applied: %s", self.port, path, exc)

    def _write_bot_trace(self, players: list[PlayerState]) -> None:
        notes = self._bots.notes()
        if not notes or not self._bot_trace:
            return
        names = {p.player_id: p.name for p in players}
        path = self.layout_cache.parent / f"bots-{self.port}.log"
        if path.exists() and path.stat().st_size > 50_000_000:
            path.replace(path.with_suffix(".old.log"))
        with path.open("a", encoding="utf-8") as out:
            out.writelines(self._bots.text(note, names) + "\n" for note in notes)

    def _load_content(self) -> None:
        """The content of the game, then only the map folders of this server, in the order that the node reports. Players
        load the same maps in the same order, so each map has the same number for everybody."""
        root = pcconsole_of(self.exe)
        present = map_folders(root)
        if not present or self.loads_all_maps:
            self.engine.refresh_dlc(self.layout.names["RefreshDLC"])
            return
        map_packs.refresh_without(self.engine, self.objects, present)
        for folder in self.map_folders:
            map_packs.install(self.engine, folder, map_packs.files_of(root / folder))

    def _refill_map_list(self) -> None:
        """v1.40 fills MapProviders once at the start, before it reads the DLC. Packs made with the SDK carry a script that
        fills it again; for a pack without one, do the same here, or the game cannot rotate to its maps."""
        wanted = [m.package for m in CUSTOM_MAPS if m.folder in self.map_folders]
        if not wanted or self.proc is None or self.objects is None or self.engine is None:
            return
        log = logging.getLogger("blr_node")
        try:
            maps_off = self.layout.off("FoxDataStore_MenuItems", "MapProviders")
            name_off = self.layout.off("FoxDataProvider_MapInfo", "MapName")
            store = map_class = 0
            for obj in self.objects.all():
                kind = self.objects.class_name(obj)
                if kind == "FoxDataStore_MenuItems" and not self.objects.name(obj).startswith("Default__"):
                    store = store or obj
                elif kind == "Class" and self.objects.name(obj) == "FoxDataProvider_MapInfo":
                    map_class = obj
            if not store or not map_class or maps_off is None or name_off is None:
                log.warning("the map list of the game was not found; custom maps may not load")
                return
            known = {self.proc.fstring(o + name_off).lower() for o in self.proc.tarray(store + maps_off, 256) if o}
            missing = [package for package in wanted if package.lower() not in known]
            if not missing:
                return
            function = "GetAllResourceDataProviders"
            index = self.objects.names.find({function}).get(function)
            if index is None:
                log.warning(f"{function} is not in this game; not in its map list: {', '.join(missing)}")
                return
            # (class ProviderClass, out array<UIResourceDataProvider> Providers); the game owns the array it returns.
            out = self.engine.call_event(b"\xbe" + struct.pack("<I", store), index, struct.pack("<I", map_class) + bytes(12))
            data, count = struct.unpack_from("<Ii", out, 4)
            if not data or count <= len(known):
                log.warning(f"the game does not know these custom maps: {', '.join(missing)}")
                return
            self.proc.write(store + maps_off, out[4:16])
            log.info(f"the map list of the game now has {count} maps")
        except Exception as exc:
            log.warning(f"could not refill the map list of the game: {exc}")

    def _refresh_dlc_unlockables(self) -> None:
        """Rebuild FoxDataStore_Unlockables provider arrays after RefreshDLC() merges DLC FoxMagazine/FoxUnlocks INIs."""
        if self.proc is None or self.objects is None or self.engine is None:
            return
        try:
            gobj_data = self.proc.u32(0x144F7F0)
            gobj_num = self.proc.i32(0x144F7F4)
            ptrs = self.proc.read(gobj_data, gobj_num * 4)
            store = 0
            for idx in range(gobj_num):
                o = struct.unpack_from("<I", ptrs, idx * 4)[0]
                if o and self.objects.class_name(o) == "FoxDataStore_Unlockables" and self.objects.name(o) != "Default__FoxDataStore_Unlockables":
                    store = o
                    break
            if not store:
                return
            nmap = self.objects.names.find({"Registered", "GenerateCachedUnlocks"})
            if "Registered" not in nmap or "GenerateCachedUnlocks" not in nmap:
                return
            # FoxDataStore_Unlockables.Registered appends to UpperBody..Magazine arrays (+0xb4..+0x108) without zeroing Num first.
            for num_off in (0xB8, 0xC4, 0xD0, 0xDC, 0xE8, 0xF4, 0x100, 0x10C):
                self.proc.write(store + num_off, b"\x00\x00\x00\x00")
            target = b"\xbe" + struct.pack("<I", store)
            self.engine.call_event(target, nmap["Registered"], b"\x00" * 4)
            self.engine.call_event(target, nmap["GenerateCachedUnlocks"], b"")
        except Exception as exc:
            logging.getLogger("blr_node").warning(f"could not refresh DLC unlockables store: {exc}")

    def _load_balance_cdo_entries(self) -> None:
        """Load optional runtime CDO balance overrides from ZZ_WeaponBalance/.blr-balance-cdo.txt once at boot."""
        path = balance_cdo_path_for_exe(self.exe)
        self._balance_cdo_entries = parse_balance_cdo_file(path) if path is not None else []
        self._applied_balance_cdos.clear()
        self._invalid_balance_cdos.clear()
        self._last_balance_level = ""
        if self._balance_cdo_entries:
            logging.getLogger("blr_node").info(
                f"loaded {len(self._balance_cdo_entries)} balance CDO override(s) from {path}"
            )

    def _apply_balance_cdo_overrides(self) -> int:
        """Apply pending non-CPF_Config projectile/pawn CDO overrides into BLR.exe RAM."""
        if not self._balance_cdo_entries or self.proc is None or self.objects is None:
            return 0
        try:
            applied = apply_balance_cdo_entries(
                self.proc,
                self.objects,
                self._balance_cdo_entries,
                self._applied_balance_cdos,
                invalid_cache=self._invalid_balance_cdos,
            )
            if applied:
                logging.getLogger("blr_node").info(
                    f"applied {applied} balance CDO override(s) "
                    f"({len(self._applied_balance_cdos)}/{len(self._balance_cdo_entries)} active)"
                )
            return applied
        except Exception as exc:
            logging.getLogger("blr_node").warning(f"could not apply balance CDO overrides: {exc}")
            return 0

    def login_main(self) -> bool:
        """Log this dedicated server into the Main Server (again). Used at boot and after the Main Server restarts:
        the game process keeps running, but its login session dies with the Main Server. False when the args or the
        layout cannot do it. Does not raise for a refused login; the caller logs the bool."""
        if self.engine is None or self.layout is None:
            return False
        login = re.search(r"\?user=([^?\s]+)\?password=(\S+)", self.args)
        game = self.layout.off("WorldInfo", "Game")
        online = self.layout.off("GameInfo", "OnlineSub")
        if not login or game is None or online is None:
            return False
        ok = self.engine.login_server(game, online, *login.groups())
        logging.getLogger("blr_node").info(f"server login for '{login.group(1)}' started: {ok}")
        return ok

    def _cancel_point(self, step: str) -> None:
        if self._cancel.is_set():
            raise BootCancelled(f"stopped during {step}")

    def _check(self, end: float, step: str) -> None:
        self._cancel_point(step)
        if not self.proc.alive():
            raise BootError(f"BLR.exe exited during {step} (code {self.proc.exit_code()})")
        if time.time() > end:
            raise BootError(f"timed out during {step}")

    def _clear_bool(self, obj: int, cls: str, prop: str) -> bool:
        if not obj or self.proc is None or self.layout is None:
            return False
        off = self.layout.off(cls, prop)
        mask = self.layout.mask(cls, prop)
        if off is None or not mask:
            return False
        cur = self.proc.u32(obj + off)
        if cur & mask:
            self.proc.write(obj + off, struct.pack("<I", cur & ~mask))
            return True
        return False

    def _clear_onslaught_tournament_default(self) -> bool:
        """Clear Default__FoxGameMP_OS.bForceTournamentMode so Onslaught uses the dedicated FoxEntry flow."""
        if self.proc is None or self.objects is None or self.layout is None:
            return False
        if self.layout.off("FoxGame", "bForceTournamentMode") is None:
            return False
        try:
            for o in self.objects.all():
                if self.objects.name(o) == "Default__FoxGameMP_OS" and self.objects.class_name(o) == "FoxGameMP_OS":
                    if self._clear_bool(o, "FoxGame", "bForceTournamentMode"):
                        logging.getLogger("blr_node").info("cleared Default__FoxGameMP_OS.bForceTournamentMode")
                    return True
        except Exception as exc:
            logging.getLogger("blr_node").warning(f"could not clear Default__FoxGameMP_OS.bForceTournamentMode: {exc}")
        return False

    def _patch_does_game_have_players(self) -> bool:
        """Patch FoxGRI.DoesGameHavePlayers() bytecode in RAM so a single midgame leave never ends the match.

        Stock FoxGRI.DoesGameHavePlayers() requires Humans > 0 on BOTH teams in team games (&&) and Humans > 1 in
        non-team games (DM/LMS), causing FoxGRI.OnPlayerLeft() to call EndGame(none, "Everyone Quit") whenever a
        team drops to 0 humans (even with humans on the other team + bots) or DM drops from 2 humans to 1.
        Patching EX_AndAnd (0x82) -> EX_OrOr (0x84) and EX_IntOne (0x26) -> EX_IntZero (0x25) keeps the match live
        while at least 1 human remains, and still ends cleanly with "Everyone Quit" when 0 humans remain.
        """
        if self.proc is None or self.objects is None:
            return False
        log = logging.getLogger("blr_node")
        try:
            for o in self.objects.all():
                if (self.objects.name(o) == "DoesGameHavePlayers"
                        and self.objects.outer_name(o) == "FoxGRI"
                        and self.objects.class_name(o) == "Function"):
                    s_data, s_num = struct.unpack("<Ii", self.proc.read(o + 0x54, 8))
                    if not s_data or not (64 <= s_num <= 4096):
                        log.warning(f"FoxGRI.DoesGameHavePlayers unexpected Script TArray (data={s_data:#x}, num={s_num})")
                        return False
                    bc = self.proc.read(s_data, s_num)
                    pat_and = b"\x04\x82\x97\x19\x2e"
                    pat_or = b"\x04\x84\x97\x19\x2e"
                    pat_one = b"\x26\x16\x04\x27\x04\x3a"
                    pat_zero = b"\x25\x16\x04\x27\x04\x3a"
                    if bc.count(pat_or) == 1 and bc.count(pat_zero) == 1:
                        return True
                    if bc.count(pat_and) != 1 or bc.count(pat_one) != 1:
                        log.warning("FoxGRI.DoesGameHavePlayers bytecode signature mismatch; skipping RAM patch")
                        return False
                    idx_and = bc.index(pat_and) + 1
                    idx_one = bc.index(pat_one)
                    self.proc.write(s_data + idx_and, b"\x84")
                    self.proc.write(s_data + idx_one, b"\x25")
                    log.info(f"patched FoxGRI.DoesGameHavePlayers bytecode in RAM (team &&->|| @{idx_and}, ffa >1->>0 @{idx_one})")
                    return True
        except Exception as exc:
            log.warning(f"could not patch FoxGRI.DoesGameHavePlayers: {exc}")
        return False

    def _patch_bot_landing(self) -> bool:
        """Keeps the skeleton of a depot assault bot moving after it has landed. True when the patch is in place.

        The landing ends with Mesh.bUpdateSkelWhenNotRendered = false, and a dedicated server renders nothing: the
        hitbox and the gun stay high above the map, so bullets miss the bot and its own do a tenth of the damage.
        """
        if self.proc is None or self.objects is None:
            return False
        log = logging.getLogger("blr_node")
        try:
            for o in self.objects.all():
                if (self.objects.name(o) != "CleanUpSpecialMove" or self.objects.class_name(o) != "Function"
                        or self.objects.outer_name(o) != "FoxSpecialMove_AIEntry"):
                    continue
                data, size = struct.unpack("<Ii", self.proc.read(o + 0x54, 8))
                code = self.proc.read(data, size) if data and 16 <= size <= 4096 else b""
                # EX_LetBool, EX_InstanceVariable, property, then EX_True or EX_False, EX_FinalFunction
                found = list(re.finditer(rb"\x2d\x01(.{4})\0{4}([\x27\x28])\x1c", code, re.DOTALL))
                if (len(found) != 1 or self.objects.name(struct.unpack("<I", found[0][1])[0])
                        != "bUpdateSkelWhenNotRendered"):
                    log.warning("FoxSpecialMove_AIEntry.CleanUpSpecialMove has unexpected bytecode; skipping RAM patch")
                    return False
                if found[0][2] == b"\x28":
                    self.proc.write(data + found[0].start(2), b"\x27")
                    log.info("patched FoxSpecialMove_AIEntry.CleanUpSpecialMove in RAM (hitbox of depot assault bots)")
                return True
        except Exception as exc:
            log.warning(f"could not patch FoxSpecialMove_AIEntry.CleanUpSpecialMove: {exc}")
        return False

    def _patch_bot_fill(self) -> bool:
        """Lets a bot leave for each player, so that `bots` is what players and bots fill up to. True when it does."""
        log = logging.getLogger("blr_node")
        try:
            if bot_fill.patch(self.engine, self.objects, self.layout.off("WorldInfo", "Game"),
                              self._class_ptr("FoxGameMP_TDM")):
                log.info("patched FoxGame.CheckBotCount in RAM: bots make room for players")
            return True
        except Exception as exc:
            log.warning(f"port {self.port}: bots stay when players join, could not patch FoxGame.CheckBotCount: {exc}")
        return False

    def _clear_world_tournament_mode(self) -> None:
        """Clear WorldInfo.bTournamentMode and Game.bForceTournamentMode on the live world."""
        if self.proc is None or self.engine is None or self.layout is None:
            return
        try:
            wi = self.engine.world_info()
            if not wi:
                return
            self._clear_bool(wi, "WorldInfo", "bTournamentMode")
            game_off = self.layout.off("WorldInfo", "Game")
            game = self.proc.u32(wi + game_off) if game_off is not None else 0
            if game:
                self._clear_bool(game, "FoxGame", "bForceTournamentMode")
        except Exception as exc:
            logging.getLogger("blr_node").warning(f"could not clear world tournament mode: {exc}")

    def ensure_onslaught_ready(self) -> bool:
        """Fallback if FoxGameMP_OS ever lands on a streamed map stuck in gs=2 (FoxPreGameLobby):
        clear WorldInfo.bTournamentMode / Game.bForceTournamentMode and invoke Game.StartMatch() + GRI.EndGameLobby()."""
        if self.proc is None or self.engine is None or self.layout is None:
            return False
        self._clear_world_tournament_mode()
        game_off = self.layout.off("WorldInfo", "Game")
        gri_off = self.layout.off("WorldInfo", "GRI")
        start_fn = self.layout.names.get("StartMatch")
        end_lobby_fn = self.layout.names.get("EndGameLobby")
        if game_off is None or gri_off is None or not start_fn or not end_lobby_fn:
            return False
        self.engine.call_on_game(start_fn, game_off)
        self.engine.call_on_world_field(gri_off, end_lobby_fn)
        return True

    def relisten(self) -> bool:
        """Listens whenever the loaded world has no net driver: at boot and after a real LoadMap (that drops the
        driver, and this build never listens on its own). A FoxEntry stream change does not drop it."""
        if not self.engine.gworld() or not self.engine.world_info() or self.engine.net_driver():
            return False
        self.engine.listen(self.port)
        self._apply_balance_cdo_overrides()
        return True

    def _log_netmode(self, tag: str) -> None:
        info = self.engine.world_info() if self.engine else 0
        mode = self.proc.read(info + 0x418, 1)[0] if info else -1
        world = self.objects.outer_name(self.engine.gworld()) if self.objects and self.engine else ""
        logging.getLogger("blr_node").info(
            f"{tag}: world={world or '-'} NetMode={mode} (0 standalone, 1 dedicated)")

    def _enter_entry_flow(self) -> None:
        """One LaunchIntermission if FoxEntry is still GameStatus 0 after listen.

        SetupLobby launches intermission only when the map is FoxEntry and NetMode is not standalone.
        `open` builds a new world, so the NetMode written before `open` does not reach InitGame, and the
        server login runs later, so it cannot start this lobby. Listen has set NetMode to dedicated by now.
        A second call would replace GameFlow, so this runs once per process and only from GameStatus 0.
        """
        if self._entry_flow_done:
            return
        self._entry_flow_done = True
        log = logging.getLogger("blr_node")
        self.engine.mark_dedicated()
        try:
            snap = self._snapshot()
        except Exception as ex:
            log.warning(f"entry flow was not readable after listen: {ex}")
            return
        log.info(self._flow_line("boot", snap))
        if snap.map.lower() != "foxentry" or not snap.game_status_known or snap.game_status == 1:
            return
        if snap.game_status != 0:
            log.warning(f"FoxEntry GameStatus is {snap.game_status}; not calling LaunchIntermission")
            return
        if not self._call_gri("LaunchIntermission"):
            log.warning("FoxEntry GameStatus is 0 and LaunchIntermission was not called")
            return
        try:
            snap = self._snapshot()
        except Exception as ex:
            log.warning(f"entry flow was not readable after LaunchIntermission: {ex}")
            return
        log.info(self._flow_line("after LaunchIntermission", snap))

    def _call_gri(self, function: str) -> bool:
        if self.objects is None or self.layout is None or self.engine is None:
            return False
        off = self.layout.off("WorldInfo", "GRI")
        found = self.objects.names.find({function})
        index = found.get(function)
        if off is None or not index:
            logging.getLogger("blr_node").warning(f"{function} is not callable on this process")
            return False
        self.engine.call_on_world_field(off, index)
        return True

    def steer_rotation(self, map_name: str | None, next_name: str | None, game_class: str | None,
                       min_players: int) -> str:
        """Points the live intermission at a map and the next GameInfo at a class. Memory writes, not a travel.

        Safe to call on every poll: the same values produce the same note, and a missing GRI returns a note
        instead of raising (a raise here would look like a dead server to the watchdog).
        """
        try:
            return self._steer_rotation(map_name, next_name, game_class, min_players)
        except Exception as ex:
            return f"steer failed: {ex}"

    def _steer_rotation(self, map_name: str | None, next_name: str | None, game_class: str | None,
                        min_players: int) -> str:
        gri = self._gri()
        if not gri:
            return "no GRI"
        notes: list[str] = []
        if map_name:
            index = self._map_index(map_name)
            nxt = self._map_index(next_name) if next_name else index
            if index is None:
                notes.append(f"no map provider for {map_name}")
            else:
                self._write_byte(gri, "FoxGRI", "NextMapIndex", index)
                self._write_byte(gri, "FoxGRI", "NextNextMapIndex", nxt if nxt is not None else index)
                notes.append(f"next map {map_name}={index}"
                             + (f" then {next_name}={nxt}" if next_name and nxt is not None else ""))
        if game_class:
            ptr = self._class_ptr(game_class)
            if not ptr:
                notes.append(f"no class {game_class}")
            else:
                self._write_u32(gri, "FoxGRI", "NextGameClass", ptr)
                notes.append(f"next class {game_class.split('.')[-1]}")
        if min_players:
            flow = self._game_flow()
            if flow and self.objects.class_name(flow) == "FoxIntermission":
                self._write_u32(flow, "FoxIntermission", "MinRequiredPlayersToStart", int(min_players))
                notes.append(f"min players {int(min_players)}")
            else:
                notes.append("min players waiting for FoxIntermission")
        if notes:
            self._mark_dirty(gri)
        return ", ".join(notes) or "nothing to steer"

    def _write_byte(self, obj: int, cls: str, prop: str, value: int) -> None:
        off = self.layout.off(cls, prop)
        if obj and off is not None:
            self.proc.write(obj + off, bytes([int(value) & 0xFF]))

    def _write_u32(self, obj: int, cls: str, prop: str, value: int) -> None:
        off = self.layout.off(cls, prop)
        if obj and off is not None:
            self.proc.write(obj + off, struct.pack("<I", int(value) & 0xFFFFFFFF))

    def _mark_dirty(self, gri: int) -> None:
        off = self.layout.off("Actor", "bNetDirty")
        mask = self.layout.mask("Actor", "bNetDirty")
        if not gri or off is None or not mask:
            return
        self.proc.write(gri + off, struct.pack("<I", self.proc.u32(gri + off) | mask))

    def _game_flow(self) -> int:
        gri = self._gri()
        off = self.layout.off("FoxGRI", "GameFlow") if gri else None
        return self.proc.u32(gri + off) if gri and off is not None else 0

    def _map_index(self, name: str | None) -> int | None:
        """Live FoxDataStore_MenuItems provider index. Catalog index only when that table cannot be read."""
        if not name:
            return None
        info = find_map(name)
        table = self._provider_indexes()
        keys = [info.package, info.provider, info.name] if info else [name]
        for key in keys:
            hit = table.get(key.lower())
            if hit is not None:
                return hit
        if info is not None and not table and info.index >= 0:
            return info.index
        if info is not None and table:
            logging.getLogger("blr_node").warning(
                f"{name} is not in the {len(table)} live map providers; not writing a catalog index")
        return None

    def _provider_indexes(self) -> dict[str, int]:
        if self._providers:
            return self._providers
        log = logging.getLogger("blr_node")
        gri = self._gri()
        store_off = self.layout.off("FoxGRI", "MenuItemsDataStore")
        maps_off = self.layout.off("FoxDataStore_MenuItems", "MapProviders")
        name_off = self.layout.off("FoxDataProvider_MapInfo", "MapName")
        if not gri or store_off is None or maps_off is None or name_off is None:
            if not self._provider_warned:
                log.warning("map providers are not in the layout; NextMapIndex uses the catalog")
                self._provider_warned = True
            return {}
        store = self.proc.u32(gri + store_off)
        if not store:
            if not self._provider_warned:
                log.warning("FoxGRI.MenuItemsDataStore is null; NextMapIndex uses the catalog")
                self._provider_warned = True
            return {}
        found: dict[str, int] = {}
        for index, obj in enumerate(self.proc.tarray(store + maps_off, 256)):
            if not obj:
                continue
            label = self.proc.fstring(obj + name_off)
            if label:
                found.setdefault(label.lower(), index)
        if found:
            self._providers = found
            log.info("map providers: " + ", ".join(f"{i}:{n}" for n, i in sorted(found.items(), key=lambda item: item[1])))
        elif not self._provider_warned:
            log.warning("MapProviders is empty; NextMapIndex uses the catalog until it fills")
            self._provider_warned = True
        return found

    def _class_ptr(self, dotted: str) -> int:
        short = dotted.split(".")[-1]
        cached = self._classes.get(short)
        if cached:
            return cached
        if self.objects is None:
            return 0
        wanted = {mode.game_class.split(".")[-1] for mode in MODES}
        wanted.add(short)
        for obj in self.objects.all():
            name = self.objects.name(obj)
            if name in wanted and name not in self._classes and self.objects.class_name(obj) == "Class":
                self._classes[name] = obj
        return self._classes.get(short, 0)

    @staticmethod
    def _flow_line(tag: str, snap: "Snapshot") -> str:
        levels = ",".join(snap.levels) or "-"
        return (f"{tag}: world={snap.map} gs={snap.game_status} flow={snap.game_flow or '-'} "
                f"level={snap.level or '-'} levels={levels} game={snap.game} "
                f"driver={snap.net_driver:#x} gri={snap.gri_addr:#x}")

    def reset_match(self) -> None:
        """Reloads the current map (what `open <url>` does). Used when nobody is connected: `open` drops the net
        driver, and `relisten` brings it back. A connected client would be sent back to the main menu."""
        self._applied_balance_cdos.clear()
        self._invalid_balance_cdos.clear()
        self._last_balance_level = ""
        self.engine.mark_dedicated()
        self.engine.exec(f"open {self.url}")

    def end_round_to_intermission(self) -> bool:
        """FoxGame.DelayedBeginRoundEnd(): natively shows after-action, launches FoxRoundEnd, unloads streamed map
        levels, swaps GameInfo, and returns connected players to FoxEntry intermission without dropping connections."""
        if self.engine is None or self.layout is None:
            return False
        game_off = self.layout.off("WorldInfo", "Game")
        fn = self.layout.names.get("DelayedBeginRoundEnd")
        if game_off is None or not fn:
            return False
        self.engine.call_on_game(fn, game_off)
        return True

    def server_travel(self, url: str) -> None:
        """GameInfo.ProcessServerTravel: tells every connected client to load `url` with this server. `open` is the
        empty-server reload. The map change drops the net driver and `relisten` brings it back."""
        self.url = url
        self._applied_balance_cdos.clear()
        self._invalid_balance_cdos.clear()
        self._last_balance_level = ""
        game = self.layout.off("WorldInfo", "Game")
        if game is None:
            raise RuntimeError("WorldInfo.Game was not in the layout")
        text = url.encode("utf-16-le") + b"\0\0"
        string_at = self.engine.base + JOB_DATA + 0x20
        # FString (pointer, count, max) then bAbsolute = false, so the URL's options travel with the map.
        params = struct.pack("<IiiI", string_at, len(url) + 1, len(url) + 1, 0)
        data = params.ljust(0x20, b"\0") + text
        self.engine.call_on_game(self.layout.names["ProcessServerTravel"], game, data)
        # A dedicated server does not zero this, so the world tick never loads NextURL. The poll
        # listens again once that load drops the net driver. Listening here would rebind the old map.
        self._arm_map_switch()

    def _arm_map_switch(self) -> None:
        info = self.engine.world_info()
        off = self.layout.off("WorldInfo", "NextSwitchCountdown")
        if not info or off is None:
            logging.getLogger("blr_node").warning("NextSwitchCountdown is not in the layout; the map may not change")
            return
        self.proc.write(info + off, struct.pack("<f", 1.0))

    def set_intermission(self, next_index: int, next_next_index: int, seconds: int) -> None:
        """Writes the countdown the scoreboard draws and the two map indexes it shows as next."""
        with self.proc.strict_reads():
            self._set_intermission(next_index, next_next_index, seconds)

    def _gri(self) -> int:
        world = self.engine.gworld()
        wi = self.engine.world_info()
        if not world or not wi:
            return 0
        return self.proc.u32(wi + self.layout.off("WorldInfo", "GRI"))

    def _set_intermission(self, next_index: int, next_next_index: int, seconds: int) -> None:
        """Byte fields. A 4-byte write here used to cover CurrentRoundNum, NumRounds and the menu timer."""
        gri = self._gri()
        if not gri:
            return
        for prop, value in (("NextMapIndex", next_index), ("NextNextMapIndex", next_next_index),
                            ("MenuTimeRemaining", seconds)):
            self._write_byte(gri, "FoxGRI", prop, value)

    def cancel(self) -> None:
        """Asks a running boot (and any waiting job) to give up; returns at once. Permanent: an instance is single-use."""
        self._cancel.set()

    def stop(self) -> None:
        """Cancels, waits for a boot worker to unwind, then terminates the process. Idempotent. Blocking."""
        self._cancel.set()
        with self._lifecycle:
            self._terminate()

    def _terminate(self) -> None:
        """Ends the process and closes its handle. If Windows refuses to end it, the handle is kept and the error
        raised: the process is still running, so the caller must not release its port or forget it (a later stop
        retries)."""
        proc = self.proc
        if proc is None:
            return
        self._log_killer_aim()
        proc.terminate()   # raises WinError when the process cannot be ended
        self.proc = None
        self._mutators = None
        self._bots = None
        self._aim = None
        self.active_bot_difficulty = "stock"
        proc.close()

    def apply_mutators(self, mutators: dict) -> list[str]:
        """Makes the running server match `mutators` ({} = a normal server). Returns the keys in effect."""
        if self.proc is None or self.engine is None or self.layout is None:
            return []
        if self._mutators is None:
            if not mutators:
                return []
            self._mutators = MutatorRuntime(self)
        if not mutators and self._mutators.idle:
            return []
        return self._mutators.apply(mutators)

    # state
    def read_combat(self) -> list[Combatant]:
        """Live pawn hit state for human-only mission harvest. Best-effort: a missing pawn is skipped."""
        if not self.alive() or self.engine is None or self.layout is None or self.proc is None:
            return []
        try:
            return self._read_combat()
        except Exception as exc:
            logging.getLogger("blr_node").debug("combat sample failed: %s", exc)
            return []

    def _read_combat(self) -> list[Combatant]:
        p, lay = self.proc, self.layout
        wi = self.engine.world_info()
        gri = p.u32(wi + lay.off("WorldInfo", "GRI")) if wi else 0
        if not gri:
            return []
        flag = lambda obj, cls, prop: bool(obj and lay.off(cls, prop) is not None
                                           and p.u32(obj + lay.off(cls, prop)) & lay.mask(cls, prop))
        pawn_off = lay.off("Controller", "Pawn")
        health_off = lay.off("Pawn", "Health")
        hit_off = lay.off("Pawn", "LastHitBy")
        head_off = lay.off("GamePawn", "bLastHitWasHeadShot")
        head_mask = lay.mask("GamePawn", "bLastHitWasHeadShot")
        weapon_off = lay.off("FoxPawn", "MyFoxWeapon")
        short_off = lay.off("FoxWeapon", "ShortName")
        owner = lay.off("Actor", "Owner")
        rows: list[Combatant] = []
        for pri in p.tarray(gri + lay.off("GameReplicationInfo", "PRIArray"), PRI_LIMIT):
            if not pri:
                continue
            controller = p.u32(pri + owner) if owner is not None else 0
            pawn = p.u32(controller + pawn_off) if controller and pawn_off is not None else 0
            health = p.i32(pawn + health_off) if pawn and health_off is not None else 0
            last_hit = p.u32(pawn + hit_off) if pawn and hit_off is not None else 0
            headshot = bool(pawn and head_off is not None and p.u32(pawn + head_off) & head_mask)
            suffix = ""
            if pawn and weapon_off is not None and short_off is not None:
                weapon = p.u32(pawn + weapon_off)
                if weapon:
                    suffix = weapon_career_suffix(p.fstring(weapon + short_off)) or ""
            rows.append(Combatant(
                player_id=p.i32(pri + lay.off("PlayerReplicationInfo", "PlayerID")),
                pri=pri,
                controller=controller,
                user_id=p.u32(pri + lay.off("PlayerReplicationInfo", "UniqueId")),
                bot=flag(pri, "PlayerReplicationInfo", "bBot"),
                deaths=max(
                    0,
                    p.i32(pri + lay.off("PlayerReplicationInfo", "Deaths")),
                    self._i32(pri, "FoxPRI", "TotalDeaths") or 0,
                ),
                health=health,
                pawn=pawn,
                last_hit_by=last_hit,
                headshot=headshot,
                weapon_suffix=suffix,
            ))
        deaths = {row.player_id: row.deaths for row in rows}
        if any(self._combat_deaths.get(key) != count for key, count in deaths.items()):
            for row in rows:
                if not row.bot and row.user_id > 0:
                    row.weapon_kills = harvest_weapon_kills(p, lay, self.objects, row.pri)
        self._combat_deaths = deaths
        return rows

    def snapshot(self) -> Snapshot:
        """Match state read from the game's memory. Every read is exact (`strict_reads`): a failed or short read
        raises instead of turning into zeros, because the supervisor acts on this ("the PRI array is empty" would
        make everybody leave)."""
        with self.proc.strict_reads():
            snap = self._snapshot()
        if self._bots is not None:
            try:
                self._poll_bot_settings()
                self._write_bot_trace(snap.players)
            except OSError as exc:
                logging.getLogger("blr_node").debug("bot trace: %s", exc)
        if self._balance_cdo_entries:
            level_changed = bool(snap.level) and snap.level != self._last_balance_level
            if level_changed:
                self._last_balance_level = snap.level
            if level_changed or (
                len(self._applied_balance_cdos) + len(self._invalid_balance_cdos)
                < len(self._balance_cdo_entries)
            ):
                self._apply_balance_cdo_overrides()
        return snap

    def _snapshot(self) -> Snapshot:
        p, lay, eng = self.proc, self.layout, self.engine
        driver = eng.net_driver()
        s = Snapshot(listening=bool(driver), ticks=eng.ticks(), net_driver=driver)
        world = eng.gworld()
        wi = eng.world_info()
        if not world or not wi:
            return s
        s.map = self.objects.outer_name(world)
        ids = self._connection_ids()
        if ids is not None:
            s.connections = len(ids)
            s.connection_ids = ids
        game = p.u32(wi + lay.off("WorldInfo", "Game"))
        gri = p.u32(wi + lay.off("WorldInfo", "GRI"))
        s.game_addr = game
        s.gri_addr = gri
        s.game = self.objects.class_name(game)
        s.levels = self._stream_names(wi)
        s.level = self._primary_level(s.levels)
        if not gri:
            return s
        flag = lambda obj, cls, prop: bool(obj and lay.off(cls, prop) is not None
                                           and p.u32(obj + lay.off(cls, prop)) & lay.mask(cls, prop))
        s.match_over = flag(gri, "GameReplicationInfo", "bMatchIsOver") or flag(game, "FoxGame", "bGameEnded")
        s.match_has_begun = flag(gri, "GameReplicationInfo", "bMatchHasBegun")
        s.elapsed = p.i32(gri + lay.off("GameReplicationInfo", "ElapsedTime"))
        s.remaining = p.i32(gri + lay.off("GameReplicationInfo", "RemainingTime"))
        s.time_limit = p.i32(gri + lay.off("GameReplicationInfo", "TimeLimit"))
        s.goal_score = p.i32(gri + lay.off("GameReplicationInfo", "GoalScore"))
        s.menu_time = self._byte(gri, "FoxGRI", "MenuTimeRemaining")
        status = self._byte(gri, "FoxGRI", "GameStatus")
        if status is not None:
            s.game_status, s.game_status_known = status, True
        flow_off = lay.off("FoxGRI", "GameFlow")
        flow = p.u32(gri + flow_off) if flow_off is not None else 0
        if flow:
            s.game_flow = self.objects.class_name(flow)
        if s.game_flow == "FoxIntermission":
            s.min_to_start = self._i32(flow, "FoxIntermission", "MinRequiredPlayersToStart")
            wait_off = lay.off("FoxIntermission", "PlayerWaitTimer")
            if wait_off is not None:
                s.player_wait = p.f32(flow + wait_off)
            s.countdown_started = flag(flow, "FoxIntermission", "bMatchCountdownStarted")
        s.next_map_index = self._byte(gri, "FoxGRI", "NextMapIndex")
        s.next_next_map_index = self._byte(gri, "FoxGRI", "NextNextMapIndex")
        class_off = lay.off("FoxGRI", "NextGameClass")
        class_ptr = p.u32(gri + class_off) if class_off is not None else 0
        if class_ptr:
            s.next_game_class = self.objects.name(class_ptr)
        priv_mod = self._f32(gri, "FoxGRI", "PrivateMatchXPModifier")
        ac_mod = self._f32(gri, "FoxGRI", "AntiCheatDisabledXPModifier")
        xp_mod = (priv_mod if priv_mod is not None and priv_mod > 0 else 1.0) * (
            ac_mod if ac_mod is not None and ac_mod > 0 else 1.0)
        fp = self._i32(gri, "FoxGRI", "FirstPlaceID")
        sp = self._i32(gri, "FoxGRI", "SecondPlaceID")
        tp = self._i32(gri, "FoxGRI", "ThirdPlaceID")
        s.first_place_id = fp if fp is not None else -1
        s.second_place_id = sp if sp is not None else -1
        s.third_place_id = tp if tp is not None else -1
        for pri in p.tarray(gri + lay.off("GameReplicationInfo", "PRIArray"), PRI_LIMIT):
            s.players.append(self._player(pri, flag, xp_mod))
        winner = p.u32(gri + lay.off("GameReplicationInfo", "Winner"))
        if winner:
            kind = self.objects.class_name(winner)
            if "PRI" in kind or "PlayerReplicationInfo" in kind:
                w = self._player(winner, flag, xp_mod)
                s.winner_team, s.winner_user = w.team, w.user_id
            elif "Team" in kind:
                s.winner_team = p.i32(winner + lay.off("TeamInfo", "TeamIndex"))
        if s.winner_team < 0 and s.winner_user == 0 and (s.match_over or s.game_status == 4):
            ffa = s.game in ("FoxGameMP_DM", "FoxGameMP_LMS", "FoxGameMP_BO")
            if not ffa:
                win_pl = next((pl for pl in s.players if not pl.spectator and pl.on_winning_team and pl.team >= 0), None)
                if win_pl is not None:
                    s.winner_team = win_pl.team
                elif game:
                    wti = self._i32(game, "FoxGameMP_TDM", "WinningTeamIndex")
                    if wti is not None and 0 <= wti <= 1:
                        s.winner_team = wti
            elif s.first_place_id >= 0:
                first_pl = next((pl for pl in s.players if pl.player_id == s.first_place_id), None)
                if first_pl is not None and first_pl.user_id > 0:
                    s.winner_user = first_pl.user_id
        return s

    def _connection_ids(self) -> list[int] | None:
        off = self.layout.off("NetDriver", "ClientConnections")
        driver = self.engine.net_driver()
        if off is None or not driver:
            return None
        return self.proc.tarray(driver + off, 64)

    def _connections(self) -> int | None:
        ids = self._connection_ids()
        return None if ids is None else len(ids)

    def _byte(self, obj: int, cls: str, prop: str) -> int | None:
        off = self.layout.off(cls, prop)
        if not obj or off is None:
            return None
        raw = self.proc.read(obj + off, 1)
        return raw[0] if raw else None

    def _i32(self, obj: int, cls: str, prop: str) -> int | None:
        off = self.layout.off(cls, prop)
        if not obj or off is None:
            return None
        return self.proc.i32(obj + off)

    def _f32(self, obj: int, cls: str, prop: str) -> float | None:
        off = self.layout.off(cls, prop)
        if not obj or off is None:
            return None
        return self.proc.f32(obj + off)

    def _stream_names(self, world_info: int) -> list[str]:
        off = self.layout.off("WorldInfo", "StreamingLevels")
        name_off = self.layout.off("LevelStreaming", "PackageName")
        if off is None or name_off is None or self.objects is None:
            return []
        names = []
        for level in self.proc.tarray(world_info + off, 64):
            if not level:
                continue
            index = self.proc.i32(level + name_off)
            label = self.objects.names[index] if index > 0 else ""
            if label and label != "None":
                names.append(label)
        return names

    @staticmethod
    def _primary_level(names: list[str]) -> str:
        """The map package among the streamed levels. Pathing, audio and spawn sublevels are not maps."""
        for name in names:
            info = find_map(name)
            if info is not None:
                return info.package
        return ""

    def _player(self, pri: int, flag, xp_mod: float = 1.0) -> PlayerState:
        p, lay = self.proc, self.layout
        team = p.u32(pri + lay.off("PlayerReplicationInfo", "Team"))
        assists = lay.off("FoxPRI", "Assists")
        start = lay.off("PlayerReplicationInfo", "StartTime")
        owner = lay.off("Actor", "Owner")
        base_kills = p.i32(pri + lay.off("PlayerReplicationInfo", "Kills"))
        base_deaths = p.i32(pri + lay.off("PlayerReplicationInfo", "Deaths"))
        total_kills = max(0, self._i32(pri, "FoxPRI", "TotalKills") or 0)
        total_deaths = max(0, self._i32(pri, "FoxPRI", "TotalDeaths") or 0)
        raw_round_xp = max(0, self._i32(pri, "FoxPRI", "TotalExperienceGainedThroughRounds") or 0)
        raw_end_xp = max(0, self._i32(pri, "FoxPRI", "MatchEndExperience") or 0)
        raw_bonus_xp = max(0, self._i32(pri, "FoxPRI", "BonusExperience") or 0)
        game_gp = max(0, self._i32(pri, "FoxPRI", "CurrentGamePoints") or 0)
        bonus_gp = max(0, self._i32(pri, "FoxPRI", "BonusGP") or 0)
        suicides = max(0, self._i32(pri, "FoxPRI", "Suicides") or 0)
        pri_score = int(p.f32(pri + lay.off("PlayerReplicationInfo", "Score")))
        return PlayerState(
            player_id=p.i32(pri + lay.off("PlayerReplicationInfo", "PlayerID")),
            pri=pri,
            controller=p.u32(pri + owner) if owner is not None else 0,
            user_id=p.u32(pri + lay.off("PlayerReplicationInfo", "UniqueId")),
            name=p.fstring(pri + lay.off("PlayerReplicationInfo", "PlayerName")),
            team=p.i32(team + lay.off("TeamInfo", "TeamIndex")) if team else -1,
            kills=max(base_kills, total_kills),
            deaths=max(base_deaths, total_deaths),
            assists=(p.read(pri + assists, 1) or b"\0")[0] if assists is not None else 0,
            score=raw_round_xp if raw_round_xp > 0 else pri_score,
            bot=flag(pri, "PlayerReplicationInfo", "bBot"),
            spectator=flag(pri, "PlayerReplicationInfo", "bOnlySpectator"),
            start_time=p.i32(pri + start) if start is not None else 0,
            inactive=flag(pri, "PlayerReplicationInfo", "bIsInactive"),
            round_xp=int(raw_round_xp * xp_mod),
            end_xp=int(raw_end_xp * xp_mod),
            bonus_xp=int(raw_bonus_xp * xp_mod),
            game_gp=game_gp,
            bonus_gp=bonus_gp,
            suicides=suicides,
            on_winning_team=flag(pri, "FoxPRI", "bOnWinningTeam"),
            career=harvest_pri_career(p, lay, self.objects, pri) if not flag(pri, "PlayerReplicationInfo", "bBot") else {})

    def mounted_dlc_packages(self) -> dict[str, dict]:
        """Read-only probe of `NetDriver->MasterMap->List` for custom DLC logical packages.

        Returns `{logical_name: {guid, object_count, net_objects}}` for every MasterMap entry whose
        `ObjectCount > 0`. Used by the Node DLC tab so operators see true replication mount status
        instead of only boot-timestamp heuristics.
        """
        if not self.alive() or self.engine is None or self.objects is None or self.proc is None:
            return {}
        try:
            with self.proc.strict_reads():
                return self._mounted_dlc_packages()
        except Exception as exc:
            logging.getLogger("blr_node").debug("MasterMap probe failed: %s", exc)
            return {}

    def _mounted_dlc_packages(self) -> dict[str, dict]:
        driver = self.engine.net_driver()
        if not driver:
            return {}
        master = self.proc.u32(driver + NETDRIVER_MASTERMAP)
        if not master:
            return {}
        head = self.proc.read(master + PACKAGEMAP_LIST, 8)
        if len(head) < 8:
            return {}
        data, num = struct.unpack("<Ii", head)
        if not data or not 0 < num <= MASTERMAP_LIST_LIMIT:
            return {}
        out: dict[str, dict] = {}
        for i in range(num):
            entry = data + i * FPACKAGEINFO_STRIDE
            parent = self.proc.u32(entry + FPACKAGEINFO_PARENT)
            if not parent:
                continue
            name = self.objects.name(parent)
            if not name or name == "None":
                continue
            # FPackageInfo.ObjectCount (+0x20) is often still 0 after AddNetPackages until Uses/Compute;
            # UPackage.NetObjects.Num (+0x74) is the live replication space (Bow=93, WPN=744, DLC4=138).
            net_objects = self.proc.i32(parent + UPACKAGE_NETOBJECTS_NUM)
            object_count = self.proc.i32(entry + FPACKAGEINFO_OBJECT_COUNT)
            if net_objects <= 0 and object_count <= 0:
                continue
            guid_raw = self.proc.read(entry + FPACKAGEINFO_GUID, 16)
            if len(guid_raw) == 16:
                g0, g1, g2, g3 = struct.unpack("<IIII", guid_raw)
                guid_hex = f"{g0:08x}{g1:08x}{g2:08x}{g3:08x}"
            else:
                guid_hex = ""
            out[name] = {
                "guid": guid_hex,
                "object_count": int(object_count) if object_count > 0 else int(net_objects),
                "net_objects": int(net_objects) if net_objects > 0 else int(object_count),
            }
        return out

    def read_profile(self, player_id: int) -> bool:
        with self.proc.strict_reads():
            return self._read_profile(player_id)

    def _read_profile(self, player_id: int) -> bool:
        """FoxGame.ReadBasicProfileForPlayer(PRI): makes the server query name, experience, title and clan tag of the
        player from the Main Server (the stock PostLogin does not reach it here), which also applies them to the PRI."""
        p, lay = self.proc, self.layout
        wi = self.engine.world_info()
        gri = p.u32(wi + lay.off("WorldInfo", "GRI")) if wi else 0
        if not gri:
            return False
        for pri in p.tarray(gri + lay.off("GameReplicationInfo", "PRIArray"), PRI_LIMIT):
            if p.i32(pri + lay.off("PlayerReplicationInfo", "PlayerID")) == player_id:
                self.engine.call_on_game(self.layout.names["ReadBasicProfileForPlayer"],
                                         lay.off("WorldInfo", "Game"), struct.pack("<I", pri))
                return True
        return False

    def kick(self, player_id: int, reason: str) -> bool:
        reason = "".join(c for c in reason if c.isprintable())[:MAX_KICK_REASON]  # fits the job data block
        with self.proc.strict_reads():
            return self._kick(player_id, reason)

    def _kick(self, player_id: int, reason: str) -> bool:
        """AccessControl.KickPlayer(PlayerController, Reason) for the player with that PRI.PlayerID."""
        p, lay = self.proc, self.layout
        wi = self.engine.world_info()
        gri = p.u32(wi + lay.off("WorldInfo", "GRI")) if wi else 0
        game = p.u32(wi + lay.off("WorldInfo", "Game")) if wi else 0
        access = p.u32(game + lay.off("GameInfo", "AccessControl")) if game else 0
        if not gri or not access:
            return False
        for pri in p.tarray(gri + lay.off("GameReplicationInfo", "PRIArray"), PRI_LIMIT):
            if p.i32(pri + lay.off("PlayerReplicationInfo", "PlayerID")) != player_id:
                continue
            controller = p.u32(pri + lay.off("Actor", "Owner"))
            if not controller:
                return False
            text = reason.encode("utf-16-le") + b"\0\0"
            string_at = self.engine.base + JOB_DATA + 0x100
            params = struct.pack("<IIii", controller, string_at, len(reason) + 1, len(reason) + 1) + bytes(4)
            data = params.ljust(0x100, b"\0") + text
            out = self.engine.call_event(b"\xbe" + struct.pack("<I", access), lay.names["KickPlayer"], data)
            return struct.unpack_from("<I", out, 16)[0] != 0
        return False
