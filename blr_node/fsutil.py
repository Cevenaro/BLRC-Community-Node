"""Crash-safe file writes and owner-only permissions for the node's config and token."""
from __future__ import annotations

import os
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPLACE_TRIES = 20


def current_sid() -> str:
    """The SID of the account this process runs as (Windows)."""
    import ctypes
    from ctypes import wintypes as w
    advapi, kernel = ctypes.WinDLL("advapi32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.LocalFree.argtypes = [w.LPVOID]
    advapi.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    advapi.GetTokenInformation.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD)]
    advapi.ConvertSidToStringSidW.argtypes = [w.LPVOID, ctypes.POINTER(w.LPWSTR)]
    token, size, text = w.HANDLE(), w.DWORD(), w.LPWSTR()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x8, ctypes.byref(token)):     # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        buffer = ctypes.create_string_buffer(256)       # TOKEN_USER: a pointer to the SID, then the SID itself
        if not advapi.GetTokenInformation(token, 1, buffer, len(buffer), ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = ctypes.cast(buffer, ctypes.POINTER(w.LPVOID))[0]
        if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return text.value or ""
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)


def restrict_to_owner(path: Path) -> bool:
    """Makes `path` readable by its owner (and, on Windows, SYSTEM and Administrators) only. Best effort: returns
    False when it could not be done, never raises (a node with a world-readable token still runs)."""
    try:
        if sys.platform == "win32":
            # SIDs, not names: USERNAME is the computer's name under a service account, and "Administrators" is called
            # something else on a German or French Windows.
            result = subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{current_sid()}:(F)", "*S-1-5-18:(F)",
                 "*S-1-5-32-544:(F)"],
                capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
            return result.returncode == 0
        os.chmod(path, 0o600)
        return True
    except Exception:
        return False


def atomic_write(path: Path, text: str, private: bool = False) -> None:
    """Writes `text` to a temporary file next to `path`, flushes it to disk, then replaces `path` in one step: a crash
    or a full disk leaves the old file, never half of the new one. `private`: owner-only permissions are set on the
    temporary file BEFORE the secret is written and so before it becomes visible under its real name."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # a unique temporary name: several game servers booting at once (10 under Wine, 12 Nov) all rewrite
    # data/layout.json, and a shared `layout.json.tmp` made them fail with a sharing violation
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(name)
    try:
        os.close(fd)
        if private:
            restrict_to_owner(tmp)
        with tmp.open("w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(REPLACE_TRIES):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # Windows: another writer is replacing the same target right now. Random, so that they don't meet again.
                if attempt == REPLACE_TRIES - 1:
                    raise
                time.sleep(random.uniform(0.01, 0.15))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
