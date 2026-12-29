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

        async def fake_internal(method, url, body=None, **kwargs):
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
        live_calls = [c for c in self.calls if c[1].endswith("/api/live/shops")]
        self.assertEqual([c[2]["action"] for c in live_calls], ["update"])
        self.assertEqual(live_calls[0][2]["params"], {"refaudio": "voice:host_b_voice"})


    async def test_unregistered_clone_voice_falls_back_to_public_voice(self):
        async def fake_internal(method, url, body=None, **kwargs):
            self.calls.append((method, url, body))
            if url.endswith("/v1/voices"):
                return 200, {"code": 0, "data": {"voices": []}}
            return 200, {"code": 0, "msg": "ok"}

        self.internal_patch.stop()
        self.internal_patch = patch.object(self.gw, "_internal", side_effect=fake_internal)
        self.internal_patch.start()

        resp = await self.client.post("/v1/shops", json={
            "action": "start", "shop_id": "shop_a",
            "refaudio": "voice:host_a", "action_pack": None,
        }, headers=self.headers())
        self.assertEqual(resp.status, 200)
        data = (await resp.json())["data"]
        self.assertEqual(data["refaudio"], "en-US-AriaNeural")
        self.assertTrue(data["voice_fallback"])
        start_call = next(c for c in self.calls if c[1].endswith("/api/live/shops") and c[2]["action"] == "start")
        self.assertEqual(start_call[2]["params"]["refaudio"], "en-US-AriaNeural")

        listed_resp = await self.client.post("/v1/shops", json={"action": "list"},
                                             headers=self.headers())
        listed = (await listed_resp.json())["data"]["shop_a"]
        self.assertEqual(listed["requested_refaudio"], "voice:host_a")
        self.assertEqual(listed["refaudio"], "en-US-AriaNeural")
        self.assertTrue(listed["voice_fallback"])

        # 音色注册后再次下发同一 voice:host_a，应生效且不再降级
        self.calls.clear()

        async def fake_registered(method, url, body=None, **kwargs):
            self.calls.append((method, url, body))
            if url.endswith("/v1/voices"):
                return 200, {"code": 0, "data": {"voices": [{"voice_id": "host_a"}]}}
            return 200, {"code": 0, "msg": "ok"}

        self.internal_patch.stop()
        self.internal_patch = patch.object(self.gw, "_internal", side_effect=fake_registered)
        self.internal_patch.start()
        upd = await self.client.post("/v1/shops", json={
            "action": "update", "shop_id": "shop_a", "refaudio": "voice:host_a",
        }, headers=self.headers())
        self.assertEqual(upd.status, 200)
        upd_data = (await upd.json())["data"]
        self.assertEqual(upd_data["refaudio"], "voice:host_a")
        self.assertFalse(upd_data["voice_fallback"])


if __name__ == "__main__":
    unittest.main()
