"""Builds the Windows package of the node: Python, the libraries and the node in one zip, nothing to install first.

    python deploy/package_windows.py [--out dist] [--python-nupkg <file>]

Works on any system. Python is the Python Software Foundation's own NuGet package; every download is checked against a
SHA-256 in this folder. The zip holds:

    VERSION       "BLRC Community Node v1.12"
    python/       python.exe, which only looks in the folders below (python313._pth), never at PATH or PYTHONPATH
    app/          blr_node, native, libraries
"""
from __future__ import annotations

import argparse
import hashlib
import io
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = "3.13.17"
PYTHON_URL = f"https://api.nuget.org/v3-flatcontainer/python/{PYTHON}/python.{PYTHON}.nupkg"
PYTHON_SHA256 = "dce409744b088f94c6e37ba41f8100c384c27e029e843237364c602d30d475e5"
NAME = "blrc-community-node-windows.zip"
# Parts of Python a server never uses.
LEFT_OUT = ("include/", "libs/", "Lib/test/", "Lib/idlelib/", "Lib/tkinter/", "Lib/turtledemo/", "Lib/ensurepip/",
            "Lib/site-packages/", "Lib/venv/", "Lib/pydoc_data/", "DLLs/_test", "DLLs/_tkinter", "DLLs/tcl", "DLLs/tk",
            "pythonw.exe")
STAMP = (2026, 1, 1, 0, 0, 0)       # the same input gives the same zip


def python_files(nupkg: bytes) -> dict[str, bytes]:
    if hashlib.sha256(nupkg).hexdigest() != PYTHON_SHA256:
        raise SystemExit("the Python package does not match its SHA-256")
    files = {}
    with zipfile.ZipFile(io.BytesIO(nupkg)) as archive:
        for name in archive.namelist():
            rel = name.removeprefix("tools/")
            if name.startswith("tools/") and not name.endswith("/") and not rel.startswith(LEFT_OUT):
                files[f"python/{rel}"] = archive.read(name)
    files["python/python313._pth"] = b"Lib\nDLLs\n.\n..\\app\n..\\app\\libraries\n"
    return files


def libraries() -> dict[str, bytes]:
    files = {}
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([sys.executable, "-m", "pip", "download", "-q", "--disable-pip-version-check", "--no-deps",
                        "--platform", "win_amd64", "--python-version", "3.13", "--implementation", "cp",
                        "--only-binary=:all:", "--require-hashes", "-d", tmp,
                        "-r", str(ROOT / "deploy" / "requirements-windows.txt")], check=True)
        for wheel in sorted(Path(tmp).glob("*.whl")):
            with zipfile.ZipFile(wheel) as archive:
                for name in archive.namelist():
                    if not name.endswith("/"):
                        files[f"app/libraries/{name}"] = archive.read(name)
    return files


def node_files() -> dict[str, bytes]:
    files = {"VERSION": (ROOT / "VERSION").read_bytes(), "app/VERSION": (ROOT / "VERSION").read_bytes(),
             "LICENSE": (ROOT / "LICENSE").read_bytes()}
    for folder in ("blr_node", "native"):
        for path in sorted((ROOT / folder).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                files[f"app/{path.relative_to(ROOT).as_posix()}"] = path.read_bytes()
    return files


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "dist"))
    parser.add_argument("--python-nupkg", help="a copy of the Python package, instead of downloading it")
    args = parser.parse_args()
    if args.python_nupkg:
        nupkg = Path(args.python_nupkg).read_bytes()
    else:
        with urllib.request.urlopen(PYTHON_URL, timeout=120) as answer:
            nupkg = answer.read()
    files = {**python_files(nupkg), **libraries(), **node_files()}
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    part = out / f"{NAME}.part"
    with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, STAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, files[name])
    target = out / NAME
    shutil.move(part, target)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    print(f"{target}  {target.stat().st_size / 1e6:.1f} MB  {len(files)} files  sha256 {digest}")


if __name__ == "__main__":
    main()
