"""Builds a trimmed copy of the BLR v1.40 client that is enough to run dedicated servers.

A node only needs BLR.exe, its DLLs and the cooked packages: no movies, crash dumps, browser, voice chat or
installer leftovers. With textures (.tfc) and audio (.wem/.bnk/.pck) dropped (the defaults), the trimmed copy
is ~0.90 GB across ~536 files and boots all 24 maps with full Unreal Engine 3 MasterMap replication.

    python -m blr_node build-client --source <...\\Live> --dest <dir> [--textures keep|stub|drop] [--audio ...] [--link]
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

EXE = Path("Binaries/Win32/BLR.exe")

# Stock BLR.exe of Steam depot 209871 (v1.40).
KNOWN_EXE_SHA256 = "4032ed1c45e717757a280e4cfe2408bb0c4e366676b785f0ffd177c3054c13a5"

PLACEHOLDER_FILES = {".gitkeep", "readme.txt"}

# Always left out (glob patterns on the lower-case path relative to Live, "/" separated).
EXCLUDE = [
    ".patch/*",
    "foxgame/dlc/pcconsole/.staging-*/*", "foxgame/dlc/pcconsole/.backup-*/*",
    "foxgame/dlc/pcconsole/.pack-*.part",
    "foxgame/logs/*", "foxgame/movies/*", "foxgame/moviescreens/*", "foxgame/splash/*", "foxgame/userscreens/*",
    "foxgame/dlc_duplicates_backup/*", "foxgame/logitech/*",
    "binaries/win32/locales/*", "binaries/win32/pb/*", "binaries/win32/soundbackends/*",
    # berkelium.dll, ts3client_win32.dll and icudt46.dll stay: BLR.exe imports the first two statically (loader
    # error 0xC0000135 without) and the process aborts at start (exit code 3) without icudt46.dll.
    "binaries/win32/berkelium.exe", "binaries/win32/libegl.dll",
    "binaries/win32/dinput8.dll", "binaries/win32/blr.ini",
    "binaries/win32/glut*", "binaries/win32/freeglut.dll",
    "binaries/win32/ppmrender.exe", "binaries/win32/wow_helper.exe", "binaries/win32/blrcrashreporter.exe",
    "binaries/win32/resources.pak", "binaries/win32/first run",
    "*.dmp", "*.bik", "*.bak", "*.orig", "*.pdb", "*.before-*",
]
TEXTURES = "*.tfc"
AUDIO = ("*.wem", "*.bnk", "*.pck")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class Plan:
    keep: list[tuple[Path, Path, int]] = field(default_factory=list)   # (source, relative, size)
    stub: list[Path] = field(default_factory=list)                    # relative paths created empty
    skipped_bytes: int = 0

    @property
    def kept_bytes(self) -> int:
        return sum(size for _, _, size in self.keep)


def _match(rel: str, patterns) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(rel, p) or ("/" not in p and fnmatch.fnmatchcase(name, p)) for p in patterns)


def _has_non_placeholder_files(dest: Path) -> bool:
    if not dest.exists():
        return False
    for p in dest.rglob("*"):
        if p.is_file() and p.name.lower() not in PLACEHOLDER_FILES:
            return True
    return False


def plan(source: Path, textures: str = "drop", audio: str = "drop", extra_exclude: list[str] | None = None) -> Plan:
    """textures / audio: "keep", "stub" (zero-length file, so the engine still finds the name) or "drop"."""
    if not (source / EXE).is_file():
        raise SystemExit(f"{source / EXE} not found: --source must be the depot's 'Live' folder")
    result = Plan()
    excluded = EXCLUDE + [p.lower() for p in (extra_exclude or [])]
    for root, _, files in os.walk(source):
        for name in files:
            path = Path(root) / name
            relative = path.relative_to(source)
            rel = relative.as_posix().lower()
            size = path.stat().st_size
            if _match(rel, excluded):
                result.skipped_bytes += size
                continue
            mode = textures if _match(rel, [TEXTURES]) else audio if _match(rel, AUDIO) else "keep"
            if mode == "drop":
                result.skipped_bytes += size
            elif mode == "stub":
                result.stub.append(relative)
                result.skipped_bytes += size
            else:
                result.keep.append((path, relative, size))
    return result


def build(source: Path, dest: Path, textures: str = "drop", audio: str = "drop", link: bool = False,
          extra_exclude: list[str] | None = None, progress=print) -> Plan:
    for mode in (textures, audio):
        if mode not in ("keep", "stub", "drop"):
            raise SystemExit(f"mode must be keep, stub or drop, not '{mode}'")
    result = plan(source, textures, audio, extra_exclude)
    if _has_non_placeholder_files(dest):
        raise SystemExit(f"{dest} is not empty")
    linked = 0
    for path, relative, _ in result.keep:
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if link:
            try:
                os.link(path, target)
                linked += 1
                continue
            except OSError:
                pass
        shutil.copy2(path, target)
    for relative in result.stub:
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    progress(f"{len(result.keep)} files ({result.kept_bytes / 1e9:.2f} GB){f', {linked} hard-linked' if linked else ''}"
             f", {len(result.stub)} empty stubs, {result.skipped_bytes / 1e9:.2f} GB left out -> {dest}")
    return result


def folder_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
