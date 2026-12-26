"""Manage modular drop-in DLC bundles under `<Live>/FoxGame/DLC/PCConsole/<BundleDir>/` on a blr-node."""
from __future__ import annotations

import errno
import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import struct
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

logger = logging.getLogger("DLC")

FS_RETRY_ATTEMPTS = 6
FS_RETRY_DELAY = 0.25

UPK_TAG = 0x9E2A83C1
MAX_PACK_ZIP_BYTES = 500 * 1024 * 1024
MAX_PACK_UNCOMP_BYTES = 2 * 1024 * 1024 * 1024
MAX_PACK_FILES = 200
COPY_BLOCK = 4 * 1024 * 1024

_BUNDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SAFE_FILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")
ALLOWED_SUFFIXES = {".upk", ".ini", ".int", ".tfc", ".bnk", ".wem", ".json", ".txt"}
DLC_MARKER = ".blr-dlc.json"

# Stock depot 209871 folders under FoxGame/DLC/PCConsole that remote DLC orders may NEVER overwrite or delete.
STOCK_DLC_DIRS = frozenset({
    "Centre", "Characters", "Containment", "Deadlock", "Decay", "Dropzone", "Evac", "HeavyMetal", "HeloDeck",
    "Hero001", "Hero002", "Hero003", "Hero004", "Hero005", "Hero006", "Hero007", "Hero008", "Hero009", "Hero010",
    "Hero011", "Hero012", "Metro", "Nuken", "OffShore", "Onslaught", "Piledriver", "Safehold", "SeaPort",
    "SearchAndDestroy", "Shelter", "Slumlord", "Training", "Trench", "Vertigo", "Vortex", "WeaponDepot",
    "WeaponDLC1", "WeaponDLC2", "WeaponDLC3", "WeaponDLC4", "WeaponDLC5", "WeaponDLC6", "WeaponGear",
    "WeaponPrimary", "WeaponSecondary",
})
STOCK_DLC_LOWER = frozenset(s.lower() for s in STOCK_DLC_DIRS)

# Reserved top-level directory names under FoxGame/DLC/PCConsole that must NEVER be installed or treated as DLC bundles
# (e.g. extracting a Live-relative archive inside PCConsole/ creates a stray FoxGame/DLC/PCConsole/... tree).
RESERVED_INVALID_DIRS = frozenset({"foxgame"})
_NESTED_DLC_SUFFIXES = frozenset({".upk", ".ini"})


class NodeDlcError(ValueError):
    pass


def is_fs_lock_error(exc: BaseException) -> bool:
    """True for Windows/Wine/POSIX permission or sharing-violation errors caused by open handles or read-only attrs."""
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in (5, 32):  # ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION
            return True
        if exc.errno in (errno.EACCES, errno.EBUSY):
            return True
    return False


def _make_writable(path: str | Path) -> None:
    p = Path(path)
    try:
        os.chmod(p, stat.S_IRWXU if p.is_dir() else (stat.S_IWRITE | stat.S_IREAD))
    except OSError:
        pass
    parent = p.parent
    if parent != p:
        try:
            os.chmod(parent, stat.S_IRWXU)
        except OSError:
            pass


def _rmtree_handle_readonly(func, path, exc) -> None:
    if not isinstance(exc, BaseException):
        exc = exc[1] if isinstance(exc, tuple) and len(exc) >= 2 else None
    if exc is not None and not is_fs_lock_error(exc):
        raise exc
    _make_writable(path)
    func(path)


def _rmtree_force(
    path: Path,
    *,
    ignore_errors: bool = False,
    attempts: int | None = None,
    delay: float | None = None,
) -> None:
    """Remove a directory tree, clearing Windows read-only bits and retrying transient handle locks."""
    if not path.exists():
        return
    tries = max(1, FS_RETRY_ATTEMPTS if attempts is None else int(attempts))
    wait = FS_RETRY_DELAY if delay is None else float(delay)
    rm_kwargs = {"onexc": _rmtree_handle_readonly} if sys.version_info >= (3, 12) else {"onerror": _rmtree_handle_readonly}
    for attempt in range(tries):
        try:
            shutil.rmtree(path, **rm_kwargs)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if not path.exists():
                return
            if is_fs_lock_error(exc) and attempt + 1 < tries:
                time.sleep(wait)
                continue
            if ignore_errors:
                return
            raise


def _replace_with_retry(
    src: Path,
    dst: Path,
    *,
    attempts: int | None = None,
    delay: float | None = None,
) -> None:
    """`os.replace(src, dst)` with brief retries for transient Windows/Wine handle release delays."""
    tries = max(1, FS_RETRY_ATTEMPTS if attempts is None else int(attempts))
    wait = FS_RETRY_DELAY if delay is None else float(delay)
    for attempt in range(tries):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not is_fs_lock_error(exc) or attempt + 1 >= tries:
                raise
            _make_writable(src)
            if dst.exists():
                _make_writable(dst)
            time.sleep(wait)


def read_upk_header_guid(data: bytes) -> tuple[int, int, str]:
    """Read `(file_version, licensee_version, guid_hex)` from the first ~160 bytes of a UE3 `.upk` file."""
    if len(data) < 64:
        raise NodeDlcError("file too short to be a UE3 .upk")
    tag, ver, lic, _hsz = struct.unpack_from("<IHHi", data, 0)
    if tag != UPK_TAG:
        raise NodeDlcError(f"bad .upk magic {tag:#x}")
    pos = 12
    slen = struct.unpack_from("<i", data, pos)[0]
    pos += 4
    if slen < 0:
        pos += -slen * 2
    elif slen > 0:
        pos += slen
    pos += 4 + 7 * 4  # PackageFlags + Name/Export/Import/Depends counts & offsets
    if ver >= 623:
        pos += 12
    if ver >= 584:
        pos += 4
    if pos + 16 > len(data):
        raise NodeDlcError("truncated .upk summary before GUID")
    return ver, lic, data[pos : pos + 16].hex()


def live_root_from_exe(blr_exe: str | Path) -> Path | None:
    if not blr_exe:
        return None
    exe = Path(blr_exe)
    if len(exe.parts) >= 3:
        cand = exe.resolve().parents[2] if exe.exists() else exe.parents[2]
        if (cand / "FoxGame").is_dir():
            return cand
    return None


def _check_bundle_dir(bundle_dir: str) -> str:
    b = (bundle_dir or "").strip()
    if not _BUNDLE_RE.fullmatch(b):
        raise NodeDlcError(f"unsafe bundle_dir {bundle_dir!r}")
    if b.lower() in STOCK_DLC_LOWER:
        raise NodeDlcError(f"refusing to modify stock depot DLC folder '{b}'")
    if b.lower() in RESERVED_INVALID_DIRS:
        raise NodeDlcError(f"refusing reserved/invalid DLC folder '{b}'")
    return b


def _find_nested_dlc_files(sub: Path, root: Path) -> list[str]:
    """Return sorted `root`-relative POSIX paths of `.upk`/`.ini` files inside subdirectories of `sub`."""
    found: list[str] = []
    try:
        children = sorted(sub.iterdir())
    except OSError:
        return found
    for child in children:
        if not child.is_dir() or child.name.startswith("."):
            continue
        for dirpath, dirnames, filenames in os.walk(child):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            dp = Path(dirpath)
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                if Path(fname).suffix.lower() in _NESTED_DLC_SUFFIXES:
                    try:
                        rel = (dp / fname).relative_to(root).as_posix()
                    except ValueError:
                        rel = str(dp / fname)
                    found.append(rel)
    return found


class DlcStore:
    def __init__(self, live_root: Path | None):
        self.live_root = live_root
        self._warned_stray: set[str] = set()

    @classmethod
    def from_config(cls, cfg) -> "DlcStore":
        return cls(live_root_from_exe(getattr(cfg, "blr_exe", "")))

    @property
    def pcconsole_dir(self) -> Path | None:
        if self.live_root is None:
            return None
        return self.live_root / "FoxGame" / "DLC" / "PCConsole"

    def scan(self, detailed: bool = False) -> dict[str, Any]:
        """Return custom DLC bundles currently present under `FoxGame/DLC/PCConsole/*` and their `.upk` GUIDs."""
        pcc = self.pcconsole_dir
        if pcc is None or not pcc.is_dir():
            self._warned_stray.clear()
            return {
                "configured": self.live_root is not None,
                "dlc_root": str(pcc) if pcc is not None else "",
                "exists": False,
                "bundles": {},
                "stray_nested": [],
                "warnings": [],
            }
        bundles: dict[str, Any] = {}
        stray_nested: list[dict[str, Any]] = []
        warnings: list[str] = []
        seen_stray_keys: set[str] = set()
        for sub in sorted(pcc.iterdir()):
            if not sub.is_dir() or sub.name.startswith("."):
                continue
            marker_file = sub / DLC_MARKER
            sub_lower = sub.name.lower()
            is_reserved = sub_lower in RESERVED_INVALID_DIRS
            if sub_lower in STOCK_DLC_LOWER and not marker_file.is_file():
                continue
            nested_files = _find_nested_dlc_files(sub, pcc)
            if is_reserved or nested_files:
                has_loadout = any(Path(p).name.lower() == "foxloadout.ini" for p in nested_files)
                stray_nested.append({
                    "dir": sub.name,
                    "path": str(sub),
                    "reserved": is_reserved,
                    "has_loadout_ini": has_loadout,
                    "nested_files": nested_files,
                })
                if nested_files:
                    loadout_first = sorted(
                        nested_files,
                        key=lambda p: (0 if Path(p).name.lower() == "foxloadout.ini" else 1, p),
                    )
                    preview = ", ".join(loadout_first[:5])
                    if len(loadout_first) > 5:
                        preview += f" (+{len(loadout_first) - 5} more)"
                    detail = (
                        " including FoxLoadout.ini (can corrupt UE3 DLC load order / PrimaryWeaponNames)"
                        if has_loadout
                        else ""
                    )
                    msg = (
                        f"Stray nested DLC directory '{sub.name}' under FoxGame/DLC/PCConsole "
                        f"contains {len(nested_files)} nested file(s){detail}: {preview}"
                    )
                else:
                    msg = (
                        f"Reserved/invalid directory '{sub.name}' found under FoxGame/DLC/PCConsole "
                        "(excluded from DLC bundles)"
                    )
                warnings.append(msg)
                warn_key = f"{sub.name}:{len(nested_files)}:{int(has_loadout)}"
                seen_stray_keys.add(warn_key)
                if warn_key not in self._warned_stray:
                    logger.warning(msg)
                if is_reserved:
                    continue
                if not marker_file.is_file() and not any(sub.glob("*.upk")):
                    continue
            pkgs: dict[str, str] = {}
            upk_details: list[dict[str, Any]] = []
            for upk_file in sorted(sub.glob("*.upk")):
                try:
                    with upk_file.open("rb") as fh:
                        ver, lic, guid_hex = read_upk_header_guid(fh.read(256))
                    pkgs[upk_file.stem] = guid_hex
                    if detailed:
                        upk_details.append({
                            "name": upk_file.name,
                            "stem": upk_file.stem,
                            "size": upk_file.stat().st_size,
                            "version": ver,
                            "licensee": lic,
                            "guid": guid_hex,
                        })
                except Exception:
                    continue
            meta: dict[str, Any] = {}
            if marker_file.is_file():
                try:
                    meta = json.loads(marker_file.read_text(encoding="utf-8"))
                except Exception:
                    meta = {}
            installed_at = float(meta.get("installed_at") or 0.0)
            if not installed_at:
                try:
                    installed_at = marker_file.stat().st_mtime if marker_file.is_file() else sub.stat().st_mtime
                except OSError:
                    installed_at = 0.0
            pack_sha = str(meta.get("sha256") or meta.get("pack_sha256") or "")
            entry: dict[str, Any] = {
                "dlc_id": meta.get("dlc_id", sub.name.lower()),
                "name": meta.get("name", sub.name),
                "version": meta.get("version", ""),
                "sha256": pack_sha,
                "pack_sha256": pack_sha,
                "installed_at": round(installed_at, 3) if installed_at else 0.0,
                "packages": pkgs,
            }
            if detailed:
                file_rows: list[dict[str, Any]] = []
                meta_files = {str(f.get("name")): f for f in (meta.get("files") or []) if isinstance(f, dict)}
                for fp in sorted(sub.iterdir()):
                    if not fp.is_file() or fp.name == DLC_MARKER:
                        continue
                    st = fp.stat()
                    mf = meta_files.get(fp.name) or {}
                    fsha = str(mf.get("sha256") or "")
                    if not fsha and st.st_size <= 32 * 1024 * 1024:
                        try:
                            fsha = hashlib.sha256(fp.read_bytes()).hexdigest()
                        except OSError:
                            fsha = ""
                    file_rows.append({
                        "name": fp.name,
                        "size": st.st_size,
                        "sha256": fsha,
                    })
                entry["upk_details"] = upk_details
                entry["files"] = file_rows
                entry["total_bytes"] = sum(r["size"] for r in file_rows)
            bundles[sub.name] = entry
        self._warned_stray = seen_stray_keys
        return {
            "configured": True,
            "dlc_root": str(pcc),
            "exists": True,
            "bundles": bundles,
            "stray_nested": stray_nested,
            "warnings": warnings,
        }

    def validate_bundle_dir(self, bundle_dir: str) -> str:
        if self.pcconsole_dir is None:
            raise NodeDlcError("blr_exe is not configured or Live/FoxGame was not found on this node")
        return _check_bundle_dir(bundle_dir)

    def validate_pack(
        self,
        bundle_dir: str,
        pack_bytes: bytes,
        expected_sha256: str = "",
    ) -> tuple[str, str, dict[str, bytes]]:
        safe_bundle = self.validate_bundle_dir(bundle_dir)
        if len(pack_bytes) > MAX_PACK_ZIP_BYTES:
            raise NodeDlcError(f"DLC zip is {len(pack_bytes)} bytes, limit is {MAX_PACK_ZIP_BYTES}")
        actual_sha = hashlib.sha256(pack_bytes).hexdigest()
        if expected_sha256 and actual_sha.lower() != expected_sha256.lower():
            raise NodeDlcError(f"DLC pack sha256 mismatch ({actual_sha} != {expected_sha256})")

        try:
            zf = zipfile.ZipFile(io.BytesIO(pack_bytes))
        except zipfile.BadZipFile as ex:
            raise NodeDlcError(f"not a valid zip archive: {ex}") from ex

        infos = [i for i in zf.infolist() if not i.is_dir()]
        if not infos:
            raise NodeDlcError("DLC zip is empty")
        if len(infos) > MAX_PACK_FILES:
            raise NodeDlcError(f"too many files in DLC zip ({len(infos)})")
        if sum(i.file_size for i in infos) > MAX_PACK_UNCOMP_BYTES:
            raise NodeDlcError("DLC zip expands past size limit")

        extracted: dict[str, bytes] = {}
        for info in infos:
            fname = self._member_name(safe_bundle, info.filename)
            raw = zf.read(info)
            if Path(fname).suffix.lower() == ".upk":
                ver, lic, _g = read_upk_header_guid(raw[:256])
                if ver != 841 or lic != 2:
                    raise NodeDlcError(f"{fname} is UPK version {ver}/{lic}; BLR v1.40 requires 841/2")
            extracted[fname] = raw
        return safe_bundle, actual_sha, extracted

    def staged_pack_path(self, bundle_dir: str) -> Path:
        safe_bundle = self.validate_bundle_dir(bundle_dir)
        pcc = self.pcconsole_dir
        assert pcc is not None
        return pcc / f".pack-{safe_bundle}.part"

    def stage_chunk(self, bundle_dir: str, offset: int, total: int, data: bytes) -> dict[str, Any]:
        """Append one chunk of a large pack to its staging file. Chunks arrive in order from offset 0."""
        if not 0 < total <= MAX_PACK_ZIP_BYTES:
            raise NodeDlcError(f"staged DLC pack is {total} bytes, limit is {MAX_PACK_ZIP_BYTES}")
        path = self.staged_pack_path(bundle_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        have = path.stat().st_size if path.exists() and offset else 0
        if offset != have:
            raise NodeDlcError(f"DLC chunk at {offset}, staging file holds {have} bytes")
        if offset + len(data) > total:
            raise NodeDlcError("DLC chunk runs past the pack size")
        with open(path, "ab" if offset else "wb") as f:
            f.write(data)
        return {"received": offset + len(data), "total": total}

    def validate_pack_file(self, bundle_dir: str, path: Path, expected_sha256: str = "") -> tuple[str, str, list]:
        """The checks of validate_pack on a pack file, reading one member at a time."""
        safe_bundle = self.validate_bundle_dir(bundle_dir)
        if not path.is_file():
            raise NodeDlcError("staged DLC pack is missing")
        size = path.stat().st_size
        if size > MAX_PACK_ZIP_BYTES:
            raise NodeDlcError(f"DLC zip is {size} bytes, limit is {MAX_PACK_ZIP_BYTES}")
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(COPY_BLOCK), b""):
                h.update(block)
        actual_sha = h.hexdigest()
        if expected_sha256 and actual_sha.lower() != expected_sha256.lower():
            raise NodeDlcError(f"DLC pack sha256 mismatch ({actual_sha} != {expected_sha256})")
        try:
            zf = zipfile.ZipFile(path)
        except zipfile.BadZipFile as ex:
            raise NodeDlcError(f"not a valid zip archive: {ex}") from ex
        with zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            if not infos:
                raise NodeDlcError("DLC zip is empty")
            if len(infos) > MAX_PACK_FILES:
                raise NodeDlcError(f"too many files in DLC zip ({len(infos)})")
            if sum(i.file_size for i in infos) > MAX_PACK_UNCOMP_BYTES:
                raise NodeDlcError("DLC zip expands past size limit")
            members = []
            for info in infos:
                fname = self._member_name(safe_bundle, info.filename)
                if Path(fname).suffix.lower() == ".upk":
                    with zf.open(info) as src:
                        ver, lic, _g = read_upk_header_guid(src.read(256))
                    if ver != 841 or lic != 2:
                        raise NodeDlcError(f"{fname} is UPK version {ver}/{lic}; BLR v1.40 requires 841/2")
                members.append((info.filename, fname))
        return safe_bundle, actual_sha, members

    def apply_file(
        self,
        dlc_id: str,
        bundle_dir: str,
        path: Path,
        expected_sha256: str = "",
        manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Install a large pack from a file on disk, then delete the file."""
        safe_bundle, actual_sha, members = self.validate_pack_file(bundle_dir, path, expected_sha256)
        staging = self._fresh_staging(safe_bundle)
        file_meta: list[dict[str, Any]] = []
        with zipfile.ZipFile(path) as zf:
            for member, fname in sorted(members, key=lambda m: m[1]):
                h, n = hashlib.sha256(), 0
                with zf.open(member) as src, open(staging / fname, "wb") as dst:
                    for block in iter(lambda: src.read(COPY_BLOCK), b""):
                        h.update(block)
                        n += len(block)
                        dst.write(block)
                file_meta.append({"name": fname, "size": n, "sha256": h.hexdigest()})
        result = self._commit(dlc_id, safe_bundle, staging, file_meta, actual_sha, manifest)
        path.unlink(missing_ok=True)
        return result

    def _member_name(self, safe_bundle: str, filename: str) -> str:
        expected_prefix = f"FoxGame/DLC/PCConsole/{safe_bundle}/"
        rel = filename.replace("\\", "/").lstrip("/")
        if rel.startswith(expected_prefix):
            fname = rel[len(expected_prefix) :]
        elif "/" not in rel:
            fname = rel
        else:
            raise NodeDlcError(f"path {filename!r} is outside {expected_prefix}")
        if "/" in fname or not _SAFE_FILE_RE.fullmatch(fname):
            raise NodeDlcError(f"disallowed filename {fname!r} in DLC pack")
        suffix = Path(fname).suffix.lower()
        if suffix not in ALLOWED_SUFFIXES:
            raise NodeDlcError(f"disallowed file type {suffix!r} ({fname})")
        return fname

    def _fresh_staging(self, safe_bundle: str) -> Path:
        pcc = self.pcconsole_dir
        assert pcc is not None
        pcc.mkdir(parents=True, exist_ok=True)
        staging = pcc / f".staging-{safe_bundle}"
        backup = pcc / f".backup-{safe_bundle}"
        _rmtree_force(staging)
        if backup.exists():
            _rmtree_force(backup)
        staging.mkdir(parents=True, exist_ok=True)
        return staging

    def apply(
        self,
        dlc_id: str,
        bundle_dir: str,
        pack_bytes: bytes,
        expected_sha256: str = "",
        manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe_bundle, actual_sha, extracted = self.validate_pack(bundle_dir, pack_bytes, expected_sha256)
        staging = self._fresh_staging(safe_bundle)
        file_meta: list[dict[str, Any]] = []
        for fname, content in sorted(extracted.items()):
            (staging / fname).write_bytes(content)
            file_meta.append({
                "name": fname,
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            })
        return self._commit(dlc_id, safe_bundle, staging, file_meta, actual_sha, manifest)

    def _commit(
        self,
        dlc_id: str,
        safe_bundle: str,
        staging: Path,
        file_meta: list[dict[str, Any]],
        actual_sha: str,
        manifest: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Write the marker into the staging folder and swap it in place of the installed bundle."""
        pcc = self.pcconsole_dir
        assert pcc is not None
        target = pcc / safe_bundle
        backup = pcc / f".backup-{safe_bundle}"
        marker = {
            "dlc_id": str(dlc_id or safe_bundle.lower()),
            "name": str((manifest or {}).get("name") or safe_bundle),
            "version": str((manifest or {}).get("version") or ""),
            "bundle_dir": safe_bundle,
            "sha256": actual_sha,
            "pack_sha256": actual_sha,
            "installed_at": round(time.time(), 3),
            "files": file_meta,
        }
        (staging / DLC_MARKER).write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")

        moved_target = False
        try:
            if target.exists():
                _replace_with_retry(target, backup)
                moved_target = True
            _replace_with_retry(staging, target)
        except Exception:
            if moved_target and not target.exists() and backup.exists():
                try:
                    _replace_with_retry(backup, target)
                except OSError as rb_ex:
                    logger.error(f"failed to restore DLC backup {backup} -> {target}: {rb_ex}")
            raise
        finally:
            if staging.exists():
                _rmtree_force(staging, ignore_errors=True)
            if backup.exists():
                _rmtree_force(backup, ignore_errors=True)

        return {"bundle_dir": safe_bundle, "files": sorted(m["name"] for m in file_meta), "dlc": self.scan()}

    def remove(self, bundle_dir: str) -> dict[str, Any]:
        safe_bundle = self.validate_bundle_dir(bundle_dir)
        pcc = self.pcconsole_dir
        assert pcc is not None
        target = pcc / safe_bundle
        removed = False
        if target.is_dir():
            _rmtree_force(target)
            removed = True
        return {"bundle_dir": safe_bundle, "removed": removed, "dlc": self.scan()}
