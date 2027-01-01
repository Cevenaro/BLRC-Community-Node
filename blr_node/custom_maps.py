"""Custom maps: map packs somebody put into `<Live>/FoxGame/DLC/PCConsole/<folder>/`, next to the game's own DLC.

The game describes every map in a FoxMapInfo.ini, so the node reads the same file: name, level package and game modes.
Found maps go into the catalog, which is what the Web Panel, the rotation checks and the game servers use.

A map is *approved* when its folder holds exactly the files of a mod on the Main Server's list (GET /mods): same names,
same sizes, same SHA-256, signed by the publisher. Any other map works too, but only on servers the node does not report,
so they never show up in the in-game server browser. This tells an honest host what is listed and why; a player's own game
checks its files itself.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import threading
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import catalog, log
from .clientpack import AUDIO, TEXTURES
from .dlc import DLC_MARKER, RESERVED_INVALID_DIRS, STOCK_DLC_LOWER, live_root_from_exe
from .fsutil import atomic_write

logger = log.get("Maps")

REFRESH_SECONDS = 300.0
LIST_FILE = "approved-maps.json"
MAX_LIST_BYTES = 16 * 2 ** 20
MAX_INI_BYTES = 2 ** 20
INI_SUFFIX = "foxmapinfo.ini"
NOT_FOR_SERVERS = tuple(pattern.lstrip("*") for pattern in (TEXTURES, *AUDIO))
MAP_CLASS = "foxdataprovider_mapinfo"
# A package name ends up in a travel URL and in console commands.
_PACKAGE = re.compile(r"[A-Za-z][A-Za-z0-9_]{1,62}")


class ListError(ValueError):
    pass


@dataclass(frozen=True)
class CustomMap(catalog.MapInfo):
    folder: str = ""
    approved: bool = False
    mod_id: str = ""
    mod_version: str = ""
    reason: str = ""      # why it is not approved


def _decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    return data.decode("utf-8-sig") if data[:3] == b"\xef\xbb\xbf" else data.decode("latin-1")


def parse_map_info(text: str) -> list[dict]:
    """The `[<provider> FoxDataProvider_MapInfo]` sections: provider, package, name and modes (as abbreviations)."""
    found: list[dict] = []
    current: dict | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] in ";#":
            continue
        if line[0] == "[":
            provider, _, kind = line.strip("[]").strip().partition(" ")
            current = None
            if kind.strip().lower().rpartition(".")[2] == MAP_CLASS:
                current = {"provider": provider, "package": "", "name": "", "modes": []}
                found.append(current)
            continue
        key, sep, value = line.partition("=")
        if current is None or not sep:
            continue
        key, value = key.strip().lower(), value.strip().strip('"')
        if key == "mapname":
            current["package"] = value
        elif key == "friendlyname":
            current["name"] = value
        elif key.lstrip("+.!-") == "supportedgamemodes":
            if key[0] == "-":
                continue
            if key[0] not in "+.":     # without a +, the line replaces the list
                current["modes"] = []
            mode = catalog.find_mode(value)
            if mode is not None and mode.abbreviation not in current["modes"]:
                current["modes"].append(mode.abbreviation)
    return found


def _read_folder(folder: Path) -> tuple[dict[str, Path], list[dict]]:
    """The files of a map folder by lowercase name, and the map sections of its FoxMapInfo.ini."""
    files = {p.name.lower(): p for p in folder.iterdir() if p.is_file()}
    infos = [p for n, p in sorted(files.items()) if n.endswith(INI_SUFFIX) and p.stat().st_size <= MAX_INI_BYTES]
    return files, [s for p in infos for s in parse_map_info(_decode(p.read_bytes()))]


def _custom_folders(pcconsole: Path) -> list[Path]:
    """Every folder that is not part of the game."""
    return [p for p in sorted(pcconsole.iterdir(), key=lambda p: p.name.lower())
            if not p.name.startswith(".") and p.name.lower() not in STOCK_DLC_LOWER | RESERVED_INVALID_DIRS and p.is_dir()]


def _builtin_names() -> set[str]:
    return {n.lower() for m in catalog.MAPS for n in (m.package, m.provider)}


def map_folders(pcconsole: Path | None) -> list[str]:
    """The folders that add a map to the game, also the ones that cannot be used. Each map that the game loads gets a
    number, so a game server loads only the folders it needs."""
    if pcconsole is None or not pcconsole.is_dir():
        return []
    builtin, found = _builtin_names(), []
    for folder in _custom_folders(pcconsole):
        try:
            sections = _read_folder(folder)[1]
        except (OSError, UnicodeError):
            continue
        if any(not {s["package"].lower(), s["provider"].lower()} & builtin for s in sections):
            found.append(folder.name)
    return found


def _display_name(text: str, package: str) -> str:
    text = "".join(c for c in text if c.isprintable()).strip()
    return package if not text or "<" in text else text[:40]     # <Strings:...> is a key of a localization file


def scan(pcconsole: Path | None) -> tuple[list[CustomMap], list[str]]:
    """The custom maps under FoxGame/DLC/PCConsole, and what is wrong with the ones that cannot be used."""
    maps: list[CustomMap] = []
    problems: list[str] = []
    if pcconsole is None or not pcconsole.is_dir():
        return maps, problems
    builtin = _builtin_names()
    taken: dict[str, str] = {}
    for folder in _custom_folders(pcconsole):
        name = folder.name
        try:
            files, sections = _read_folder(folder)
        except (OSError, UnicodeError) as ex:
            problems.append(f"{name}: cannot be read ({ex})")
            continue
        for s in sections:
            package, provider = s["package"], s["provider"]
            keys = {package.lower(), provider.lower()}
            if keys & builtin:          # the v3.02 pack, or a folder that replaces a map of the game
                continue
            if not _PACKAGE.fullmatch(package) or not _PACKAGE.fullmatch(provider):
                problems.append(f"{name}: {package or provider!r} is not a usable map name")
            elif f"{package}.upk".lower() not in files:
                problems.append(f"{name}: {package}.upk is missing")
            elif not s["modes"]:
                problems.append(f"{name}: {package} names no game mode (SupportedGameModes)")
            elif clash := next((taken[k] for k in keys if k in taken), ""):
                problems.append(f"{name}: {package} is already in the folder {clash}")
            else:
                taken |= dict.fromkeys(keys, name)
                maps.append(CustomMap(-1, provider, package, _display_name(s["name"], package), tuple(s["modes"]),
                                      "custom", False, f"Custom map from the folder {name}", folder=name))
    return maps, problems


def register(blr_exe: str | Path) -> None:
    """Puts the maps in the catalog before anything checks a rotation. MapLibrary adds what is approved later."""
    catalog.CUSTOM_MAPS[:] = scan(pcconsole_of(blr_exe))[0]


def pcconsole_of(blr_exe: str | Path) -> Path | None:
    root = live_root_from_exe(blr_exe)
    return root / "FoxGame" / "DLC" / "PCConsole" if root is not None else None


# ---- the approved list ----------------------------------------------------------------------------------------------

def list_url(node_url: str) -> str:
    """ws(s)://host[:port]/node -> http(s)://host[:port]/mods"""
    return "http" + node_url.rstrip("/").removesuffix("/node").removeprefix("ws") + "/mods"


def _get(url: str) -> bytes:
    from .link import _tls_context
    if not url.startswith(("http://", "https://")):
        raise ListError(f"not a web address: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "blr-node"})
    context = _tls_context("wss://") if url.startswith("https://") else None
    with urllib.request.urlopen(request, timeout=10, context=context) as reply:
        data = reply.read(MAX_LIST_BYTES + 1)
    if len(data) > MAX_LIST_BYTES:
        raise ListError("the list is too large")
    return data


def _verified(item: dict, publisher_keys: tuple[str, ...]) -> dict:
    """The mod, or ListError unless one of the publisher keys signed exactly this text."""
    text, signature = item["signed_mod"], item["signature"]
    if signature.get("alg") != "ed25519" or signature.get("public_key") not in publisher_keys:
        raise ListError("not signed by the publisher key")
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(signature["public_key"])).verify(
            base64.b64decode(signature["signature"]), text.encode("utf-8"))
    except InvalidSignature:
        raise ListError("the signature does not match") from None
    mod = json.loads(text)
    files = {str(f["path"]).lower(): (int(f["size"]), str(f["sha256"]).lower()) for f in mod["files"]}
    return {"id": str(mod["id"]), "name": str(mod["name"]), "version": str(mod["version"]), "files": files,
            "maps": {str(m["map"]).lower() for m in mod["maps"]}}


def parse_list(data: bytes, publisher_keys: tuple[str, ...]) -> list[dict]:
    """The approved mods. One bad entry does not take the others with it."""
    mods = []
    for item in json.loads(data)["mods"]:
        if item.get("status") != "approved":
            continue
        try:
            mods.append(_verified(item, publisher_keys))
        except (ValueError, KeyError, TypeError, AttributeError) as ex:
            logger.warning(f"an entry of the approved list was ignored: {ex!r}")
    return mods


class MapLibrary:
    """Keeps the custom maps of the catalog up to date: what is in the folder, and what of it is approved."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.mods: list[dict] = []
        self.problems: list[str] = []
        self._hashes: dict[Path, tuple[int, int, str]] = {}    # size, mtime_ns, sha256
        self._said: set[str] = set()
        self._lock = asyncio.Lock()
        self._scanning = threading.Lock()
        try:
            self.mods = parse_list((cfg.data_dir / LIST_FILE).read_bytes(), cfg.map_publisher_keys)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as ex:
            logger.warning(f"{LIST_FILE} is damaged, waiting for the Main Server: {ex!r}")

    def _sha256(self, path: Path) -> str:
        st = path.stat()
        known = self._hashes.get(path)
        if known is None or known[:2] != (st.st_size, st.st_mtime_ns):
            with path.open("rb") as f:
                known = (st.st_size, st.st_mtime_ns, hashlib.file_digest(f, "sha256").hexdigest())
            self._hashes[path] = known
        return known[2]

    def _approve(self, folder: Path, packages: set[str]) -> tuple[dict | None, str]:
        """The approved mod whose files are exactly those of this folder, or why there is none."""
        mods = [m for m in self.mods if packages & m["maps"]]
        if not mods:
            return None, "It is not on the approved list"
        mod = mods[0]
        label = f"the approved {mod['name']} {mod['version']}"
        if not packages <= mod["maps"]:
            return None, f"The folder has maps that are not in {label}"
        seen = set()
        for path in sorted(folder.rglob("*")):
            rel = path.relative_to(folder).as_posix()
            if path.is_dir() or rel == DLC_MARKER:
                continue
            want = mod["files"].get(rel.lower())
            if want is None:
                return None, f"{rel} is not part of {label}"
            if path.stat().st_size != want[0] or self._sha256(path) != want[1]:
                return None, f"{rel} differs from {label}"
            seen.add(rel.lower())
        # A dedicated server never reads textures and sounds, so build-client leaves them out.
        missing = sorted(f for f in mod["files"] if f not in seen and not f.endswith(NOT_FOR_SERVERS))
        return (None, f"{missing[0]} of {label} is missing") if missing else (mod, "")

    def rescan(self) -> None:
        """Reads the folder again. Files are hashed once, and only for a map that is on the approved list."""
        with self._scanning:
            self._rescan()

    def _rescan(self) -> None:
        root = pcconsole_of(self.cfg.blr_exe)
        maps, problems = scan(root)
        by_folder: dict[str, tuple[dict | None, str]] = {}
        for folder in {m.folder for m in maps}:
            try:
                by_folder[folder] = self._approve(root / folder, {m.package.lower() for m in maps if m.folder == folder})
            except OSError as ex:
                by_folder[folder] = None, f"The files cannot be read ({ex})"
        out = []
        for m in maps:
            mod, reason = by_folder[m.folder]
            out.append(replace(m, approved=mod is not None, mod_id=mod["id"] if mod else "",
                               mod_version=mod["version"] if mod else "", reason=reason))
        catalog.CUSTOM_MAPS[:] = out
        self.problems = problems
        notes = {f"{m.name}: approved ({m.mod_id} {m.mod_version})" if m.approved
                 else f"{m.name}: this PC only. {m.reason}" for m in out}
        for note in sorted(notes - self._said):
            logger.info(note)
        for problem in sorted(set(problems) - self._said):
            logger.warning(problem)
        self._said = notes | set(problems)

    async def prepare(self) -> None:
        """Before the first game server starts: what is approved decides which maps it loads."""
        if (self.cfg.data_dir / LIST_FILE).exists() or not catalog.CUSTOM_MAPS:
            await asyncio.to_thread(self.rescan)
        else:
            await self.refresh()

    async def refresh(self) -> None:
        """Gets the approved list, then reads the folder. Without an answer the last list stays in use."""
        async with self._lock:
            url = list_url(self.cfg.effective_main_url())
            try:
                data = await asyncio.to_thread(_get, url)
                self.mods = parse_list(data, self.cfg.map_publisher_keys)
                await asyncio.to_thread(atomic_write, self.cfg.data_dir / LIST_FILE, data.decode("utf-8"))
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as ex:
                logger.debug(f"no approved list from the Main Server: {ex!r}")
            await asyncio.to_thread(self.rescan)

    async def forget(self) -> None:
        """Nothing is approved on a Main Server without a list, also not what another one approved before."""
        async with self._lock:
            self.mods = []
            await asyncio.to_thread(atomic_write, self.cfg.data_dir / LIST_FILE, '{"mods": []}')
            await asyncio.to_thread(self.rescan)

    async def run(self) -> None:
        """First with the list saved last time, so an approved server is not hidden while the Main Server is away."""
        fetch = False
        while True:
            try:
                if not fetch:
                    await asyncio.to_thread(self.rescan)
                    fetch = True
                await self.refresh()
            except Exception:       # a bug here must not end the node
                logger.exception("reading the custom maps failed")
            await asyncio.sleep(REFRESH_SECONDS)


# ---- what the Main Server hears ------------------------------------------------------------------------------------

def _custom(names) -> list[CustomMap]:
    found = {}
    for name in names:
        info = catalog.find_map(name)
        if isinstance(info, CustomMap):
            found[info.package] = info
    return list(found.values())


def unapproved(names) -> list[str]:
    """Display names of the maps among `names` that keep a server out of the in-game browser."""
    return [m.name for m in _custom(names) if not m.approved]


def folders_of(names) -> list[str]:
    """The map folders that a server with these maps loads, in this order."""
    return list(dict.fromkeys(m.folder for m in _custom(names)))


def _maps_in(folders) -> list[CustomMap]:
    return [m for folder in folders for m in catalog.CUSTOM_MAPS if m.folder == folder]


def names_in(folders) -> list[str]:
    return [m.name for m in _maps_in(folders)]


def unapproved_in(folders) -> list[str]:
    """Display names of the maps in these folders that keep a server out of the in-game browser."""
    return [m.name for m in _maps_in(folders) if not m.approved]


def mods_of(folders) -> list[dict]:
    """The approved mods in these folders, as the Main Server wants them in a server report. The order is the order in
    which the game server loaded them: players load the same list, and the order gives each map its number."""
    return [{"id": i, "version": v} for i, v in dict.fromkeys(
        (m.mod_id, m.mod_version) for m in _maps_in(folders) if m.approved)]


def listed(servers: list[dict]) -> list[dict]:
    """The servers to report. One that is left out is never listed."""
    return [s for s in servers if not s.get("unapproved_maps")]
