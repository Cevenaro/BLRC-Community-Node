"""Node panel: an 8-character password minimum, and protected routes stay behind the session."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blr_node.config import Config, DEFAULT_MAIN  # noqa: E402
from blr_node.link import ONBOARD_LOCK_SECONDS, Link  # noqa: E402
from blr_node.panel.auth import password_problem  # noqa: E402
from blr_node.panel.server import HttpError, Panel  # noqa: E402


def _call(base: str, method: str, path: str, body=None, cookie: str | None = None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            raw = res.read()
            payload = json.loads(raw) if raw else None
            return res.status, dict(res.headers), payload
    except urllib.error.HTTPError as ex:
        raw = ex.read()
        payload = json.loads(raw) if raw else None
        return ex.code, dict(ex.headers), payload


def _cookie(headers: dict) -> str:
    raw = headers.get("Set-Cookie") or headers.get("set-cookie") or ""
    return raw.split(";", 1)[0]


class PanelAuth(unittest.IsolatedAsyncioTestCase):
    def test_password_minimum_is_8(self):
        self.assertEqual(password_problem("1234567"), "Password must be at least 8 characters")
        self.assertIsNone(password_problem("12345678"))

    async def test_setup_and_protected_routes_stay_behind_the_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config()
            cfg.data_dir = Path(tmp)
            cfg.panel_host = "127.0.0.1"
            cfg.panel_port = 0
            cfg.name = "test-node"
            panel = Panel(cfg, supervisor=None, link=object())
            self.assertTrue(await panel.start())
            port = panel._server.sockets[0].getsockname()[1]
            base = f"http://127.0.0.1:{port}"
            code = panel.store.ensure_setup_code()
            try:
                denied, _, _ = await asyncio.to_thread(_call, base, "GET", "/api/settings")
                self.assertEqual(denied, 401)

                short, _, short_body = await asyncio.to_thread(
                    _call, base, "POST", "/api/setup/owner",
                    {"code": code, "username": "owner", "password": "1234567"})
                self.assertEqual(short, 400)
                self.assertIn("8", short_body["detail"])
                self.assertFalse(panel.store.setup_complete())

                ok, headers, body = await asyncio.to_thread(
                    _call, base, "POST", "/api/setup/owner",
                    {"code": code, "username": "owner", "password": "12345678"})
                self.assertEqual(ok, 200, body)
                self.assertEqual(body["user"]["username"], "owner")
                cookie = _cookie(headers)
                self.assertTrue(cookie.startswith("blr_node="))
            finally:
                await panel.stop()

    async def test_settings_persist_and_onboarding_defaults_to_loopback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(path=root / "config.toml", data_dir=root / "data")
            cfg.panel_host, cfg.panel_port, cfg.name = "127.0.0.1", 0, "test-node"
            panel = Panel(cfg, supervisor=None, link=Link(cfg))
            self.assertTrue(await panel.start())
            port = panel._server.sockets[0].getsockname()[1]
            base = f"http://127.0.0.1:{port}"
            code = panel.store.ensure_setup_code()
            try:
                ok, headers, body = await asyncio.to_thread(
                    _call, base, "POST", "/api/setup/owner",
                    {"code": code, "username": "owner", "password": "12345678"})
                self.assertEqual(ok, 200, body)
                cookie = _cookie(headers)
                status, _, settings = await asyncio.to_thread(_call, base, "GET", "/api/settings", None, cookie)
                self.assertEqual(status, 200)
                self.assertFalse(settings["remote_control"])
                self.assertTrue(settings["disable_remote_control"])
                self.assertEqual(settings["main_server"], DEFAULT_MAIN)

                status, _, settings = await asyncio.to_thread(
                    _call, base, "PUT", "/api/settings",
                    {"remote_control": True, "name": "com-node-1", "region": "US",
                     "max_servers": 8, "boot_concurrency": 2, "port_start": 7777, "port_end": 7788}, cookie)
                self.assertEqual(status, 200, settings)
                self.assertTrue(settings["remote_control"])
                self.assertEqual(settings["name"], "com-node-1")
                self.assertEqual(settings["max_servers"], 8)
                self.assertEqual(settings["boot_concurrency"], 2)
                self.assertEqual((settings["port_start"], settings["port_end"]), (7777, 7788))
                toml_text = (root / "config.toml").read_text(encoding="utf-8")
                self.assertIn("remote_control = true", toml_text)
                self.assertIn('name = "com-node-1"', toml_text)
                self.assertFalse(settings["turn"]["enabled"])

                status, _, settings = await asyncio.to_thread(
                    _call, base, "PUT", "/api/settings", {"turn_enabled": True}, cookie)
                self.assertEqual(status, 200, settings)
                self.assertTrue(settings["turn"]["enabled"])
                self.assertIn("enabled = true", (root / "config.toml").read_text(encoding="utf-8"))

                with mock.patch("blr_node.nat.library"):
                    status, _, settings = await asyncio.to_thread(
                        _call, base, "PUT", "/api/settings", {"nat_enabled": True}, cookie)
                self.assertEqual(status, 200, settings)
                self.assertTrue(settings["nat"]["enabled"])
                self.assertIn("[nat]\nenabled = true", (root / "config.toml").read_text(encoding="utf-8"))
                _, _, health = await asyncio.to_thread(_call, base, "GET", "/api/health")
                self.assertEqual(health["nat"], {"enabled": True, "supported": False, "error": "", "players": 0})
                with mock.patch("blr_node.nat.library", side_effect=OSError("gone")):
                    status, _, refused = await asyncio.to_thread(
                        _call, base, "PUT", "/api/settings", {"nat_enabled": True}, cookie)
                self.assertEqual(status, 400, refused)

                pw_code, pw_headers, _ = await asyncio.to_thread(
                    _call, base, "POST", "/api/auth/password",
                    {"current_password": "12345678", "new_password": "newpassword99"}, cookie)
                self.assertEqual(pw_code, 200)
                old_denied, _, _ = await asyncio.to_thread(_call, base, "GET", "/api/settings", None, cookie)
                self.assertEqual(old_denied, 401)
                cookie = _cookie(pw_headers)

                status, _, onboard = await asyncio.to_thread(_call, base, "GET", "/api/onboarding", None, cookie)
                self.assertEqual(status, 200, onboard)
                self.assertEqual(onboard["default_main"], DEFAULT_MAIN)
                self.assertEqual(len(onboard["code"]), 8)
                self.assertEqual(onboard["state"], "idle")
                self.assertFalse(onboard["onboarded"])
                self.assertFalse(onboard["locked"])
            finally:
                await panel.stop()

    def test_onboarded_pair_stays_locked_until_the_link_is_down_10_minutes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(path=root / "config.toml", data_dir=root / "data")
            link = Link(cfg)
            panel = Panel(cfg, supervisor=None, link=link)
            fresh = panel._onboarding()
            self.assertFalse(fresh["onboarded"])
            self.assertFalse(fresh["locked"])

            link.mark_onboarded()
            link.note_down()
            stamp = link.down_since
            link.note_down()
            self.assertEqual(link.down_since, stamp)
            view = panel._onboarding()
            self.assertTrue(view["onboarded"])
            self.assertTrue(view["locked"])
            self.assertLess(view["down_seconds"], ONBOARD_LOCK_SECONDS)
            with self.assertRaises(HttpError) as caught:
                panel._onboarding_request({})
            self.assertEqual(caught.exception.status, 409)

            link.down_since = time.time() - 1000
            link.note_down(reset=True)
            self.assertGreater(link.down_since, time.time() - 5)
            self.assertTrue(panel._onboarding()["locked"])

            link.down_since = time.time() - ONBOARD_LOCK_SECONDS
            open_again = panel._onboarding()
            self.assertFalse(open_again["locked"])
            self.assertGreaterEqual(open_again["down_seconds"], ONBOARD_LOCK_SECONDS)

            link._ws = object()
            self.assertTrue(panel._onboarding()["locked"])
            self.assertEqual(panel._onboarding()["down_seconds"], 0)

            restarted = Link(cfg)
            self.assertTrue(restarted.onboarded)
            self.assertTrue(restarted.onboarding_locked())


if __name__ == "__main__":
    unittest.main()
