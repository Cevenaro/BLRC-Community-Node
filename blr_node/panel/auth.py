"""One local owner for the node panel. The password is PBKDF2 (stdlib); Wine does not need a bcrypt wheel.

The minimum length is 8 characters. There is no 72-byte ceiling: that limit belongs
to bcrypt, which this hash does not use.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from pathlib import Path

from ..fsutil import atomic_write

PASSWORD_MIN_LENGTH = 8
ITERATIONS = 200_000
SESSION_IDLE = 12 * 3600
COOKIE = "blr_node"
_USERNAME = re.compile(r"[A-Za-z0-9_-]{1,32}")


def password_problem(password: str) -> str | None:
    if len(password or "") < PASSWORD_MIN_LENGTH:
        return f"Password must be at least {PASSWORD_MIN_LENGTH} characters"
    return None


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(rounds))
        return hmac.compare_digest(got.hex(), digest_hex)
    except (TypeError, ValueError):
        return False


def _same(a: str, b: str) -> bool:
    try:
        return hmac.compare_digest(a, b)
    except (TypeError, ValueError):
        return False


class PanelStore:
    """`data/panel.json` plus in-memory sessions. The setup code is kept only until the owner is created."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._sessions: dict[str, dict] = {}
        self._lock = threading.Lock()

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict) -> None:
        atomic_write(self.path, json.dumps(data, indent=2) + "\n", private=True)

    def setup_complete(self) -> bool:
        return bool(self._read().get("password_hash"))

    def ensure_setup_code(self) -> str | None:
        """The code to print in the node log. None once an owner exists. Stable across restarts until then."""
        if self.setup_complete():
            return None
        data = self._read()
        code = data.get("setup_code")
        if not isinstance(code, str) or len(code) < 6:
            code = secrets.token_hex(4)
            data["setup_code"] = code
            self._write(data)
        return code

    def set_setup_code(self, code: str) -> None:
        """A code chosen by the installer. Nothing changes once an owner exists."""
        code = code.strip().lower()
        if not re.fullmatch(r"[a-z0-9]{6,64}", code):
            raise ValueError("a setup code has 6 to 64 letters and digits")
        if not self.setup_complete():
            self._write({**self._read(), "setup_code": code, "chosen": True})

    def setup_code_chosen(self) -> bool:
        """The installer has the code, so nobody needs to read it in the log, which other accounts can open."""
        return bool(self._read().get("chosen"))

    def code_ok(self, code: str) -> bool:
        expected = self._read().get("setup_code") or ""
        given = (code or "").strip().lower()
        return bool(expected) and _same(str(expected).lower(), given)

    def create_owner(self, code: str, username: str, password: str) -> str:
        problem = password_problem(password)
        if problem:
            raise ValueError(problem)
        if self.setup_complete():
            raise ValueError("An owner already exists")
        if not self.code_ok(code):
            raise ValueError("That setup code is not right")
        name = (username or "").strip()
        if not _USERNAME.fullmatch(name):
            raise ValueError("Username must be 1-32 letters, numbers, _ or -")
        self._write({"username": name, "password_hash": hash_password(password)})
        return self.open_session(name)

    def login(self, username: str, password: str) -> str | None:
        data = self._read()
        stored = data.get("password_hash") or ""
        if not stored:
            return None
        # Always run PBKDF2 so a wrong username is not faster than a wrong password.
        good = verify_password(password or "", stored)
        if not good or not _same((username or "").strip(), data.get("username") or ""):
            return None
        return self.open_session(data["username"])

    def open_session(self, username: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[token] = {"user": username, "seen": time.time()}
        return token

    def user_for(self, token: str) -> str | None:
        if not token:
            return None
        with self._lock:
            ses = self._sessions.get(token)
            if not ses:
                return None
            if time.time() - ses["seen"] > SESSION_IDLE:
                self._sessions.pop(token, None)
                return None
            ses["seen"] = time.time()
            return ses["user"]

    def logout(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token or "", None)

    def change_password(self, current_password: str, new_password: str) -> str:
        """Verifies the current password, writes the new PBKDF2 hash, invalidates old sessions, and opens a fresh one."""
        data = self._read()
        stored = data.get("password_hash") or ""
        name = data.get("username") or ""
        if not stored or not name:
            raise ValueError("Set up the panel owner first")
        if not verify_password(current_password or "", stored):
            raise ValueError("Current password is wrong")
        problem = password_problem(new_password)
        if problem:
            raise ValueError(problem)
        data["password_hash"] = hash_password(new_password)
        self._write(data)
        with self._lock:
            self._sessions.clear()
        return self.open_session(name)

    def username(self) -> str | None:
        name = self._read().get("username")
        return name if isinstance(name, str) and name else None
