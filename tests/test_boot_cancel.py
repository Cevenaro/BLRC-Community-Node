"""F10: stopping a game server while it boots. Deterministic fakes, no BLR.exe.

Part 1 drives the real `GameProcess.boot/stop` against a fake Process/Engine and stops it at every boot phase.
Part 2 drives the real `Supervisor` against a fake game whose boot blocks in a worker thread.
Run: python -m unittest discover -s tests
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node import config as config_mod  # noqa: E402
from blr_node.game import process as process_mod  # noqa: E402
from blr_node.game.process import BootCancelled, GameProcess  # noqa: E402
from blr_node.supervisor import Supervisor  # noqa: E402


class Gate:
    """Lets a fake step announce that it is running and wait until the test releases it."""

    def __init__(self):
        self.reached, self.release = threading.Event(), threading.Event()

    def pass_through(self, timeout=10):
        self.reached.set()
        if not self.release.wait(timeout):
            raise AssertionError("gate was never released")


class World:
    """Everything the fakes record."""

    def __init__(self):
        self.gates: dict[str, Gate] = {}
        self.launched = 0
        self.procs: list["FakeProc"] = []
        self.log: list[str] = []

    def gate(self, name: str) -> Gate:
        return self.gates.setdefault(name, Gate())

    def step(self, name: str) -> None:
        self.log.append(name)
        if name in self.gates:
            self.gates[name].pass_through()


class FakeProc:
    def __init__(self, world: World):
        self.world, self.pid = world, 4000 + len(world.procs)
        self.terminated = self.closed = self.resumed = 0
        self.running = True
        world.procs.append(self)

    def resume(self):
        assert not self.closed, "resume on a closed handle"
        self.resumed += 1
        self.world.step("resumed")

    def terminate(self):
        self.terminated += 1
        self.running = False

    def close(self):
        self.closed += 1

    def alive(self):
        return self.running and not self.closed

    def exit_code(self):
        return None if self.running else 0


class FakeEngine:
    def __init__(self, proc, cancelled=lambda: False):
        self.proc, self.cancelled = proc, cancelled

    def patch(self, login_host=""):
        assert not self.proc.closed, "patch on a closed handle"
        self.proc.world.step("patch")

    def install_hook(self, tick_rate):
        assert not self.proc.closed, "install_hook on a closed handle"
        self.proc.world.step("hook")

    def gengine(self):
        return 0   # never finishes starting: the boot sits in its wait loop

    def ticks(self):
        return 0


def make_game(world: World) -> GameProcess:
    return GameProcess(Path("BLR.exe"), 7777, "OffShore?Game=x", "-unattended", 30, Path("layout.json"))


class GameProcessCancelTests(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.launched_args: list[str] = []
        world = self.world
        launched_args = self.launched_args

        def launch_suspended(exe, args, cwd):
            world.launched += 1
            launched_args.append(args)
            world.step("launch")
            return FakeProc(world)

        self.patches = [
            unittest.mock.patch.object(process_mod.Process, "launch_suspended", staticmethod(launch_suspended)),
            unittest.mock.patch.object(process_mod, "Engine", FakeEngine)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def run_boot(self, game):
        result = {}

        def work():
            try:
                game.boot(timeout=30)
                result["ok"] = True
            except BaseException as ex:
                result["error"] = ex
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        return thread, result

    def stop_during(self, phase: str, expect_process: bool):
        world, game = self.world, make_game(self.world)
        gate = world.gate(phase)
        boot, result = self.run_boot(game)
        self.assertTrue(gate.reached.wait(5), f"never reached {phase}")
        stopper = threading.Thread(target=game.stop, daemon=True)
        stopper.start()
        time.sleep(0.3)
        self.assertTrue(stopper.is_alive(), "stop() must wait for the boot worker, not run next to it")
        self.assertTrue(boot.is_alive())
        gate.release.set()
        boot.join(5)
        stopper.join(5)
        self.assertFalse(boot.is_alive() or stopper.is_alive())
        self.assertIsInstance(result.get("error"), BootCancelled, result)
        self.assertIsNone(game.proc)
        if expect_process:
            (proc,) = world.procs
            self.assertEqual((proc.terminated, proc.closed), (1, 1))
        else:
            self.assertEqual(world.procs, [])
        return world

    def test_stop_while_launching(self):
        world = self.stop_during("launch", expect_process=True)   # the process appeared before the flag was seen
        self.assertNotIn("patch", world.log)                       # ... but nothing was patched or resumed
        self.assertEqual(world.procs[0].resumed, 0)

    def test_stop_during_patching(self):
        world = self.stop_during("patch", expect_process=True)
        self.assertNotIn("hook", world.log)
        self.assertEqual(world.procs[0].resumed, 0)

    def test_stop_during_hook_install(self):
        world = self.stop_during("hook", expect_process=True)
        self.assertEqual(world.procs[0].resumed, 0)

    def test_stop_after_resume(self):
        world = self.stop_during("resumed", expect_process=True)
        self.assertEqual(world.procs[0].resumed, 1)

    def test_stop_while_waiting_for_the_engine(self):
        """The wait loop polls the flag, so no gate is needed: stop() returns within a few steps."""
        world, game = self.world, make_game(self.world)
        boot, result = self.run_boot(game)
        deadline = time.time() + 5
        while not (world.procs and world.procs[0].resumed) and time.time() < deadline:
            time.sleep(0.01)
        game.stop()
        boot.join(5)
        self.assertIsInstance(result.get("error"), BootCancelled)
        self.assertEqual((world.procs[0].terminated, world.procs[0].closed), (1, 1))

    def test_stop_before_boot_never_starts_a_process(self):
        game = make_game(self.world)
        game.stop()
        with self.assertRaises(BootCancelled):
            game.boot(timeout=5)
        self.assertEqual(self.world.launched, 0)

    def test_stop_is_idempotent(self):
        game = make_game(self.world)
        boot, _ = self.run_boot(game)
        deadline = time.time() + 5
        while not self.world.procs and time.time() < deadline:
            time.sleep(0.01)
        game.stop()
        game.stop()
        boot.join(5)
        self.assertEqual((self.world.procs[0].terminated, self.world.procs[0].closed), (1, 1))

    def test_failed_boot_terminates_its_process(self):
        game = make_game(self.world)
        with unittest.mock.patch.object(FakeEngine, "patch", side_effect=RuntimeError("wrong exe")):
            with self.assertRaises(RuntimeError):
                game.boot(timeout=5)
        self.assertEqual((self.world.procs[0].terminated, self.world.procs[0].closed), (1, 1))
        self.assertEqual(self.world.procs[0].resumed, 0)

    def test_launch_args_ensures_region_zero(self):
        norm = process_mod._launch_args
        self.assertEqual(norm(""), "-nosplash -Region=0")
        self.assertEqual(norm("-unattended"), "-unattended -nosplash -Region=0")
        self.assertEqual(norm("-NoSplash -unattended"), "-NoSplash -unattended -Region=0")
        self.assertEqual(norm("?user=gameserver?password=shim -unattended"),
                         "?user=gameserver?password=shim -unattended -nosplash -Region=0")
        self.assertEqual(norm("-unattended -Region=0"), "-unattended -Region=0 -nosplash")
        self.assertEqual(norm("-unattended -region=2"), "-unattended -region=2 -nosplash")
        self.assertEqual(norm("REGION=0 -unattended"), "REGION=0 -unattended -nosplash")
        self.assertEqual(norm("?user=gameserver?password=myregion=1 -unattended"),
                         "?user=gameserver?password=myregion=1 -unattended -nosplash -Region=0")

    def test_boot_passes_region_zero_to_launch_suspended(self):
        game = GameProcess(Path("BLR.exe"), 7777, "OffShore?Game=x", "-unattended", 30, Path("layout.json"))
        with unittest.mock.patch.object(FakeEngine, "patch", side_effect=RuntimeError("stop after launch")):
            with self.assertRaises(RuntimeError):
                game.boot(timeout=5)
        self.assertEqual(self.launched_args, ["-unattended -nosplash -Region=0"])

        self.launched_args.clear()
        explicit = GameProcess(Path("BLR.exe"), 7777, "OffShore?Game=x", "-region=1 -unattended", 30, Path("layout.json"))
        with unittest.mock.patch.object(FakeEngine, "patch", side_effect=RuntimeError("stop after launch")):
            with self.assertRaises(RuntimeError):
                explicit.boot(timeout=5)
        self.assertEqual(self.launched_args, ["-region=1 -unattended -nosplash"])


class FakeGame:
    """Stands in for GameProcess in the supervisor: boot() blocks in the worker thread until released or cancelled."""

    instances: list["FakeGame"] = []
    hold_boot = True

    def __init__(self, exe, port, url, args, tick_rate, layout, login_host=""):
        self.port, self.pid = port, 5000 + len(FakeGame.instances)
        self.cancelled = threading.Event()
        self.release = threading.Event()
        self.entered = threading.Event()
        self.boot_active = False
        self.stop_calls: list[bool] = []   # was the boot still active at each stop() call?
        self.proc = None
        FakeGame.instances.append(self)

    def boot(self, timeout):
        self.boot_active = True
        try:
            self.entered.set()
            if not self.hold_boot:
                return
            while not self.release.is_set():
                if self.cancelled.is_set():
                    time.sleep(0.3)   # a worker that needs a moment to unwind after being cancelled
                    raise BootCancelled("cancelled")
                time.sleep(0.01)
        finally:
            self.boot_active = False

    def cancel(self):
        self.cancelled.set()

    def stop(self):
        self.stop_calls.append(self.boot_active)
        self.cancelled.set()

    def alive(self):
        return True

    def exit_code(self):
        return None


class SupervisorStopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeGame.instances = []
        FakeGame.hold_boot = True
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = config_mod.Config(path=Path(tmp.name) / "config.toml", data_dir=Path(tmp.name) / "data")
        cfg.blr_exe, cfg.max_servers, cfg.port_range, cfg.boot_timeout = "BLR.exe", 2, (7777, 7778), 30
        self.events: list[dict] = []

        async def emit(message):
            self.events.append(message)
        self.sup = Supervisor(cfg, emit)
        self.sup.game_factory = FakeGame
        self.spec = config_mod.ServerSpec(name="t", map="OffShore", mode="TDM")

    async def wait_entered(self, game=None):
        """Waits until the first fake game exists and its boot is running in the worker thread; returns it."""
        for _ in range(500):
            current = game or (FakeGame.instances[0] if FakeGame.instances else None)
            if current is not None and current.entered.is_set():
                return current
            await asyncio.sleep(0.01)
        self.fail("boot never started")

    async def test_stop_waits_for_the_boot_worker_and_keeps_the_port_until_then(self):
        slot = await self.sup.start(self.spec, wait=False)
        game = await self.wait_entered()
        stopping = asyncio.ensure_future(self.sup.stop(slot.key, "test"))
        await asyncio.sleep(0.02)
        self.assertIn(slot.key, self.sup.slots, "the port must stay taken while the worker thread is alive")
        with self.assertRaises(ValueError):
            self.sup._free_port(slot.port)
        self.assertTrue(await asyncio.wait_for(stopping, 5))
        self.assertFalse(game.boot_active)
        self.assertEqual(game.stop_calls, [False], "stop() must not run next to a live boot worker")
        self.assertEqual(self.sup.slots, {})
        self.assertEqual([e["type"] for e in self.events], ["server_stopped"])
        # the same port is usable again, with a fresh process
        FakeGame.hold_boot = False
        again = await self.sup.start(self.spec)
        self.assertEqual((again.port, again.state), (slot.port, "running"))
        self.assertEqual(len(FakeGame.instances), 2)

    async def test_start_that_waits_reports_the_stop_instead_of_dying_cancelled(self):
        starter = asyncio.ensure_future(self.sup.start(self.spec, wait=True))
        await self.wait_entered()
        await self.sup.stop("7777", "operator")
        with self.assertRaises(ValueError):
            await asyncio.wait_for(starter, 5)

    async def test_two_stops_share_one_run(self):
        slot = await self.sup.start(self.spec, wait=False)
        await self.wait_entered()
        results = await asyncio.gather(self.sup.stop(slot.key), self.sup.stop(slot.key))
        self.assertEqual(results, [True, True])
        self.assertEqual(FakeGame.instances[0].stop_calls, [False])
        self.assertEqual([e["type"] for e in self.events], ["server_stopped"])   # announced once

    async def test_stop_during_restart_backoff_does_not_boot_again(self):
        slot = await self.sup.start(self.spec, wait=False)
        game = await self.wait_entered()
        game.release.set()
        for _ in range(500):
            if slot.state == "running":
                break
            await asyncio.sleep(0.01)
        self.assertEqual(slot.state, "running")
        await self.sup.stop(slot.key)
        self.assertEqual(len(FakeGame.instances), 1)

    async def test_stop_all_while_booting(self):
        await self.sup.start(self.spec, wait=False)
        await self.wait_entered()
        await asyncio.wait_for(self.sup.stop_all(), 5)
        self.assertEqual(self.sup.slots, {})
        self.assertEqual(FakeGame.instances[0].stop_calls, [False])


import unittest.mock  # noqa: E402  (after the classes so the module docstring stays first)

if __name__ == "__main__":
    unittest.main()
