"""The node as a Windows service.

    python -m blr_node service install --home <dir> [--source <...\\Live>] [--main <host>] [--user-sid <SID>]
    python -m blr_node service uninstall --home <dir> [--delete-data]
    python -m blr_node service run --home <dir>          (Windows starts this one itself)

`<home>` holds config.toml, data/, logs/ and client/. The BLRC Launcher puts the program itself in <home>/package.

The service runs under its own virtual account (NT SERVICE\\BLRCCommunityNode), which Windows makes and which has no
password. The node talks to the network and starts a game process, so that account can write only to config.toml, data,
logs and the game's own folders, not to the program or BLR.exe.

`service run` is a small parent: the node itself is its child, so a crash or a restart asked for by the node does not
end the service. Closing the child's stdin asks it to stop (run --stop-on-stdin), which also happens when the parent is
killed.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

NAME = "BLRCCommunityNode"
DISPLAY = "BLRC Community Node"
DESCRIPTION = "Runs Blacklight: Retribution game servers and the local page that controls them."
ACCOUNT = rf"NT SERVICE\{NAME}"
STOP_SECONDS = 30
PANEL_PORTS = range(5176, 5196)
# Names before the SID work on every Windows language.
SYSTEM, ADMINS, USERS = "*S-1-5-18", "*S-1-5-32-544", "*S-1-5-32-545"

CONFIG = """# BLRC Community Node, installed as a Windows service. Change these in the node's own page: {page}
[node]
name = {name}
region = ""
public_host = "127.0.0.1"
auto_onboard = false            # the owner asks for it in the last step of the setup
remote_control = false

[main_server]
url = {main}
heartbeat = 10

[game]
exe = {exe}
args = "-unattended"
tick_rate = 30
port_range = [7777, 7790]
max_servers = 2
boot_concurrency = 1
boot_timeout = 180
data_source = "shim"
poll = 2.0

[turn]
enabled = false

[panel]                         # this PC only
host = "127.0.0.1"
port = {port}

[shim]
host = "127.0.0.1"

[[servers]]
name = "Community TDM"
map = "HeloDeck"
mode = "TDM"
max_players = 16
bots = 8
"""


def say(**event) -> None:
    """One line of JSON per step: the launcher shows them, a person can read them."""
    print(json.dumps(event), flush=True)


# --- the parent process -----------------------------------------------------------------------------------------------

class Host:
    """Keeps `python -m blr_node run` alive until stop() is called or the node ends by itself with code 0."""

    def __init__(self, command: list[str], cwd: Path, log_file: Path, retry: float = 5.0):
        self.command, self.cwd, self.log_file, self.retry = command, cwd, log_file, retry
        self.stopping = threading.Event()
        self.child: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def _start(self) -> subprocess.Popen | None:
        with self._lock:
            if self.stopping.is_set():
                return None
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            # Only this start: logs/node.log keeps the history. What lands here alone is an error before the log opens.
            with self.log_file.open("wb") as out:
                self.child = subprocess.Popen(self.command, cwd=self.cwd, stdin=subprocess.PIPE, stdout=out, stderr=out,
                                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return self.child

    def run(self) -> int:
        from .agent import RESTART_EXIT_CODE
        wait = self.retry
        while (child := self._start()) is not None:
            started = time.monotonic()
            code = child.wait()
            child.stdin.close()
            if self.stopping.is_set():
                break
            if code == 0:
                return 0
            if code == RESTART_EXIT_CODE:
                continue
            # A node that cannot start (a broken config.toml) is tried again less and less often.
            wait = self.retry if time.monotonic() - started > 60 else min(wait * 2, 60.0)
            self.stopping.wait(wait)
        return 0

    def stop(self, seconds: float = STOP_SECONDS) -> None:
        """Asks the node to stop its game servers and end; ends it after `seconds`. Its job object takes BLR.exe along."""
        self.stopping.set()
        with self._lock:
            child = self.child
        if child is None:
            return
        try:
            child.stdin.close()
        except OSError:
            pass
        try:
            child.wait(seconds)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(5)


def command_for(home: Path) -> list[str]:
    return [sys.executable, "-m", "blr_node", "-c", str(home / "config.toml"), "run", "--stop-on-stdin"]


def serve(home: Path) -> None:
    """Answers the Windows service manager. Returns when the service has stopped."""
    import ctypes
    from ctypes import wintypes as w

    class Status(ctypes.Structure):
        _fields_ = [(n, w.DWORD) for n in ("type", "state", "controls", "exit_code", "specific", "checkpoint", "hint")]

    OWN_PROCESS, STOPPED, START_PENDING, STOP_PENDING, RUNNING = 0x10, 1, 2, 3, 4
    ACCEPT_STOP, ACCEPT_SHUTDOWN = 0x1, 0x4
    CONTROL_STOP, CONTROL_INTERROGATE, CONTROL_SHUTDOWN = 1, 4, 5

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    Main = ctypes.WINFUNCTYPE(None, w.DWORD, ctypes.POINTER(w.LPWSTR))
    Handler = ctypes.WINFUNCTYPE(w.DWORD, w.DWORD, w.DWORD, w.LPVOID, w.LPVOID)

    class Entry(ctypes.Structure):
        _fields_ = [("name", w.LPWSTR), ("main", Main)]

    advapi.RegisterServiceCtrlHandlerExW.argtypes = [w.LPCWSTR, Handler, w.LPVOID]
    advapi.RegisterServiceCtrlHandlerExW.restype = w.HANDLE
    advapi.SetServiceStatus.argtypes = [w.HANDLE, ctypes.POINTER(Status)]
    advapi.StartServiceCtrlDispatcherW.argtypes = [ctypes.POINTER(Entry)]

    host = Host(command_for(home), home, home / "logs" / "service.log")
    handle = None
    status = Status(OWN_PROCESS, START_PENDING, 0, 0, 0, 0, 10_000)
    lock = threading.Lock()

    def report(state: int, hint: int = 0, error: int = 0) -> None:
        with lock:
            pending = state in (START_PENDING, STOP_PENDING)
            status.checkpoint = status.checkpoint + 1 if pending and status.state == state else int(pending)
            status.state, status.hint, status.exit_code = state, hint, error
            status.controls = ACCEPT_STOP | ACCEPT_SHUTDOWN if state == RUNNING else 0
            advapi.SetServiceStatus(handle, ctypes.byref(status))

    def on_control(control, _kind, _data, _context) -> int:
        if control in (CONTROL_STOP, CONTROL_SHUTDOWN):
            report(STOP_PENDING, (STOP_SECONDS + 10) * 1000)
            threading.Thread(target=host.stop, daemon=True).start()
        elif control == CONTROL_INTERROGATE:
            with lock:
                advapi.SetServiceStatus(handle, ctypes.byref(status))
        return 0

    def service_main(_argc, _argv) -> None:
        nonlocal handle
        handle = advapi.RegisterServiceCtrlHandlerExW(NAME, handler, None)
        if not handle:
            return
        report(RUNNING)
        error = 0
        try:
            host.run()
        except Exception as ex:
            (home / "logs").mkdir(parents=True, exist_ok=True)
            (home / "logs" / "service-error.log").write_text(f"{type(ex).__name__}: {ex}\n", encoding="utf-8")
            error = 1
        report(STOPPED, error=error)

    handler, entry = Handler(on_control), Main(service_main)     # kept alive for as long as Windows can call them
    table = (Entry * 2)(Entry(NAME, entry), Entry(None, Main()))
    if not advapi.StartServiceCtrlDispatcherW(table):
        code = ctypes.get_last_error()
        raise SystemExit("Windows starts this command as a service; use `run` in a terminal" if code == 1063
                         else f"the service manager refused the service ({ctypes.FormatError(code)})")


# --- install and uninstall --------------------------------------------------------------------------------------------

class InstallError(Exception):
    pass


def _tool(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    result = subprocess.run([str(system / args[0]), *args[1:]], capture_output=True, text=True, errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if check and result.returncode != 0:
        detail = " ".join((result.stdout + result.stderr).split())
        raise InstallError(f"{args[0]} {args[1]} failed ({result.returncode}): {detail[-300:]}")
    return result


def state() -> str:
    """"missing", "stopped", "running" or "pending"."""
    result = _tool("sc.exe", "query", NAME, check=False)
    if result.returncode != 0:
        return "missing"
    code = next((line.split(":", 1)[1].split()[0] for line in result.stdout.splitlines()
                 if ":" in line and line.split(":", 1)[1].split()[1:2]
                 and line.split(":", 1)[1].split()[1] in ("STOPPED", "RUNNING", "START_PENDING", "STOP_PENDING",
                                                          "PAUSED", "PAUSE_PENDING", "CONTINUE_PENDING")), "")
    return {"1": "stopped", "4": "running"}.get(code, "pending")


def _wait_for(wanted: str, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if state() == wanted:
            return True
        time.sleep(0.25)
    return False


def stop_service() -> None:
    if state() in ("missing", "stopped"):
        return
    _tool("sc.exe", "stop", NAME, check=False)
    if not _wait_for("stopped", STOP_SECONDS + 20):
        raise InstallError("the node did not stop in time; restart the PC and try again")


def free_port(ports=PANEL_PORTS) -> int:
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise InstallError(f"ports {ports[0]} to {ports[-1]} are all in use")


def copy_client(source: Path, home: Path) -> None:
    """The trimmed server copy of the game, in <home>/client. An existing copy stays as it is."""
    from . import clientpack
    dest, part = home / "client", home / "client.part"
    if (dest / clientpack.EXE).is_file():
        return
    exe = source / clientpack.EXE
    if not exe.is_file():
        raise InstallError(f"{exe} was not found")
    if clientpack.sha256(exe) != clientpack.KNOWN_EXE_SHA256:
        raise InstallError("BLR.exe is not the stock v1.40 file")
    plan = clientpack.plan(source)
    free = shutil.disk_usage(home).free
    if free < plan.kept_bytes + 200_000_000:
        raise InstallError(f"{plan.kept_bytes / 1e9:.1f} GB are needed on {home.drive or home}, "
                           f"{free / 1e9:.1f} GB are free")
    shutil.rmtree(part, ignore_errors=True)
    done = 0
    last = 0.0
    for path, relative, size in plan.keep:
        target = part / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        done += size
        if time.monotonic() - last > 0.2:
            last = time.monotonic()
            say(step="copy", done=done, total=plan.kept_bytes)
    say(step="copy", done=plan.kept_bytes, total=plan.kept_bytes)
    shutil.rmtree(dest, ignore_errors=True)
    os.replace(part, dest)


def write_config(home: Path, main: str, name: str) -> int:
    """Writes config.toml the first time. Returns the port of the node's page."""
    import tomllib

    from .clientpack import EXE
    from .config import normalize_main
    path = home / "config.toml"
    if path.is_file():
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        return int(raw.get("panel", {}).get("port", PANEL_PORTS[0]))
    port = free_port()
    path.write_text(CONFIG.format(page=f"http://127.0.0.1:{port}", name=json.dumps(name), port=port,
                                  main=json.dumps(normalize_main(main)), exe=json.dumps(str(home / "client" / EXE))),
                    encoding="utf-8")
    return port


def grant(home: Path) -> None:
    """data, logs, config.toml and the game's own folders are the service's to write; data and config.toml are not
    readable by other accounts (the node's key, the owner's password hash)."""
    for name in ("data", "logs"):
        (home / name).mkdir(parents=True, exist_ok=True)
    everything, files = "(OI)(CI)", ""
    for path, inherit in ((home / "data", everything), (home / "config.toml", files)):
        _tool("icacls.exe", str(path), "/inheritance:r", "/grant:r", f"{SYSTEM}:{inherit}(F)",
              f"{ADMINS}:{inherit}(F)", f"{ACCOUNT}:{inherit}(M)")
    if any((home / "data").iterdir()):      # files with rights of their own (fsutil) would shut the service out
        _tool("icacls.exe", str(home / "data" / "*"), "/reset", "/T", "/Q")
    _tool("icacls.exe", str(home / "logs"), "/grant", f"{ACCOUNT}:{everything}(M)")
    for name in ("FoxGame", "Engine"):
        if (home / "client" / name).is_dir():
            _tool("icacls.exe", str(home / "client" / name), "/grant", f"{ACCOUNT}:{everything}(M)")


def share_maps(home: Path, user_sid: str) -> None:
    """Lets the person who installed the node put map packs into it without an administrator prompt."""
    folder = home / "client" / "FoxGame" / "DLC" / "PCConsole"
    folder.mkdir(parents=True, exist_ok=True)
    if user_sid:
        _tool("icacls.exe", str(folder), "/grant", f"*{user_sid}:(OI)(CI)(M)")


def firewall(home: Path, add: bool) -> None:
    """Inbound UDP for the game servers and for the node (browser ping). The node's page is TCP on 127.0.0.1 only."""
    from .clientpack import EXE
    for name, program in ((f"{DISPLAY}: game servers", home / "client" / EXE), (f"{DISPLAY}: ping", sys.executable)):
        _tool("netsh.exe", "advfirewall", "firewall", "delete", "rule", f"name={name}", check=False)
        if add:
            _tool("netsh.exe", "advfirewall", "firewall", "add", "rule", f"name={name}", "dir=in", "action=allow",
                  "protocol=UDP", f"program={program}", "enable=yes")


def _register(home: Path, user_sid: str) -> None:
    command = subprocess.list2cmdline([sys.executable, "-m", "blr_node", "service", "run", "--home", str(home)])
    if state() == "missing":
        _tool("sc.exe", "create", NAME, "binPath=", command, "start=", "auto", "obj=", ACCOUNT,
              "DisplayName=", DISPLAY)
    else:
        _tool("sc.exe", "config", NAME, "binPath=", command, "start=", "auto")
    _tool("sc.exe", "description", NAME, DESCRIPTION)
    _tool("sc.exe", "failure", NAME, "reset=", "86400", "actions=", "restart/5000/restart/30000/restart/60000")
    if user_sid:
        # Windows' own defaults, plus: the person who installed it may look, start and stop.
        _tool("sc.exe", "sdset", NAME,
              "D:(A;;CCLCSWRPWPDTLOCRRC;;;SY)(A;;CCDCLCSWRPWPDTLOCRSDRCWDWO;;;BA)(A;;CCLCSWLOCRRC;;;IU)"
              f"(A;;CCLCSWLOCRRC;;;SU)(A;;CCLCSWRPWPLOCRRC;;;{user_sid})")


def page_answers(port: int, seconds: float) -> bool:
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=3) as answer:
                return answer.status == 200
        except OSError:
            time.sleep(0.5)
    return False


def valid_sid(text: str) -> str:
    parts = (text or "").upper().split("-")
    if parts == [""]:
        return ""
    if parts[0] != "S" or len(parts) < 4 or not all(p.isascii() and p.isdigit() for p in parts[1:]):
        raise InstallError("that is not a Windows user id")
    return "-".join(parts)


def install(home: Path, source: Path | None, main: str, setup_code: str = "", user_sid: str = "",
            name: str = DISPLAY) -> int:
    """Also repairs and updates: what is there stays (settings, owner, key, server copy), the rest is put right."""
    from .panel.auth import PanelStore
    user_sid = valid_sid(user_sid)
    home.mkdir(parents=True, exist_ok=True)
    stop_service()
    if source is not None:
        copy_client(source, home)
    from .clientpack import EXE
    if not (home / "client" / EXE).is_file():
        raise InstallError("the server copy of the game is missing")
    say(step="service")
    port = write_config(home, main, name)
    (home / "data").mkdir(exist_ok=True)
    if setup_code:
        PanelStore(home / "data" / "panel.json").set_setup_code(setup_code)
    _register(home, user_sid)
    grant(home)
    share_maps(home, user_sid)
    firewall(home, add=True)
    # Readable by everyone, unlike config.toml: where the launcher finds the page.
    (home / "service.json").write_text(json.dumps({"service": NAME, "port": port}) + "\n", encoding="utf-8")
    say(step="start")
    _tool("sc.exe", "start", NAME)
    if not page_answers(port, 90):
        log = home / "logs" / "service.log"
        text = log.read_text(encoding="utf-8", errors="replace").strip() if log.is_file() else ""
        raise InstallError(f"the service started, but the node did not answer. {text[-400:]}".strip())
    return port


def uninstall(home: Path, delete_data: bool = False) -> None:
    """Takes away the service, the firewall rules and the server copy. config.toml and data stay unless asked: they
    hold the key the Main Server knows this node by. The program folder is the caller's to delete (this runs from it)."""
    say(step="stop")
    stop_service()
    if state() != "missing":
        _tool("sc.exe", "delete", NAME)
    firewall(home, add=False)
    say(step="delete")
    gone = ["client", "client.part", "logs", "service.json"] + (["data", "config.toml"] if delete_data else [])
    for name in gone:
        path = home / name
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        if path.exists():
            raise InstallError(f"{path} could not be deleted; something still has it open")


def main(args) -> int:
    home = Path(args.home).resolve()
    if args.action == "run":
        serve(home)
        return 0
    if sys.platform != "win32":
        raise SystemExit("the service is for Windows; see deploy/install-linux.sh")
    try:
        if args.action == "install":
            port = install(home, Path(args.source) if args.source else None, args.main,
                           sys.stdin.readline().strip() if args.setup_code_stdin else "", args.user_sid)
            say(ok=True, port=port)
        else:
            uninstall(home, args.delete_data)
            say(ok=True)
        return 0
    except (InstallError, OSError, ValueError, SystemExit) as ex:
        say(error=str(ex) or type(ex).__name__)
        return 1
