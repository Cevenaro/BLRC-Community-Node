"""Manage modular drop-in DLC bundles under `<Live>/FoxGame/DLC/PCConsole/<BundleDir>/` on a blr-node."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import struct
import time
import zipfile
from pathlib import Path
from typing import Any

UPK_TAG = 0x9E2A83C1
MAX_PACK_ZIP_BYTES = 12 * 1024 * 1024
MAX_PACK_UNCOMP_BYTES = 64 * 1024 * 1024
MAX_PACK_FILES = 200

_BUNDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SAFE_FILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")
ALLOWED_SUFFIXES = {".upk", ".ini", ".int", ".tfc", ".bnk", ".wem", ".json"}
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


class NodeDlcError(ValueError):
    pass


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
    return b


class DlcStore:
    def __init__(self, live_root: Path | None):
        self.live_root = live_root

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
            return {
                "configured": self.live_root is not None,
                "dlc_root": str(pcc) if pcc is not None else "",
                "exists": False,
                "bundles": {},
            }
        bundles: dict[str, Any] = {}
        for sub in sorted(pcc.iterdir()):
            if not sub.is_dir() or sub.name.startswith("."):
                continue
            marker_file = sub / DLC_MARKER
            if sub.name.lower() in STOCK_DLC_LOWER and not marker_file.is_file():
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
        return {
            "configured": True,
            "dlc_root": str(pcc),
            "exists": True,
            "bundles": bundles,
        }

    def apply(
        self,
        dlc_id: str,
        bundle_dir: str,
        pack_bytes: bytes,
        expected_sha256: str = "",
        manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        pcc = self.pcconsole_dir
        if pcc is None:
            raise NodeDlcError("blr_exe is not configured or Live/FoxGame was not found on this node")
        safe_bundle = _check_bundle_dir(bundle_dir)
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

        expected_prefix = f"FoxGame/DLC/PCConsole/{safe_bundle}/"
        extracted: dict[str, bytes] = {}
        for info in infos:
            rel = info.filename.replace("\\", "/").lstrip("/")
            if rel.startswith(expected_prefix):
                fname = rel[len(expected_prefix) :]
            elif "/" not in rel:
                fname = rel
            else:
                raise NodeDlcError(f"path {info.filename!r} is outside {expected_prefix}")
            if "/" in fname or not _SAFE_FILE_RE.fullmatch(fname):
                raise NodeDlcError(f"disallowed filename {fname!r} in DLC pack")
            suffix = Path(fname).suffix.lower()
            if suffix not in ALLOWED_SUFFIXES:
                raise NodeDlcError(f"disallowed file type {suffix!r} ({fname})")
            raw = zf.read(info)
            if suffix == ".upk":
                ver, lic, _g = read_upk_header_guid(raw[:256])
                if ver != 841 or lic != 2:
                    raise NodeDlcError(f"{fname} is UPK version {ver}/{lic}; BLR v1.40 requires 841/2")
            extracted[fname] = raw

        pcc.mkdir(parents=True, exist_ok=True)
        staging = pcc / f".staging-{safe_bundle}"
        target = pcc / safe_bundle
        backup = pcc / f".backup-{safe_bundle}"
        for d in (staging, backup):
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)

        staging.mkdir(parents=True, exist_ok=True)
        file_meta: list[dict[str, Any]] = []
        for fname, content in sorted(extracted.items()):
            (staging / fname).write_bytes(content)
            file_meta.append({
                "name": fname,
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            })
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

        try:
            if target.exists():
                os.replace(target, backup)
            os.replace(staging, target)
        except Exception:
            if not target.exists() and backup.exists():
                os.replace(backup, target)
            raise
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)

        return {"bundle_dir": safe_bundle, "files": sorted(extracted.keys()), "dlc": self.scan()}

    def remove(self, bundle_dir: str) -> dict[str, Any]:
        pcc = self.pcconsole_dir
        if pcc is None:
            raise NodeDlcError("blr_exe is not configured on this node")
        safe_bundle = _check_bundle_dir(bundle_dir)
        target = pcc / safe_bundle
        removed = False
        if target.is_dir():
            shutil.rmtree(target)
            removed = True
        return {"bundle_dir": safe_bundle, "removed": removed, "dlc": self.scan()}
