"""开播前 shop_id + 音色绑定：start/update 参数透传与显式空手动作包。"""

import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from server import live_gateway as gw_mod


class ShopBindingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.token_patch = patch.object(gw_mod, "TOKEN", "test-token")
        self.token_patch.start()
        self.app, self.gw = gw_mod.create_app()
        self.calls = []

        async def fake_internal(method, url, body=None):
            self.calls.append((method, url, body))
            return 200, {"code": 0, "msg": "ok"}

        async def fake_watch(sid):
            return None

        self.internal_patch = patch.object(self.gw, "_internal", side_effect=fake_internal)
        self.internal_patch.start()
        self.watch_patch = patch.object(self.gw, "watch_shop", side_effect=fake_watch)
        self.watch_patch.start()
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        for p in (self.watch_patch, self.internal_patch, self.token_patch):
            p.stop()

    def headers(self):
        return {"X-Gateway-Token": "test-token"}

    async def test_start_binds_shop_id_avatar_and_refaudio(self):
        body = {
            "action": "start",
            "shop_id": "shop_b",
            "avatar": "host_b_idle_1080",
            "refaudio": "voice:host_b_voice",
            "action_pack": None,
            "run_id": "run_1",
        }
        resp = await self.client.post("/v1/shops", json=body, headers=self.headers())
        self.assertEqual(resp.status, 200)
        data = (await resp.json())["data"]
        self.assertEqual(data["shop_id"], "shop_b")
        self.assertEqual(data["status"], "started")

        start_call = next(c for c in self.calls if c[1].endswith("/api/live/shops") and c[2]["action"] == "start")
        params = start_call[2]["params"]
        self.assertEqual(params["avatar"], "host_b_idle_1080")
        self.assertEqual(params["refaudio"], "voice:host_b_voice")
        self.assertIn("action_pack", params)
        self.assertIsNone(params["action_pack"])

        listed = await self.client.post("/v1/shops", json={"action": "list"}, headers=self.headers())
        self.assertEqual(listed.status, 200)
        self.assertEqual((await listed.json())["data"]["shop_b"]["refaudio"], "voice:host_b_voice")

    async def test_update_refaudio_only_does_not_rebuild_session(self):
        await self.client.post("/v1/shops", json={
            "action": "start", "shop_id": "shop_b",
            "avatar": "host_b_idle_1080", "refaudio": "en-US-JennyNeural",
            "action_pack": None,
        }, headers=self.headers())
        self.calls.clear()

        resp = await self.client.post("/v1/shops", json={
            "action": "update", "shop_id": "shop_b", "refaudio": "voice:host_b_voice",
        }, headers=self.headers())
        self.assertEqual(resp.status, 200)
        data = (await resp.json())["data"]
        self.assertEqual(data["refaudio"], "voice:host_b_voice")
        self.assertEqual([c[2]["action"] for c in self.calls], ["update"])
        self.assertEqual(self.calls[0][2]["params"], {"refaudio": "voice:host_b_voice"})


if __name__ == "__main__":
    unittest.main()
