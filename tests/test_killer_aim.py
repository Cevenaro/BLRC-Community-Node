"""The job that sends the killer's aim to the killcam: its build, its place in the tick, its start, and a made up world.

The world (killer_aim_world.c) needs i686-w64-mingw32-gcc, on Linux also BLR_AIM_TEST_RUN with the command that starts a
Windows program, such as wine. Everything else runs on Linux and Windows without the game."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import blr_node.game  # noqa: E402
from blr_node import config as config_mod  # noqa: E402
from blr_node.clientpack import KNOWN_EXE_SHA256  # noqa: E402

if sys.platform == "win32":
    from blr_node.game import engine, killer_aim, uobject
    from test_runtime import RunGame, RuntimeBase
else:   # win32.py needs Windows. The other tests must not find this one in its place
    with (patch.dict(sys.modules, {"blr_node.game.win32": SimpleNamespace(Process=object)}),
          patch.dict(vars(blr_node.game))):
        from blr_node.game import engine, killer_aim, uobject
from blr_node.game.aim import build  # noqa: E402

AIM = ROOT / "blr_node" / "game" / "aim"
bundle = killer_aim.bundle
GCC = "i686-w64-mingw32-gcc"
RUN = [] if sys.platform == "win32" else shlex.split(os.environ.get("BLR_AIM_TEST_RUN", ""))
BASE, BLOCK = 0x50000000, 0x60000000
# mov eax,[base+14h]; test eax,eax; jz +13; pushad; push [base+18h]; call eax; add esp,4; popad
CALL = bytes.fromhex("a114000050 85c0 740d 60 ff3518000050 ffd0 83c404 61")
TAIL = bytes.fromhex("ff0504000050 8b11 ffa234010000")   # inc [ticks]; mov edx,[ecx]; jmp [edx+134h]


class TickTests(unittest.TestCase):
    def test_the_tick_calls_the_job_after_everything_else(self):
        self.assertEqual(len(CALL), 22)
        for bots, size in ((False, 114), (True, 140)):
            cave = engine.Engine._cave(BASE, bots)
            self.assertEqual(len(cave), size)
            self.assertLessEqual(engine.CAVE + len(cave), engine.NULL_DEVICE)
            self.assertTrue(cave.endswith(CALL + TAIL))
            self.assertEqual(cave.count(CALL), 1)
        # without a job the jump goes over the call, to the tail
        self.assertEqual(CALL.index(b"\x74\x0d") + 2 + 0x0D, len(CALL))

    def test_the_rest_of_the_tick_is_as_before(self):
        for bots, digest in ((False, "4338018c1abf59e80320e83e9d3e0493fdad4537d236f35f4a631a71a6488c9e"),
                             (True, "f2a771cf3049056dc0140d35e9d438d161bff6ca36f86e4166f690b0856f07f7")):
            cave = engine.Engine._cave(BASE, bots)
            self.assertEqual(hashlib.sha256(cave.replace(CALL, b"")).hexdigest(), digest)

    def test_the_two_fields_are_free_and_empty(self):
        proc = Memory()
        for bots in (False, True):
            proc.writes.clear()
            proc.put(engine.TICK_SITE, engine.TICK_SITE_ORIGINAL)
            agent = engine.Engine(proc)
            agent.install_hook(30, bots=bots)
            for field in (engine.AIM_JOB, engine.AIM_STATE):
                at = agent.base + field
                self.assertFalse([w for w in proc.writes if w[0] < at + 4 and at < w[0] + len(w[1])])
        fields = [engine.MAILBOX, engine.TICKS, engine.LAST_MS, engine.PERIOD_MS, engine.BOT_ENABLED,
                  engine.AIM_JOB, engine.AIM_STATE]
        self.assertEqual(fields, list(range(0, 0x1C, 4)))


class PackageTests(unittest.TestCase):
    def test_the_package_is_what_was_built_from_the_source(self):
        payload = bundle.load_package()
        digest = hashlib.sha256(payload).hexdigest()
        self.assertEqual(digest, bundle.PAYLOAD_SHA256)
        self.assertEqual(digest, (AIM / "killer_aim.sha256").read_text("ascii").strip())
        self.assertEqual(build.source_sha256(), bundle.SOURCE_SHA256, "run blr_node/game/aim/build.py")

    def test_a_damaged_package_is_refused(self):
        other = base64.b64encode(zlib.compress(b"\0" + bundle.load_package()[1:])).decode()
        with patch.object(bundle, "_PAYLOAD_B64", other), self.assertRaisesRegex(ValueError, "checksum"):
            killer_aim._job(BLOCK)
        job = b"\xe9" + bytes(40)
        for wrong in (struct.pack("<H", 0) + b"\x90" + job, struct.pack("<H", 0) + job[:16],
                      struct.pack("<H", 0) + job + bytes(killer_aim.CODE_SIZE),
                      struct.pack("<HH", 1, 20) + job, struct.pack("<HH", 1, 20) + job[:20] + b"\xff\0\0\0" + job[24:]):
            with patch.object(bundle, "load_package", return_value=wrong), self.assertRaisesRegex(ValueError, "invalid"):
                killer_aim._job(BLOCK)

    def test_references_follow_the_address_of_the_job(self):
        payload = bundle.load_package()
        count, = struct.unpack_from("<H", payload)
        places = struct.unpack_from(f"<{count}H", payload, 2)
        first, second = killer_aim._job(BLOCK), killer_aim._job(BLOCK + 0x12340000)
        self.assertEqual(len(first), len(payload) - 2 - 2 * count)
        self.assertGreater(count, 0)
        self.assertEqual(sorted(set(places)), list(places))
        for place in places:
            target, = struct.unpack_from("<I", first, place)
            self.assertTrue(BLOCK + 16 <= target < BLOCK + len(first), hex(place))
            self.assertEqual(struct.unpack_from("<I", second, place)[0], target + 0x12340000)
        rest = bytearray(first), bytearray(second)
        for job in rest:
            for place in places:
                job[place:place + 4] = bytes(4)
        self.assertEqual(*rest)
        start = struct.unpack_from("<i", first, 1)[0] + 5   # the jump at the first byte
        self.assertTrue(16 <= start < len(first))

    def test_python_and_c_agree(self):
        source = (AIM / "killer_aim.c").read_text("utf-8")
        for name, value in (("AIM_ABI", killer_aim.ABI), ("AIM_STATE_SIZE", killer_aim.STATE_SIZE),
                            ("AIM_PROCESS_INTERNAL", killer_aim.PROCESS_INTERNAL)):
            self.assertEqual(int(re.search(rf"#define {name}\s+(0x\w+?)u\b", source)[1], 16), value)
        head = re.search(r"typedef struct AimState \{(.*?)Aim32 ticks;", source, re.S)[1]
        self.assertEqual(re.findall(r"(\w+(?:\[4\])?);", head), ["abi", "on", "ask", "send", "thunk", "hooked", "stats[4]"])
        self.assertEqual(killer_aim.STATS, 6 * 4)
        self.assertEqual(killer_aim.EXE_SHA256, KNOWN_EXE_SHA256)
        self.assertEqual(engine.PROCESS_EVENT_SLOT, 0x10C)
        self.assertIn(f"AIM_GLOBAL(Aim32*, {engine.FUNCTION_KEY_TABLE:#x})[AIM_GLOBAL(Aim32, {engine.FUNCTION_KEY_INDEX:#x})]",
                      source)
        self.assertIn(f"AIM_GLOBAL(void*, {engine.GWORLD:#x})", source)

    @unittest.skipUnless(build.has_compiler() and importlib.util.find_spec("pefile"),
                         f"needs clang and lld-link {build.CLANG_VERSION} and pefile")
    def test_a_new_build_gives_the_same_bytes(self):
        self.assertEqual(build.package(), bundle.load_package())


class Memory:
    """The memory of a game, with everything that is written to it in order."""

    def __init__(self):
        self.bytes: dict[int, int] = {}
        self.writes: list[tuple[int, bytes]] = []
        self.allocated: list[int] = []

    def put(self, address: int, data: bytes) -> None:
        self.bytes.update(enumerate(data, address))

    def put32(self, address: int, value: int) -> None:
        self.put(address, struct.pack("<I", value))

    def read(self, address: int, size: int) -> bytes:
        return bytes(self.bytes.get(address + i, 0) for i in range(size))

    def write(self, address: int, data: bytes) -> None:
        self.writes.append((address, data))
        self.put(address, data)

    def alloc(self, size: int) -> int:
        self.allocated.append(size)
        return BLOCK

    def u32(self, address: int) -> int:
        return struct.unpack("<I", self.read(address, 4))[0]

    def i32(self, address: int) -> int:
        return struct.unpack("<i", self.read(address, 4))[0]


class StartTests(unittest.TestCase):
    WORLD, LEVEL, ACTORS, INFO, GAME = 0x10000, 0x11000, 0x12000, 0x13000, 0x14000
    FOX_PC, PLAYER, ASK, SEND, OTHER = 0x15000, 0x16000, 0x17000, 0x18000, 0x19000

    def setUp(self):
        proc = self.proc = Memory()
        names = ["None", "FoxPC", "PlayerController", "ServerMutate", "ClientPlayActorFaceFXAnim", "Other"]
        proc.put(engine.GNAMES, struct.pack("<II", 0x20000, len(names)))
        for i, name in enumerate(names):
            proc.put32(0x20000 + 4 * i, 0x21000 + 0x100 * i)
            proc.put(0x21010 + 0x100 * i, name.encode())
        for address, value in (
                (engine.GWORLD, self.WORLD), (self.WORLD + engine.WORLD_PERSISTENT_LEVEL, self.LEVEL),
                (self.LEVEL + engine.LEVEL_ACTORS, self.ACTORS), (self.ACTORS, self.INFO),
                (self.INFO + 0x440, self.GAME), (self.GAME + 0x294, self.FOX_PC),
                (self.FOX_PC + uobject.NAME, 1), (self.FOX_PC + 0x48, self.PLAYER),
                (self.PLAYER + uobject.NAME, 2), (self.PLAYER + 0x4C, self.OTHER),
                (self.OTHER + uobject.NAME, 5), (self.OTHER + 0x3C, self.ASK),
                (self.ASK + uobject.NAME, 3), (self.ASK + 0x3C, self.SEND), (self.SEND + uobject.NAME, 4),
                (self.ASK + 0x84, 0x2200C2), (self.ASK + 0x94, 0x000C0003), (self.ASK + 0xA0, 0x445EF0),
                (self.SEND + 0x84, 0x10201C2), (self.SEND + 0x94, 0x00280009), (self.SEND + 0xA0, 0x445EF0)):
            proc.put32(address, value)
        self.engine = engine.Engine(proc)
        self.engine.base = BASE
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.exe = Path(folder.name) / "BLR.exe"
        self.exe.write_bytes(b"stock")
        known = patch.object(killer_aim, "EXE_SHA256", hashlib.sha256(b"stock").hexdigest())
        known.start()
        self.addCleanup(known.stop)

    def start(self):
        return killer_aim.KillerAim(self.engine, self.exe, uobject.Objects(self.proc))

    def refused(self, text: str):
        with self.assertRaisesRegex(RuntimeError, text):
            self.start()
        self.assertEqual((self.proc.writes, self.proc.allocated), ([], []))

    def test_the_address_of_the_job_is_written_last(self):
        aim = self.start()
        state = BLOCK + 0x2000
        self.assertEqual(self.proc.allocated, [0x2000 + 0x4C000 + 0x100])
        self.assertEqual(self.proc.writes, [
            (BLOCK, killer_aim._job(BLOCK)),
            (state, struct.pack("<5I", 0x140A1302, 1, self.ASK, self.SEND, state + 0x4C000)),
            (BASE + 0x18, struct.pack("<I", state)),
            (BASE + 0x14, struct.pack("<I", BLOCK))])
        self.assertEqual(aim.stats(), {"asked": 0, "deaths": 0, "messages": 0, "characters": 0})
        self.proc.put(state + 0x18, struct.pack("<4I", 5, 2, 8, 2400))
        self.assertEqual(aim.stats(), {"asked": 5, "deaths": 2, "messages": 8, "characters": 2400})

    def test_functions_that_are_not_as_expected_change_nothing(self):
        for address, value, name in (
                (self.ASK + 0x84, 0x2200C3, "ServerMutate"), (self.ASK + 0x94, 0x00100003, "ServerMutate"),
                (self.ASK + 0xA0, BLOCK, "ServerMutate"), (self.ASK + uobject.NAME, 5, "ServerMutate"),
                (self.SEND + 0x84, 0x2200C2, "ClientPlayActorFaceFXAnim"),
                (self.SEND + 0x94, 0x00240009, "ClientPlayActorFaceFXAnim"),
                (self.ASK + 0x3C, 0, "ClientPlayActorFaceFXAnim"),
                (self.PLAYER + 0x4C, 0, "ClientPlayActorFaceFXAnim, ServerMutate"),
                (self.FOX_PC + 0x48, 0, "ClientPlayActorFaceFXAnim, ServerMutate"),
                (self.FOX_PC + 0x48, self.FOX_PC, "ClientPlayActorFaceFXAnim, ServerMutate"),
                (self.OTHER + 0x3C, self.OTHER, "ClientPlayActorFaceFXAnim, ServerMutate"),
                (self.GAME + 0x294, 0, "ClientPlayActorFaceFXAnim, ServerMutate"),
                (engine.GWORLD, 0, "ClientPlayActorFaceFXAnim, ServerMutate")):
            with self.subTest(hex(address)):
                before = self.proc.u32(address)
                self.proc.put32(address, value)
                self.refused(f"functions not as expected: {name}$")
                self.proc.put32(address, before)

    def test_another_game_changes_nothing(self):
        self.exe.write_bytes(b"patched")
        self.refused("stock v1.40")


@unittest.skipUnless(sys.platform == "win32", "Win32 node runtime")
class ProcessTests(unittest.TestCase):
    def setUp(self):
        from blr_node.game import process
        self.process = process
        self.steps: list[str] = []
        self.stats = [{"asked": 2, "deaths": 3, "messages": 11, "characters": 4000}]
        self.runtime = patch.object(killer_aim, "KillerAim", side_effect=self.runtime_start)
        self.factory = self.runtime.start()
        self.addCleanup(self.runtime.stop)

    def runtime_start(self, *_):
        self.steps.append("aim")
        return Mock(**{"stats.side_effect": self.stats})

    def game(self):
        return self.process.GameProcess(Path("BLR.exe"), 7777, "FoxEntry?Game=x", "", 30, Path("layout.json"),
                                        bot_difficulty="hard")

    def boot(self, game):
        """The real order of a boot. Every step of it only leaves its name."""
        def step(name):
            def run(*_, **__):
                self.steps.append(name)
                return True
            return run
        own = ("_boot", "_start_killer_aim")
        methods = {name: step(name) for name, value in vars(self.process.GameProcess).items()
                   if callable(value) and not name.startswith("__") and name not in own}
        objects = Mock()
        objects.return_value.outer_name.return_value = "FoxEntry"
        agent = Mock()
        agent.return_value.ticks.return_value = 30
        with (patch.multiple(self.process.GameProcess, **methods), patch.multiple(self.process, Objects=objects, Engine=agent),
              patch.object(self.process.Process, "launch_suspended"), patch.object(self.process.Layout, "resolve"),
              patch.object(self.process.time, "sleep")):
            game._boot(0.0)
        return agent.return_value, objects.return_value

    def test_it_is_the_last_step_of_a_boot(self):
        game = self.game()
        agent, objects = self.boot(game)
        self.assertEqual(self.steps[-3:], ["_enter_entry_flow", "set_bot_difficulty", "aim"])
        self.factory.assert_called_once_with(agent, Path("BLR.exe"), objects)
        self.assertIsNotNone(game._aim)
        with self.assertLogs("blr_node", level="INFO") as logs:
            game._terminate()
        self.assertEqual([r.getMessage() for r in logs.records],
                         ["port 7777: killcam, asked 2, deaths 3, messages 11, characters 4000"])
        self.assertIsNone(game._aim)

    def test_nothing_to_tell_at_the_end(self):
        for self.stats in ([{"asked": 0}], OSError("ReadProcessMemory failed"), struct.error("unpack")):
            game = self.game()
            self.boot(game)
            with self.assertNoLogs("blr_node"):
                game._terminate()
            self.assertIsNone(game.proc)

    def test_switched_off(self):
        game = self.game()
        game.killer_aim = False
        self.boot(game)
        self.assertEqual(self.steps[-1], "set_bot_difficulty")
        self.factory.assert_not_called()
        self.assertIsNone(game._aim)

    def test_a_failure_is_one_line_in_the_log(self):
        for error in (RuntimeError("functions not as expected: ServerMutate"), OSError("VirtualAllocEx failed"),
                      ValueError("killer aim build checksum mismatch"), struct.error("unpack")):
            self.factory.side_effect = error
            game = self.game()
            with self.assertLogs("blr_node", level="WARNING") as logs:
                self.boot(game)
            self.assertEqual([r.getMessage() for r in logs.records],
                             [f"port 7777: the killcam does not get the killer's aim: {error}"])
            self.assertIsNone(game._aim)


if sys.platform == "win32":
    class SupervisorTests(RuntimeBase):
        async def test_the_setting_is_there_before_the_boot(self):
            seen = []

            class Game(RunGame):
                def __init__(self, *args, bot_difficulty):
                    super().__init__(*args)

                def boot(self, timeout):
                    seen.append(self.killer_aim)

            self.sup.game_factory = Game
            for on in (True, False):
                self.cfg.killcam_aim = on
                await self.sup.start(self.spec(f"aim {on}"))
            self.assertEqual(seen, [True, False])


class ConfigTests(unittest.TestCase):
    def test_on_unless_switched_off(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            for text, on in (("", True), ("[game]\ntick_rate = 30\n", True), ("[game]\nkillcam_aim = true\n", True),
                             ("[game]\nkillcam_aim = false\n", False)):
                path.write_text(text, encoding="utf-8")
                self.assertIs(config_mod.load(path).killcam_aim, on, text)
        self.assertRegex((ROOT / "config.example.toml").read_text("utf-8"), r"(?m)^killcam_aim = true ")


@unittest.skipUnless(shutil.which(GCC) and (RUN or sys.platform == "win32"), f"needs {GCC}, on Linux also BLR_AIM_TEST_RUN")
class WorldTests(unittest.TestCase):
    def test_players_in_a_made_up_world(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([GCC, "-O1", "-static", "-Wl,--image-base=0x400000", "-Wl,--disable-dynamicbase",
                            str(ROOT / "tests" / "killer_aim_world.c"), "-o", "world.exe"], cwd=folder, check=True)
            (Path(folder) / "job.bin").write_bytes(killer_aim._job(0x30000000))
            result = subprocess.run([*RUN, str(Path(folder) / "world.exe"), "job.bin"], cwd=folder, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(" 0 failed", result.stdout)


if __name__ == "__main__":
    unittest.main()
