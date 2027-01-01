"""Win32 process access for a 32-bit BLR.exe: suspended launch, a kill-on-close job, memory read/write."""
from __future__ import annotations

import ctypes
import struct
import threading
import time
from ctypes import wintypes as w

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.VirtualAllocEx.restype = ctypes.c_void_p
k32.VirtualAllocEx.argtypes = [w.HANDLE, ctypes.c_void_p, ctypes.c_size_t, w.DWORD, w.DWORD]
k32.CreateJobObjectW.restype = w.HANDLE
k32.OpenProcess.restype = w.HANDLE
k32.ResumeThread.restype = w.DWORD
k32.WaitForSingleObject.restype = w.DWORD
k32.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
k32.FlushInstructionCache.argtypes = [w.HANDLE, ctypes.c_void_p, ctypes.c_size_t]

_EnumWindowsProc = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.EnumWindows.argtypes = [_EnumWindowsProc, w.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
user32.IsWindowVisible.argtypes = [w.HWND]
user32.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
user32.GetWindowLongW.argtypes = [w.HWND, ctypes.c_int]
user32.SetWindowLongW.argtypes = [w.HWND, ctypes.c_int, w.LONG]
user32.SetWindowPos.argtypes = [w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT]

CREATE_SUSPENDED = 0x4
CREATE_NO_WINDOW = 0x08000000
STARTF_USESHOWWINDOW = 0x1
SW_HIDE = 0
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x80
WS_EX_APPWINDOW = 0x40000
WS_EX_NOACTIVATE = 0x08000000
SWP_HIDE_IN_PLACE = 0x1 | 0x4 | 0x10 | 0x20 | 0x80  # NOSIZE | NOZORDER | NOACTIVATE | FRAMECHANGED | HIDEWINDOW
OFF_SCREEN = -32000
HIDE_FAST_SECONDS = 60.0  # the game makes its windows while it starts
PAGE_EXECUTE_READWRITE = 0x40
MEM_COMMIT_RESERVE = 0x3000
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JobObjectExtendedLimitInformation = 9
STILL_ACTIVE = 259


class _StartupInfo(ctypes.Structure):
    _fields_ = [("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR), ("lpTitle", w.LPWSTR),
                ("dwX", w.DWORD), ("dwY", w.DWORD), ("dwXSize", w.DWORD), ("dwYSize", w.DWORD),
                ("dwXCountChars", w.DWORD), ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD),
                ("dwFlags", w.DWORD), ("wShowWindow", w.WORD), ("cbReserved2", w.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", w.HANDLE), ("hStdOutput", w.HANDLE),
                ("hStdError", w.HANDLE)]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [("hProcess", w.HANDLE), ("hThread", w.HANDLE), ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]


class _BasicLimit(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", w.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BasicLimit), ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _MemoryCounters(ctypes.Structure):
    _fields_ = [("cb", w.DWORD), ("PageFaultCount", w.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t)]


_psapi = ctypes.WinDLL("psapi", use_last_error=True)
_psapi.GetProcessMemoryInfo.argtypes = [w.HANDLE, ctypes.POINTER(_MemoryCounters), w.DWORD]


class WinError(OSError):
    pass


class MemoryReadError(WinError):
    """A read of the game's memory failed or came back short while reading was required to be exact."""


class _StrictReads:
    """Context manager behind `Process.strict_reads()`; per thread, nestable."""

    def __init__(self, proc: "Process"):
        self.proc = proc

    def __enter__(self):
        tls = self.proc._tls
        tls.strict = getattr(tls, "strict", 0) + 1
        return self.proc

    def __exit__(self, *exc):
        self.proc._tls.strict -= 1


def _check(ok, what: str):
    if not ok:
        raise WinError(f"{what} failed ({ctypes.get_last_error()})")
    return ok


def windows_of(pid: int) -> list[int]:
    """Top-level windows of a process, hidden ones included."""
    found = []

    def visit(hwnd, _):
        owner = w.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            found.append(hwnd)
        return True

    user32.EnumWindows(_EnumWindowsProc(visit), 0)
    return found


def hide_windows(pid: int) -> None:
    """Hides the windows of a process and keeps them off the taskbar, as the launcher does for the matches it hosts."""
    for hwnd in windows_of(pid):
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        wanted = style & ~WS_EX_APPWINDOW | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        visible = user32.IsWindowVisible(hwnd)
        if not visible and style == wanted:
            continue
        if visible:
            user32.ShowWindow(hwnd, SW_HIDE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, wanted)
        user32.SetWindowPos(hwnd, None, OFF_SCREEN, OFF_SCREEN, 0, 0, SWP_HIDE_IN_PLACE)


_job = None


def _kill_on_close_job() -> int:
    """One job for all game servers: when the agent exits, Windows terminates them."""
    global _job
    if _job is None:
        job = _check(k32.CreateJobObjectW(None, None), "CreateJobObject")
        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        _check(k32.SetInformationJobObject(w.HANDLE(job), JobObjectExtendedLimitInformation, ctypes.byref(info),
                                           ctypes.sizeof(info)), "SetInformationJobObject")
        _job = job
    return _job


class Process:
    def __init__(self, handle: int, pid: int, thread: int | None = None):
        self.handle = handle
        self.pid = pid
        self._thread = thread
        self._tls = threading.local()
        self._hidden = False
        self._ended = threading.Event()

    @classmethod
    def launch_suspended(cls, exe: str, args: str, cwd: str, hidden: bool = True) -> "Process":
        si = _StartupInfo()
        si.cb = ctypes.sizeof(si)
        if hidden:
            si.dwFlags = STARTF_USESHOWWINDOW
            si.wShowWindow = SW_HIDE
        pi = _ProcessInfo()
        cmd = ctypes.create_unicode_buffer(f'"{exe}" {args}')
        job = _kill_on_close_job()
        _check(k32.CreateProcessW(None, cmd, None, None, False, CREATE_SUSPENDED | CREATE_NO_WINDOW, None, cwd,
                                  ctypes.byref(si), ctypes.byref(pi)), "CreateProcess")
        if not k32.AssignProcessToJobObject(w.HANDLE(job), pi.hProcess):
            # Without the job the game server would outlive a crashed node (an orphan holding its UDP port): do not
            # run it. The process is still suspended, so nothing has happened yet.
            error = ctypes.get_last_error()
            k32.TerminateProcess(pi.hProcess, 1)
            k32.CloseHandle(pi.hThread)
            k32.CloseHandle(pi.hProcess)
            raise WinError(f"AssignProcessToJobObject failed ({error}); refusing to run an unsupervised BLR.exe")
        proc = cls(pi.hProcess, pi.dwProcessId, pi.hThread)
        proc._hidden = hidden
        return proc

    @classmethod
    def open(cls, pid: int) -> "Process":
        return cls(_check(k32.OpenProcess(0x1F0FFF, False, pid), "OpenProcess"), pid)

    def resume(self) -> None:
        if self._thread:
            thread, self._thread = self._thread, None
            previous = k32.ResumeThread(w.HANDLE(thread))
            error = ctypes.get_last_error()
            k32.CloseHandle(w.HANDLE(thread))
            if previous == 0xFFFFFFFF:
                raise WinError(f"ResumeThread failed ({error})")
            if self._hidden:
                threading.Thread(target=self._keep_hidden, name=f"hide-{self.pid}", daemon=True).start()

    def _keep_hidden(self) -> None:
        """SW_HIDE at launch is not enough: the game shows its windows itself, small white bars in a corner of the screen."""
        fast_until = time.monotonic() + HIDE_FAST_SECONDS
        while not self._ended.wait(0.025 if time.monotonic() < fast_until else 1.0) and self.alive():
            hide_windows(self.pid)

    def alive(self) -> bool:
        code = w.DWORD()
        return bool(k32.GetExitCodeProcess(w.HANDLE(self.handle), ctypes.byref(code))) and code.value == STILL_ACTIVE

    def exit_code(self) -> int | None:
        code = w.DWORD()
        if not k32.GetExitCodeProcess(w.HANDLE(self.handle), ctypes.byref(code)) or code.value == STILL_ACTIVE:
            return None
        return ctypes.c_int32(code.value).value

    def terminate(self, wait: float = 5.0) -> None:
        """Ends the process and waits until it is gone. Raises WinError when it cannot (the caller must not treat the
        port as free then). A process that already exited is fine."""
        if not self.handle:
            return
        ok = k32.TerminateProcess(w.HANDLE(self.handle), 0)
        error = ctypes.get_last_error()
        if self._thread:  # never resumed: the main thread handle is still ours
            k32.CloseHandle(w.HANDLE(self._thread))
            self._thread = None
        if not ok and self.alive():
            raise WinError(f"TerminateProcess failed ({error})")
        if k32.WaitForSingleObject(w.HANDLE(self.handle), int(wait * 1000)) != 0 and self.alive():
            raise WinError(f"process {self.pid} did not exit within {wait:.0f}s after TerminateProcess")

    def close(self) -> None:
        self._ended.set()
        if self._thread:
            k32.CloseHandle(w.HANDLE(self._thread))
            self._thread = None
        if self.handle:
            k32.CloseHandle(w.HANDLE(self.handle))
            self.handle = 0

    def cpu_seconds(self) -> float:
        times = [w.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(w.HANDLE(self.handle), *[ctypes.byref(t) for t in times]):
            return 0.0
        return sum((t.dwHighDateTime << 32 | t.dwLowDateTime) for t in times[2:]) / 1e7

    def working_set(self) -> int:
        """Resident bytes (GetProcessMemoryInfo); 0 when the process is gone."""
        counters = _MemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if not _psapi.GetProcessMemoryInfo(w.HANDLE(self.handle), ctypes.byref(counters), counters.cb):
            return 0
        return counters.WorkingSetSize

    # memory
    #
    # Reads are lenient by default (a short or failed read returns what it got, so `u32` of an unmapped address is 0):
    # the layout scan and the boot waits rely on that. State that is ACTED ON (the match snapshot, kicks) is read inside
    # `with proc.strict_reads():`, where a failed or short read raises MemoryReadError instead, so a transient failure
    # can never look like "the PRI array is empty, everybody left".
    def strict_reads(self):
        return _StrictReads(self)

    def _is_strict(self) -> bool:
        return getattr(self._tls, "strict", 0) > 0

    def read(self, address: int, size: int) -> bytes:
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t()
        ok = k32.ReadProcessMemory(w.HANDLE(self.handle), ctypes.c_void_p(address), buf, size, ctypes.byref(got))
        if self._is_strict() and (not ok or got.value != size):
            raise MemoryReadError(f"read of {size} bytes at {address:#x} failed "
                                  f"({got.value} read, error {ctypes.get_last_error()})")
        return buf.raw[:got.value]

    def write(self, address: int, data: bytes) -> None:
        """Writes `data`, even into read-only code pages, and flushes the instruction cache. Every step is checked: a
        silent partial write into the hook or the job code would crash the game thread later."""
        if not data:
            return
        old = w.DWORD()
        if not k32.VirtualProtectEx(w.HANDLE(self.handle), ctypes.c_void_p(address), len(data),
                                    PAGE_EXECUTE_READWRITE, ctypes.byref(old)):
            raise WinError(f"VirtualProtectEx at {address:#x} failed ({ctypes.get_last_error()})")
        got = ctypes.c_size_t()
        ok = k32.WriteProcessMemory(w.HANDLE(self.handle), ctypes.c_void_p(address), data, len(data),
                                    ctypes.byref(got))
        error = ctypes.get_last_error()
        restored = k32.VirtualProtectEx(w.HANDLE(self.handle), ctypes.c_void_p(address), len(data), old.value,
                                        ctypes.byref(old))
        if not ok or got.value != len(data):
            raise WinError(f"WriteProcessMemory at {address:#x}: {got.value}/{len(data)} bytes written ({error})")
        if not k32.FlushInstructionCache(w.HANDLE(self.handle), ctypes.c_void_p(address), len(data)):
            raise WinError(f"FlushInstructionCache at {address:#x} failed ({ctypes.get_last_error()})")
        if not restored:
            raise WinError(f"restoring page protection at {address:#x} failed ({ctypes.get_last_error()})")

    def alloc(self, size: int) -> int:
        return _check(k32.VirtualAllocEx(w.HANDLE(self.handle), None, size, MEM_COMMIT_RESERVE,
                                         PAGE_EXECUTE_READWRITE), "VirtualAllocEx")

    def u32(self, address: int) -> int:
        b = self.read(address, 4)
        return struct.unpack("<I", b)[0] if len(b) == 4 else 0

    def i32(self, address: int) -> int:
        b = self.read(address, 4)
        return struct.unpack("<i", b)[0] if len(b) == 4 else 0

    def f32(self, address: int) -> float:
        b = self.read(address, 4)
        return struct.unpack("<f", b)[0] if len(b) == 4 else 0.0

    def fstring(self, address: int, limit: int = 256) -> str:
        """UE3 FString (TCHAR* data, int num, int max); num includes the terminator."""
        head = self.read(address, 8)
        if len(head) < 8:
            return ""
        ptr, num = struct.unpack("<Ii", head)
        if not ptr or not 0 < num <= limit:
            return ""
        return self.read(ptr, num * 2).decode("utf-16-le", "replace").rstrip("\0")

    def tarray(self, address: int, limit: int = 4096) -> list[int]:
        """Pointers of a TArray<UObject*>."""
        head = self.read(address, 8)
        if len(head) < 8:
            return []
        data, num = struct.unpack("<Ii", head)
        if self._is_strict() and not 0 <= num <= limit:
            raise MemoryReadError(f"TArray at {address:#x} has {num} elements (limit {limit}): not trusting it")
        if not data or not 0 < num <= limit:
            return []
        raw = self.read(data, num * 4)
        return list(struct.unpack(f"<{len(raw) // 4}I", raw))
