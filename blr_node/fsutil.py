"""Crash-safe file writes and owner-only permissions for the node's config and token."""
from __future__ import annotations

import getpass
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def restrict_to_owner(path: Path) -> bool:
    """Makes `path` readable by its owner (and, on Windows, SYSTEM and Administrators) only. Best effort: returns
    False when it could not be done, never raises (a node with a world-readable token still runs)."""
    try:
        if sys.platform == "win32":
            user = os.environ.get("USERNAME") or getpass.getuser()
            result = subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(F)", "SYSTEM:(F)", "Administrators:(F)"],
                capture_output=True, timeout=20)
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
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # Windows: another writer is replacing the same target right now
                if attempt == 7:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
