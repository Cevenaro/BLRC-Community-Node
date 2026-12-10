"""Collects concise BLR.exe crash callstacks for node.log and purges minidump / rotated backup logs."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

_FRAME_RE = re.compile(
    r"Address\s*=\s*(0x[0-9a-fA-F]+)(?:.*?\[in\s+([^\]]+)\])?",
    re.IGNORECASE,
)
_CRITICAL_RE = re.compile(r"\b(?:Critical:|appError)\b", re.IGNORECASE)
_PRESERVED_NAMES = {"do_not_delete.txt", "launch.log"}


def format_bytes(num_bytes: int) -> str:
    """Human-readable byte count for log lines."""
    n = max(0, int(num_bytes))
    for unit, threshold in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if n >= threshold:
            return f"{n / threshold:.2f} {unit}"
    return f"{n} B"


def _user_docs_logs_dir() -> Path | None:
    profile = os.environ.get("USERPROFILE", "").strip()
    if profile:
        base = Path(profile)
    elif sys.platform == "win32":
        base = Path.home()
    else:
        return None
    return base / "Documents" / "My Games" / "Blacklight Retribution" / "FoxGame" / "Logs"


def log_dirs(blr_exe: str | Path | None = None, *, include_user_docs: bool = True) -> list[Path]:
    """Candidate existing FoxGame/Logs directories for a BLR.exe installation."""
    candidates: list[Path] = []
    if blr_exe:
        try:
            exe_path = Path(blr_exe).resolve()
            if len(exe_path.parents) >= 3:
                candidates.append(exe_path.parents[2] / "FoxGame" / "Logs")
        except OSError:
            pass
    if include_user_docs:
        docs_dir = _user_docs_logs_dir()
        if docs_dir is not None:
            candidates.append(docs_dir)

    seen: set[str] = set()
    found: list[Path] = []
    for cand in candidates:
        try:
            if not cand.is_dir():
                continue
            key = os.path.normcase(str(cand.resolve()))
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            found.append(cand)
    return found


def _is_purgeable(name: str) -> bool:
    low = name.lower()
    if low in _PRESERVED_NAMES:
        return False
    if low.endswith((".dmp", ".mdmp")):
        return True
    if low.startswith("blr-") and low.endswith(".txt"):
        return True
    if low.startswith(("launch-backup-", "blr-backup-")) and low.endswith(".log"):
        return True
    return False


def _read_text(path: Path, *, max_bytes: int = 64 * 1024, tail: bool = False) -> str:
    with path.open("rb") as f:
        if tail:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
        raw = f.read(max_bytes)
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    sample = raw[:256]
    if b"\x00" in sample:
        even_nulls = sample[0::2].count(0)
        odd_nulls = sample[1::2].count(0)
        if odd_nulls > len(sample) // 4 and even_nulls < len(sample) // 8:
            if len(raw) % 2:
                raw = raw[:-1]
            return raw.decode("utf-16-le", errors="replace")
        if tail and even_nulls > len(sample) // 4 and odd_nulls < len(sample) // 8:
            raw = raw[1:]
            if len(raw) % 2:
                raw = raw[:-1]
            return raw.decode("utf-16-le", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace")


def extract_stack(text: str, *, max_frames: int = 8) -> str:
    """Extract compact `0x... [Module]` frames from a BLR-*.txt crash report."""
    frames: list[str] = []
    for line in text.splitlines():
        m = _FRAME_RE.search(line)
        if not m:
            continue
        addr = m.group(1).lower()
        mod_raw = (m.group(2) or "").strip()
        if mod_raw:
            mod = mod_raw.replace("\\", "/").rsplit("/", 1)[-1].strip()
            frames.append(f"{addr} [{mod}]" if mod else addr)
        else:
            frames.append(addr)
    if frames:
        shown = frames[:max_frames]
        extra = len(frames) - len(shown)
        out = " -> ".join(shown)
        return f"{out} (+{extra})" if extra > 0 else out
    fallback = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    if not fallback:
        return ""
    joined = " | ".join(fallback[:3])
    return joined[:200] + ("..." if len(joined) > 200 else "")


def extract_critical(text: str, *, max_lines: int = 3) -> str:
    """Extract recent `Critical:` / `appError` lines from the tail of Launch.log."""
    matches: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = " ".join(raw_line.split())
        if not line or not _CRITICAL_RE.search(line):
            continue
        if "=== critical error: ===" in line.lower():
            continue
        if _FRAME_RE.search(line) and "apperror" not in line.lower():
            continue
        if line not in seen:
            seen.add(line)
            matches.append(line)
    if not matches:
        return ""
    joined = " | ".join(matches[-max_lines:])
    return joined[:240] + ("..." if len(joined) > 240 else "")


def collect_and_purge(
    blr_exe: str | Path | None = None,
    *,
    since_ts: float | None = None,
    include_user_docs: bool = True,
) -> tuple[str, int, int]:
    """Capture recent crash stack/critical info (when `since_ts` is given) and delete crash/backup logs.

    Returns `(summary_str, deleted_files, reclaimed_bytes)`.
    """
    dirs = log_dirs(blr_exe, include_user_docs=include_user_docs)
    if not dirs:
        return "", 0, 0

    stack_summary = ""
    critical_summary = ""
    if since_ts is not None:
        cutoff = float(since_ts) - 5.0
        txt_candidates: list[tuple[float, Path]] = []
        launch_candidates: list[tuple[float, Path]] = []
        for directory in dirs:
            try:
                entries = list(directory.iterdir())
            except OSError:
                continue
            for entry in entries:
                try:
                    if not entry.is_file():
                        continue
                    low = entry.name.lower()
                    if low.startswith("blr-") and low.endswith(".txt"):
                        mtime = entry.stat().st_mtime
                        if mtime >= cutoff:
                            txt_candidates.append((mtime, entry))
                    elif low == "launch.log":
                        mtime = entry.stat().st_mtime
                        if mtime >= cutoff:
                            launch_candidates.append((mtime, entry))
                except OSError:
                    continue
        txt_candidates.sort(key=lambda item: item[0], reverse=True)
        for _, path in txt_candidates:
            try:
                extracted = extract_stack(_read_text(path))
            except OSError:
                continue
            if extracted:
                stack_summary = extracted
                break
        launch_candidates.sort(key=lambda item: item[0], reverse=True)
        for _, path in launch_candidates:
            try:
                extracted = extract_critical(_read_text(path, max_bytes=32 * 1024, tail=True))
            except OSError:
                continue
            if extracted:
                critical_summary = extracted
                break

    deleted_files = 0
    reclaimed_bytes = 0
    for directory in dirs:
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not _is_purgeable(entry.name):
                continue
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                size = entry.stat().st_size
                entry.unlink()
                deleted_files += 1
                reclaimed_bytes += size
            except OSError:
                continue

    parts: list[str] = []
    if stack_summary:
        parts.append(f"stack=[{stack_summary}]")
    if critical_summary:
        parts.append(f"critical={critical_summary}")
    return " ".join(parts), deleted_files, reclaimed_bytes


def purge_crash_files(
    blr_exe: str | Path | None = None,
    *,
    include_user_docs: bool = True,
) -> tuple[int, int]:
    """Delete crash dumps, BLR-*.txt reports, and rotated backup logs. Returns `(deleted_files, reclaimed_bytes)`."""
    _, deleted, reclaimed = collect_and_purge(blr_exe, since_ts=None, include_user_docs=include_user_docs)
    return deleted, reclaimed
