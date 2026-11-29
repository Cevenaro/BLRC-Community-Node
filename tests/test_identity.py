"""The node key signs a challenge, tokenless boot works, and auto/2-day onboarding handles both replies."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from websockets.asyncio.server import serve  # noqa: E402

from blr_node import config as config_mod  # noqa: E402
from blr_node.identity import code_for, ensure, sign, verify  # noqa: E402
from blr_node.link import Link, request_auth  # noqa: E402
from blr_node.ue3.ticket18 import is_login_ticket, parse_chunk  # noqa: E402


class IdentityTests(unittest.TestCase):
    def test_sign_and_code_are_stable(self):
        with tempfile.TemporaryDirectory() as d:
            public, private = ensure(Path(d))
            again, _ = ensure(Path(d))
            self.assertEqual(public, again)
            self.assertEqual(len(code_for(public)), 8)
            signature = sign(private, "nonce")
            self.assertTrue(verify(public, "nonce", signature))
            self.assertFalse(verify(public, "other", signature))

    def test_control_18_is_not_a_login_ticket(self):
        text = "player-blob"
        payload = b"\x01\x00" + (len(text) + 1).to_bytes(4, "little") + text.encode("latin-1") + b"\0"
        parsed = parse_chunk(payload)
        self.assertEqual(parsed, (1, text))
        self.assertFalse(is_login_ticket(text))
        self.assertIsNone(parse_chunk(b"\x00\x00"))

    def test_env_overrides_and_tokenless_config_load(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_file = Path(d) / "config.toml"
            cfg_file.write_text('[game]\ndata_source = "shim"\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {
                "BLR_NODE_NAME": "Docker EU",
                "BLR_NODE_REGION": "EU",
                "BLR_NODE_PUBLIC_HOST": "127.0.0.1",
                "BLR_MAX_SERVERS": "6",
                "BLR_BOOT_CONCURRENCY": "2",
                "BLR_PORT_RANGE": "7777-7782",
                "BLR_AUTO_ONBOARD": "1",
            }, clear=False):
                cfg = config_mod.load(cfg_file)
            self.assertEqual(cfg.token, "")
            self.assertEqual(cfg.name, "Docker EU")
            self.assertEqual(cfg.region, "EU")
            self.assertEqual(cfg.public_host, "127.0.0.1")
            self.assertEqual(cfg.max_servers, 6)
            self.assertEqual(cfg.boot_concurrency, 2)
            self.assertEqual(cfg.port_range, (7777, 7782))
            self.assertTrue(cfg.auto_onboard)


class OnboardingClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_auth_handles_immediate_auto_approval_and_two_day_pending_disconnect(self):
        mode = "auto"

        async def join_handler(ws):
            _msg = json.loads(await ws.recv())
            if mode == "auto":
                await ws.send(json.dumps({"type": "approved", "name": "Auto Server", "auto": True}))
            else:
                await ws.send(json.dumps({"type": "pending", "code": "ABCD1234", "expires_in": 172_800}))
                # Simulate reverse-proxy closing idle WebSocket while 48h request remains persisted on Main Server
                await ws.close()

        async with serve(join_handler, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}/node"
            with tempfile.TemporaryDirectory() as d:
                res_auto = await request_auth(url, "Auto Server", "127.0.0.1", "US", d)
                self.assertEqual(res_auto["state"], "approved")
                self.assertTrue(res_auto["auto"])

                mode = "manual"
                res_wait = await request_auth(
                    url, "Manual Server", "127.0.0.1", "US", d,
                    wait=True, keep_waiting_on_close=True,
                )
                self.assertEqual(res_wait["state"], "waiting")
                self.assertGreater(res_wait["expires_in"], 172_700)

    async def test_link_auto_onboards_fresh_tokenless_node_on_first_boot(self):
        approved_keys: set[str] = set()

        async def mux_handler(ws):
            path = ws.request.path.split("?")[0]
            if path == "/node/join":
                msg = json.loads(await ws.recv())
                approved_keys.add(msg["pubkey"])
                await ws.send(json.dumps({"type": "approved", "name": msg["name"], "auto": True}))
                return
            await ws.send(json.dumps({"type": "challenge", "nonce": "n1", "time": 1}))
            hello = json.loads(await ws.recv())
            if hello.get("pubkey") not in approved_keys:
                await ws.send(json.dumps({"type": "error", "error": "this key is not approved"}))
                return
            await ws.send(json.dumps({"type": "welcome", "node_id": 7, "name": hello["name"], "tier": "community"}))
            await asyncio.sleep(0.2)

        async with serve(mux_handler, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            with tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                cfg = config_mod.Config(path=tmp / "config.toml", data_dir=tmp / "data")
                cfg.main_server = f"ws://127.0.0.1:{port}/node"
                cfg.name = "Fresh Docker Node"
                cfg.token = ""  # zero token!
                link = Link(cfg)
                task = asyncio.create_task(link.run())
                try:
                    for _ in range(50):
                        if link.onboarded and link._ws is not None:
                            break
                        await asyncio.sleep(0.1)
                    self.assertTrue(link.onboarded)
                    self.assertEqual(link.onboard_state, "approved")
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task


if __name__ == "__main__":
    unittest.main()
