"""BLR.exe v1.40 (depot 209871) internals used to run the shipping client as a dedicated server.

The shipping build has no working server mode: the `server` commandlet is unregistered, LoadMap never listens,
UNetDriver::InitListen is a stub and nothing mounts DLC (all maps and most weapons are DLC) without the login UI.
So the agent starts the stock BLR.exe suspended, applies the patches below in memory, and drives the rest from a
hook on GEngine->Tick that runs small jobs on the game thread.
"""
from __future__ import annotations

import contextlib
import logging
import struct
import threading
import time

from .win32 import Process

IMAGE_TEXT_CHECK = (0x401000, bytes.fromhex("e9"))  # sanity: image mapped at its preferred base (no ASLR)

GENGINE = 0x146762C
GWORLD = 0x146AF90
GISSERVER = 0x13A5380
GNAMES = 0x140D4D8
GOBJECTS = 0x144F7F0

# (address, original, patched, why)
PATCHES = [
    (0xC59A1F, "89357c533a01", "891d7c533a01", "regular game startup: GIsClient = 0 (dedicated, no viewport)"),
    (0x454E7A, "7404", "9090", "export filter: also load exports marked NeedsLoadForClient"),
    (0x468EBD, "7416", "9090", "linker load context: always include LoadForClient"),
    (0xBB57E1, "751a", "9090", "GFx movie lookup: always 'no movie'"),
    (0xBB5E58, "0f845f070000", "e96007000090", "GFx movie load: skip (needs a client viewport)"),
    (0xBE73B8, "7417", "9090", "QueryBasicProfile: only own profile unless GIsServer; the server asks for its players'"),
    (0xB7FEA8, "e863c00400", "e82397f8ff", "TcpNetDriver::InitListen: stubbed base call -> base InitConnect "
                                           "(loads NetConnectionClass, sets Notify)"),
    (0xC54961, "5368800000006a025353680000004068c8374901c705c43749",
     "c705c4374901010000008bac241c02000083cfffe9a8000000",
     "CreateMiniDump: skip .dmp/_FULL.dmp writes, keep .txt stack unwind"),
    (0xC54AE0, "7442", "eb42", "CreateMiniDump: never launch BLRCrashReporter.exe on headless nodes"),
    (0xBF8EE7, "0fb606", "31c090", "OnlineSubsystemPW::Init: force Region 0 (USWest) so BuildRegionTable uses patched hosts"),
]

# US West service host names the client logs in to (UTF-16 VA, room in characters); same table as the launcher's.
REGION_HOSTS = [
    (0x1239168, "auth.blwest1.perfectworld.com", 29),
    (0x12391A4, "store.blwest1.perfectworld.com", 31),
    (0x12391E4, "blwest1.perfectworld.com", 25),
    (0x1239218, "chat.blwest1.perfectworld.com", 31),
]
MAX_LOGIN_HOST = min(room for _, _, room in REGION_HOSTS)

TICK_SITE = 0xC56111  # FEngineLoop::Tick: mov eax,[edx+0x134] (GEngine->Tick)
TICK_SITE_ORIGINAL = bytes.fromhex("8b8234010000")
GENGINE_TICK_SLOT = 0x134

IAT_TIMEGETTIME = 0x10CBAAC
IAT_SLEEP = 0x10CB12C

UGAMEENGINE_EXEC = 0x71CB40  # thiscall on GEngine+0x3c (FExec): (const TCHAR* Cmd, FOutputDevice& Ar)
GENGINE_FEXEC = 0x3C
GENGINE_DLCMANAGER = 0x6F4
GENGINE_LASTURL = 0x638  # FURL; Port at +0x18
GENGINE_CREATE_NETDRIVER_SLOT = 0x18C
NETDRIVER_INITLISTEN_SLOT = 0x14C  # (FNetworkNotify*, FURL&, FString& Error)
NETDRIVER_NOTIFY = 0x54
NETDRIVER_OBJECT_NOTIFY = 0x40
NETDRIVER_MASTERMAP = 0x58
PACKAGEMAP_ADD_NET_PACKAGES = 0x4552C0  # thiscall on a UPackageMap: rebuilds List from every loaded package
FIND_FUNCTION_CHECKED = 0x488700  # thiscall (FName index, number, global)
PROCESS_EVENT_SLOT = 0x10C  # (UFunction* xor key, void* Parms, void* Result)
FUNCTION_KEY_TABLE, FUNCTION_KEY_INDEX = 0x144F7C4, 0x1378E7C
GET_WORLD_INFO = 0x9216D0  # thiscall on UWorld, (0)
WORLD_NETDRIVER = 0xD8
WORLD_NOTIFY = 0x3C
WORLD_PERSISTENT_LEVEL = 0x50
LEVEL_ACTORS = 0x3C
NET_OBJECT_NOTIFIES = 0x13C47B8  # UPackage::NetObjectNotifies TArray
TARRAY_PTR_ADD_ITEM = 0x88EFD0  # thiscall on TArray<void*>, (void* const& Item), ret 4
NM_DEDICATED_SERVER = 1

# Layout of the agent's block in the game process.
MAILBOX, TICKS, LAST_MS, PERIOD_MS = 0x0, 0x4, 0x8, 0xC
CAVE, NULL_DEVICE, JOB, JOB_DATA = 0x100, 0x200, 0x1000, 0x1800
BLOCK_SIZE = 0x10000
CODE_CAPACITY = JOB_DATA - JOB          # 0x800 bytes of job code before the job data
DATA_CAPACITY = BLOCK_SIZE - JOB_DATA   # 0xE800 bytes of job data before the end of the block
# Optional dedicated bot tick: private pages beyond the mailbox (code, two for the state, trace), never used for normal
# engine jobs.
BOT_ENABLED, BOT_TICK, BOT_STATE = 0x10, BLOCK_SIZE, 2 * BLOCK_SIZE
BOT_LOG, BOT_END = 4 * BLOCK_SIZE, 5 * BLOCK_SIZE
# The job of killer_aim.py, which has its own pages: its address, 0 while there is none, and the address of its state.
AIM_JOB, AIM_STATE = 0x14, 0x18


def _p(v: int) -> bytes:
    return struct.pack("<I", v & 0xFFFFFFFF)


class JobTimeout(Exception):
    pass


class JobCancelled(JobTimeout):
    """The owner asked to stop (`Engine.cancelled`): a waiting job gives up instead of running out its timeout."""


class Engine:
    """Patches, tick hook and game-thread jobs for one BLR.exe process."""

    def __init__(self, proc: Process, cancelled=lambda: False):
        self.proc = proc
        self.base = 0
        self._job_lock = threading.RLock()
        self.cancelled = cancelled   # polled by the waits in `run`; GameProcess passes its stop flag

    # setup (process still suspended)
    def patch(self, login_host: str = "") -> None:
        """Byte patches; with `login_host`, also points the four US West service names at it (instead of a hosts-file
        entry). Everything is checked first so a wrong exe is refused before anything is written."""
        for address, original, patched, _ in PATCHES:
            current = self.proc.read(address, len(original) // 2)
            if current != bytes.fromhex(original):
                raise RuntimeError(f"unexpected code at {address:#x} ({current.hex()}); not BLR.exe v1.40?")
        if login_host:
            if len(login_host) > MAX_LOGIN_HOST:
                raise RuntimeError(f"login host '{login_host}' is longer than {MAX_LOGIN_HOST} characters")
            for address, name, _ in REGION_HOSTS:
                if self.proc.read(address, len(name) * 2) != name.encode("utf-16-le"):
                    raise RuntimeError(f"unexpected host string at {address:#x}; not BLR.exe v1.40?")
        for address, original, patched, _ in PATCHES:
            self.proc.write(address, bytes.fromhex(patched))
        if login_host:
            for address, _, room in REGION_HOSTS:
                self.proc.write(address, login_host.encode("utf-16-le").ljust((room + 1) * 2, b"\0"))

    def install_hook(self, tick_rate: int, *, bots: bool = False) -> None:
        if self.proc.read(TICK_SITE, 6) != TICK_SITE_ORIGINAL:
            raise RuntimeError("tick site already patched")
        try:
            b = self.base = self.proc.alloc(BOT_END if bots else BLOCK_SIZE)
        except OSError:
            if not bots:
                raise
            logging.getLogger("blr_node").warning("Better Bots tick allocation failed; using stock")
            bots = False
            b = self.base = self.proc.alloc(BLOCK_SIZE)
        self.bot_slot = bots
        self.proc.write(b, struct.pack("<4I", 0, 0, 0, 1000 // tick_rate if tick_rate > 0 else 0))
        self.proc.write(b + CAVE, self._cave(b, bots))
        stubs = b + NULL_DEVICE + 0x40  # FOutputDevice: dtor(ret 4), Serialize(ret 8), Flush/TearDown(ret)
        self.proc.write(stubs, bytes.fromhex("c20400c20800c3"))
        vtable = b + NULL_DEVICE + 0x20
        self.proc.write(vtable, struct.pack("<8I", stubs, stubs + 3, *[stubs + 6] * 6))
        self.proc.write(b + NULL_DEVICE, _p(vtable) + bytes(12))
        self.proc.write(TICK_SITE, b"\xb8" + _p(b + CAVE) + b"\x90")  # mov eax, cave; nop -> call eax

    @staticmethod
    def _cave(b: int, bots: bool = False) -> bytes:
        """Runs at every GEngine->Tick with ecx = GEngine and the DeltaSeconds argument on the stack:
        frame limiter (timeGetTime/Sleep to PERIOD_MS), then the mailbox job, the jobs of the bots and of the killers' aim,
        then a jump to the real Tick."""
        limiter = (
            b"\xa1" + _p(b + PERIOD_MS) + b"\x85\xc0\x74\x2e"           # mov eax,[period]; test; jz +46
            + b"\x51\xff\x15" + _p(IAT_TIMEGETTIME)                      # push ecx; call [timeGetTime]
            + b"\x8b\xd0\x2b\x15" + _p(b + LAST_MS)                      # mov edx,eax; sub edx,[last]
            + b"\x8b\x0d" + _p(b + PERIOD_MS) + b"\x3b\xd1\x73\x0f"      # mov ecx,[period]; cmp edx,ecx; jae +15
            + b"\x2b\xca\x51\xff\x15" + _p(IAT_SLEEP)                    # sub ecx,edx; push ecx; call [Sleep]
            + b"\xff\x15" + _p(IAT_TIMEGETTIME)                          # call [timeGetTime]
            + b"\xa3" + _p(b + LAST_MS) + b"\x59")                       # mov [last],eax; pop ecx
        job = (
            b"\xa1" + _p(b + MAILBOX) + b"\x85\xc0\x74\x0e"              # mov eax,[mailbox]; test; jz +14
            + b"\x60\xff\xd0"                                            # pushad; call eax
            + b"\xc7\x05" + _p(b + MAILBOX) + _p(0) + b"\x61")           # mov [mailbox],0; popad
        tail = (b"\xff\x05" + _p(b + TICKS)                              # inc [ticks]
                + b"\x8b\x11\xff\xa2" + _p(GENGINE_TICK_SLOT))           # mov edx,[ecx]; jmp [edx+0x134]
        ai = b""
        if bots:
            # Game thread, between frames. The dedicated tick has its own state, no mailbox/data overlap.
            tick = (b"\x60\x68" + _p(b + BOT_STATE)                       # pushad; push BotState*
                    + b"\xb8" + _p(b + BOT_TICK) + b"\xff\xd0"           # BetterBotsTick(state)
                    + b"\x83\xc4\x04\x61")                               # pop arg; popad
            ai = b"\x83\x3d" + _p(b + BOT_ENABLED) + b"\x00\x74" + bytes([len(tick)]) + tick
        aim = (b"\xa1" + _p(b + AIM_JOB) + b"\x85\xc0\x74\x0d"          # mov eax,[aim_job]; test; jz +13
               + b"\x60\xff\x35" + _p(b + AIM_STATE)                    # pushad; push [aim_state]
               + b"\xff\xd0\x83\xc4\x04\x61")                           # call eax; pop arg; popad
        return limiter + job + ai + aim + tail

    # state
    def ticks(self) -> int:
        return self.proc.u32(self.base + TICKS)

    def gengine(self) -> int:
        return self.proc.u32(GENGINE)

    def gworld(self) -> int:
        return self.proc.u32(GWORLD)

    def net_driver(self) -> int:
        world = self.gworld()
        return self.proc.u32(world + WORLD_NETDRIVER) if world else 0

    def world_info(self) -> int:
        world = self.gworld()
        level = self.proc.u32(world + WORLD_PERSISTENT_LEVEL) if world else 0
        actors = self.proc.u32(level + LEVEL_ACTORS) if level else 0
        return self.proc.u32(actors) if actors else 0

    # jobs
    @contextlib.contextmanager
    def _exclusive(self, end: float):
        """The job block (code + data) is one shared area: a whole operation, from preparing its data to reading its
        result, must not interleave with another thread's. Re-entrant, so `call_event` can hold it around `run`."""
        while not self._job_lock.acquire(timeout=0.1):
            if self.cancelled():
                raise JobCancelled("stopping")
            if time.time() > end:
                raise JobTimeout("another job is still using the job block")
        try:
            yield
        finally:
            self._job_lock.release()

    def run(self, code: bytes, data: bytes = b"", timeout: float = 30.0, prepare=None) -> None:
        """Runs `code` (a cdecl function without arguments, ending in ret) on the game thread at the next tick.
        `prepare` (optional) is called once the previous job has finished, right before the job is written: use it
        for anything that touches the shared job data or game state the job reads (it must not run earlier, or it
        corrupts a job that is still executing)."""
        if len(code) > CODE_CAPACITY:
            raise ValueError(f"job code is {len(code)} bytes, the block has room for {CODE_CAPACITY}")
        if len(data) > DATA_CAPACITY:
            raise ValueError(f"job data is {len(data)} bytes, the block has room for {DATA_CAPACITY}")
        b = self.base
        end = time.time() + timeout
        with self._exclusive(end):
            while self.proc.u32(b + MAILBOX):
                if self.cancelled():
                    raise JobCancelled("stopping")
                if time.time() > end or not self.proc.alive():
                    raise JobTimeout("previous job still pending")
                time.sleep(0.01)
            if prepare:
                prepare()
            if data:
                self.proc.write(b + JOB_DATA, data)
            self.proc.write(b + JOB, code)
            self.proc.write(b + MAILBOX, _p(b + JOB))
            while self.proc.u32(b + MAILBOX):
                if self.cancelled() or time.time() > end or not self.proc.alive():
                    # Withdraw the job: a mailbox entry left behind would run whenever the game thread comes back,
                    # long after the caller gave up and possibly after the job block was reused.
                    try:
                        self.proc.write(b + MAILBOX, _p(0))
                    except OSError:
                        pass
                    if self.cancelled():
                        raise JobCancelled("stopping")
                    raise JobTimeout("game thread did not run the job")
                time.sleep(0.02)

    def write_all(self, writes: list[tuple[int, bytes]]) -> None:
        """Writes (address, bytes) pairs on the game thread: no script or function runs between two of them, or while
        one is half written."""
        code, data = b"", b""
        for address, new in writes:
            code += (b"\xbe" + _p(self.base + JOB_DATA + len(data)) + b"\xbf" + _p(address)   # esi, edi
                     + b"\xb9" + _p(len(new)) + b"\xf3\xa4")                                  # ecx, rep movsb
            data += new
        self.run(b"\x56\x57\xfc" + code + b"\x5f\x5e\xc3", data)

    def mark_dedicated(self) -> bool:
        """WorldInfo.NetMode = dedicated. `open` runs InitGame, which only skips the pregame lobby when this is
        already set, and `listen()` writes it too late (after that InitGame)."""
        info = self.world_info()
        if not info:
            return False
        self.proc.write(info + 0x418, bytes([NM_DEDICATED_SERVER]))
        return True

    def mark_server(self) -> None:
        """GIsServer = 1. The shipping build never sets it without the `server` commandlet, and without it
        FEngineLoop::Tick never calls UWorld::UpdateLevelStreaming (only the viewport does): the streaming
        sublevels with the spawn points and navigation never load and nobody can spawn."""
        self.proc.write(GISSERVER, _p(1))

    def exec(self, command: str) -> None:
        """UGameEngine::Exec(command, null output device), e.g. 'open HeloDeck?Game=...'."""
        b = self.base
        code = (b"\x68" + _p(b + NULL_DEVICE) + b"\x68" + _p(b + JOB_DATA)
                + b"\x8b\x0d" + _p(GENGINE) + b"\x83\xc1" + bytes([GENGINE_FEXEC])
                + b"\xb8" + _p(UGAMEENGINE_EXEC) + b"\xff\xd0\xc3")
        self.run(code, command.encode("utf-16-le") + b"\0\0", timeout=120)

    def call_event(self, target: bytes, name_index: int, params: bytes = b"", timeout: float = 90.0) -> bytes:
        """ProcessEvent(FindFunctionChecked(name), params) on the object that `target` code leaves in esi.
        Returns the params block afterwards (out values / return value)."""
        b = self.base
        if params:
            push_parms = (
                b"\xb8" + _p(b + JOB_DATA)
                + b"\x8b\x0d\xc8\xf7\x44\x01"      # mov ecx, [0x144f7c8] (PARMS_KEY_TABLE)
                + b"\x8b\x15\x80\x8e\x37\x01"      # mov edx, [0x1378e80] (PARMS_KEY_INDEX)
                + b"\x33\x04\x91"                  # xor eax, [ecx+edx*4]
                + b"\x50"                          # push enc_parms
            )
        else:
            push_parms = b"\x6a\x00"               # push 0
        body = (b"\x6a\x00" + push_parms                                   # push Result=0; push enc_parms
                + b"\x6a\x00\x6a\x00\x68" + _p(name_index)                 # FindFunctionChecked(name, 0, 0)
                + b"\x8b\xce\xb8" + _p(FIND_FUNCTION_CHECKED) + b"\xff\xd0"
                + b"\x8b\x0d" + _p(FUNCTION_KEY_TABLE) + b"\x8b\x15" + _p(FUNCTION_KEY_INDEX)
                + b"\x33\x04\x91"                                          # xor eax,[ecx+edx*4]
                + b"\x50\x8b\xce\x8b\x16\xff\x92" + _p(PROCESS_EVENT_SLOT)  # ProcessEvent(func, parms, 0)
                + b"\x5e\xc3")                                             # pop esi; ret
        code = b"\x56" + target + b"\x85\xf6\x75\x02\x5e\xc3" + body       # push esi; ...; if !esi return
        with self._exclusive(time.time() + timeout + 10):   # the result is read from the shared block: keep others out until then
            self.run(code, params, timeout=timeout)
            return self.proc.read(b + JOB_DATA, len(params)) if params else b""

    def refresh_dlc(self, name_index: int) -> None:
        target = b"\xa1" + _p(GENGINE) + b"\x8b\xb0" + _p(GENGINE_DLCMANAGER)  # esi = GEngine->DLCManager
        self.call_event(target, name_index)

    def call_on_game(self, name_index: int, game_offset: int, params: bytes = b"") -> bytes:
        """Calls a script function of WorldInfo.Game (e.g. the FoxGame functions the server runs for a player)."""
        target = (b"\x6a\x00\x8b\x0d" + _p(GWORLD) + b"\xb8" + _p(GET_WORLD_INFO) + b"\xff\xd0"
                  + b"\x8b\xb0" + _p(game_offset))                                  # esi = WorldInfo->Game
        return self.call_event(target, name_index, params)

    def call_on_world_field(self, field_offset: int, name_index: int, params: bytes = b"") -> bytes:
        """ProcessEvent on the object at WorldInfo + field_offset (the GRI, the GameInfo, ...)."""
        target = (b"\x6a\x00\x8b\x0d" + _p(GWORLD) + b"\xb8" + _p(GET_WORLD_INFO) + b"\xff\xd0"
                  + b"\x8b\xb0" + _p(field_offset))
        return self.call_event(target, name_index, params)

    def login_server(self, game_offset: int, online_sub_offset: int, user: str, password: str) -> bool:
        """WorldInfo.Game.OnlineSub->Login(0, user, password): the game server logs in to the Main Server like a
        client, so its online subsystem can read the inventories, loadouts and profiles of the players it hosts.
        (The stock AutoLogin finds no credentials on a dedicated server, and Login is native, so ProcessEvent
        cannot pass it arguments; this calls the virtual its exec function calls.)"""
        b = self.base
        text = lambda s: s.encode("utf-16-le") + b"\0\0"
        user_b, pass_b = text(user), text(password)
        name_fs, pass_fs, result, strings = b + JOB_DATA, b + JOB_DATA + 0x0C, b + JOB_DATA + 0x20, b + JOB_DATA + 0x40
        data = (_p(strings) + _p(len(user) + 1) * 2                                   # FString LoginName
                + _p(strings + len(user_b)) + _p(len(password) + 1) * 2)              # FString Password
        data = data.ljust(0x40, b"\0") + user_b + pass_b
        body = (b"\x6a\x00" + b"\x68" + _p(pass_fs) + b"\x68" + _p(name_fs) + b"\x6a\x00"  # Login(0, &name, &pass, 0)
                + b"\x8b\xce\x8b\x01\xff\x90" + _p(0x160)
                + b"\xa3" + _p(result))
        code = (b"\x56" + b"\x6a\x00\x8b\x0d" + _p(GWORLD) + b"\xb8" + _p(GET_WORLD_INFO) + b"\xff\xd0"
                + b"\x8b\xb0" + _p(game_offset)                                       # esi = WorldInfo->Game
                + b"\x85\xf6\x74\x06\x8b\xb6" + _p(online_sub_offset)                 # esi = Game->OnlineSub
                + b"\xc7\x05" + _p(result) + _p(0)
                + b"\x85\xf6\x74" + bytes([len(body)]) + body + b"\x5e\xc3")
        with self._exclusive(time.time() + 60):
            self.run(code, data)
            return bool(self.proc.u32(result))

    def listen(self, port: int) -> None:
        """What UWorld::Listen would do: CreateNetDriver, InitListen on LastURL (with our port), attach the driver to
        GWorld, NetMode = dedicated, register with UPackage::NetObjectNotifies."""
        b = self.base
        result, notify_slot, error = b + JOB_DATA, b + JOB_DATA + 0x08, b + JOB_DATA + 0x10

        def prepare() -> None:   # runs after any earlier job has finished (see `run`), not before
            self.proc.write(result, bytes(0x20))
            self.proc.write(self.gengine() + GENGINE_LASTURL + 0x18, _p(port))

        ret = lambda code: b"\xc7\x05" + _p(result) + _p(code) + b"\x5e\xc3"  # [result]=code; pop esi; ret
        c = b"\x56"
        c += b"\x8b\x0d" + _p(GENGINE) + b"\x8b\x01\xff\x90" + _p(GENGINE_CREATE_NETDRIVER_SLOT)
        c += b"\x85\xc0\x75\x0c" + ret(2) + b"\x8b\xf0"
        c += b"\x68" + _p(error)
        c += b"\xa1" + _p(GENGINE) + b"\x05" + _p(GENGINE_LASTURL) + b"\x50"
        c += b"\xa1" + _p(GWORLD) + b"\x83\xc0" + bytes([WORLD_NOTIFY]) + b"\x50"
        c += b"\x8b\xce\x8b\x06\xff\x90" + _p(NETDRIVER_INITLISTEN_SLOT)
        c += b"\x85\xc0\x75\x0c" + ret(3)
        c += b"\x8b\x0d" + _p(GWORLD) + b"\x89\xb1" + _p(WORLD_NETDRIVER)
        c += b"\x8d\x41" + bytes([WORLD_NOTIFY]) + b"\x89\x46" + bytes([NETDRIVER_NOTIFY])
        c += b"\x6a\x00\x8b\x0d" + _p(GWORLD) + b"\xb8" + _p(GET_WORLD_INFO) + b"\xff\xd0"
        c += b"\xc6\x80" + _p(0x418) + bytes([NM_DEDICATED_SERVER])          # WorldInfo.NetMode
        # NetDriver->MasterMap->AddNetPackages(): lists every loaded package (and runs Compute). Without it the
        # server's PackageMap supports nothing, so no actor ever replicates and clients sit on the loading screen.
        c += b"\x8b\x4e" + bytes([NETDRIVER_MASTERMAP]) + b"\xb8" + _p(PACKAGEMAP_ADD_NET_PACKAGES) + b"\xff\xd0"
        # UPackage::NetObjectNotifies.AddItem(&NetDriver->ObjectNotify): allocates/grows the empty boot TArray via
        # appRealloc so streamed map packages trigger NotifyNetPackageAdded on MasterMap and live UNetConnections.
        c += b"\x8d\x46" + bytes([NETDRIVER_OBJECT_NOTIFY])                   # lea eax, [esi + 0x40]
        c += b"\xa3" + _p(notify_slot)                                        # mov [notify_slot], eax
        c += b"\x68" + _p(notify_slot)                                        # push notify_slot (&item)
        c += b"\xb9" + _p(NET_OBJECT_NOTIFIES)                                # mov ecx, 0x13C47B8
        c += b"\xb8" + _p(TARRAY_PTR_ADD_ITEM) + b"\xff\xd0"                  # call TArray<void*>::AddItem
        c += ret(1)
        with self._exclusive(time.time() + 60):
            self.run(c, prepare=prepare)
            code = self.proc.u32(result)
            if code != 1:
                raise RuntimeError(f"listen on port {port} failed ({code}) {self.proc.fstring(error)}".strip())
