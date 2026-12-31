"""is_true_live 分流：1=推 Shopee，默认=推内置测试直播页面。"""

import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from server import live_gateway as gw_mod

VALID_SC = {
    "session_id": 29162169,
    "allow_status": [0],
    "allow_production": True,
    "domain_id": 23,
    "credential": {
        "error": "",
        "response": {
            "session_id": 29162169,
            "status": 0,
            "end_time": 0,
            "is_test": True,
            "stream_url_list": [{
                "domain_id": 23,
                "push_url": "rtmp://push-ws-th.lvb.shopee.cn/live",
                "push_key": "fake-key-for-unit-test",
            }],
        },
    },
}


class TrueLiveSwitchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.token_patch = patch.object(gw_mod, "TOKEN", "test-token")
        self.token_patch.start()
        self.calls = []
        self.preview_events = []

        async def fake_internal(method, url, body=None, **kwargs):
            self.calls.append((method, url, body))
            if url.endswith("/credentials"):
                return 200, {"ok": True}
            return 200, {"code": 0, "msg": "ok"}

        async def fake_watch(sid):
            return None

        def fake_ensure(sid):
            self.preview_events.append(("ensure", sid))
            return True

        def fake_stop(sid):
            self.preview_events.append(("stop", sid))

        self.app, self.gw = gw_mod.create_app()
        self.internal_patch = patch.object(self.gw, "_internal", side_effect=fake_internal)
        self.internal_patch.start()
        self.watch_patch = patch.object(self.gw, "watch_shop", side_effect=fake_watch)
        self.watch_patch.start()
        self.preview_patch = patch.object(gw_mod.preview_mod, "manager")
        mgr = self.preview_patch.start()
        mgr.return_value.ensure.side_effect = fake_ensure
        mgr.return_value.stop.side_effect = fake_stop
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        for p in (self.preview_patch, self.watch_patch, self.internal_patch, self.token_patch):
            if p:
                p.stop()

    def headers(self):
        return {"X-Gateway-Token": "test-token"}

    async def test_start_default_goes_to_preview_and_never_credentials(self):
        resp = await self.client.post("/v1/shops", json={
            "action": "start", "shop_id": "shop_a",
            "avatar": "avatar_a", "refaudio": "en-US-AriaNeural",
            "stream_config": VALID_SC,
        }, headers=self.headers())
        self.assertEqual(resp.status, 200)
        data = (await resp.json())["data"]
        self.assertFalse(data["is_true_live"])
        self.assertEqual(data["destination"], "preview")
        self.assertTrue(data["preview_url"].endswith("/preview/shop_a"))
        self.assertTrue(data["stream_config_ignored"])
        self.assertFalse(any(c[1].endswith("/credentials") for c in self.calls))
        self.assertTrue(any(c[1].endswith("/stop") for c in self.calls))
        self.assertIn(("ensure", "shop_a"), self.preview_events)

        listed = (await (await self.client.post("/v1/shops", json={"action": "list"},
                                                headers=self.headers())).json())["data"]
        self.assertFalse(listed["shop_a"]["is_true_live"])
        self.assertEqual(listed["shop_a"]["destination"], "preview")

    async def test_start_with_is_true_live_1_pushes_to_shopee(self):
        resp = await self.client.post("/v1/shops", json={
            "action": "start", "shop_id": "shop_b",
            "avatar": "avatar_b", "refaudio": "en-US-AriaNeural",
            "is_true_live": 1, "stream_config": VALID_SC,
        }, headers=self.headers())
        self.assertEqual(resp.status, 200)
        data = (await resp.json())["data"]
        self.assertTrue(data["is_true_live"])
        self.assertEqual(data["destination"], "shopee")
        self.assertTrue(any(c[1].endswith("/credentials") for c in self.calls))
        self.assertNotIn(("ensure", "shop_b"), self.preview_events)

    async def test_is_true_live_1_requires_stream_config(self):
        resp = await self.client.post("/v1/shops", json={
            "action": "start", "shop_id": "shop_b",
            "is_true_live": 1,
        }, headers=self.headers())
        self.assertEqual(resp.status, 400)
        self.assertIn("stream_config required", (await resp.json())["msg"])

    async def test_invalid_is_true_live(self):
        resp = await self.client.post("/v1/shops", json={
            "action": "start", "shop_id": "shop_a",
            "is_true_live": "yes",
        }, headers=self.headers())
        self.assertEqual(resp.status, 400)
        self.assertIn("invalid is_true_live", (await resp.json())["msg"])

    async def test_update_switches_preview_to_shopee_and_back(self):
        await self.client.post("/v1/shops", json={
            "action": "start", "shop_id": "shop_a", "is_true_live": 0,
        }, headers=self.headers())
        self.calls.clear()
        self.preview_events.clear()

        up = await self.client.post("/v1/shops", json={
            "action": "update", "shop_id": "shop_a",
            "is_true_live": 1, "stream_config": VALID_SC,
        }, headers=self.headers())
        self.assertEqual(up.status, 200)
        self.assertTrue((await up.json())["data"]["is_true_live"])
        self.assertTrue(any(c[1].endswith("/credentials") for c in self.calls))
        self.assertIn(("stop", "shop_a"), self.preview_events)

        self.calls.clear()
        self.preview_events.clear()
        down = await self.client.post("/v1/shops", json={
            "action": "update", "shop_id": "shop_a", "is_true_live": 0,
        }, headers=self.headers())
        self.assertEqual(down.status, 200)
        self.assertFalse((await down.json())["data"]["is_true_live"])
        self.assertTrue(any(c[1].endswith("/stop") for c in self.calls))
        self.assertIn(("ensure", "shop_a"), self.preview_events)

    async def test_stop_stops_preview_worker(self):
        await self.client.post("/v1/shops", json={
            "action": "start", "shop_id": "shop_a",
        }, headers=self.headers())
        self.preview_events.clear()
        resp = await self.client.post("/v1/shops", json={
            "action": "stop", "shop_id": "shop_a",
        }, headers=self.headers())
        self.assertEqual(resp.status, 200)
        self.assertIn(("stop", "shop_a"), self.preview_events)

    async def test_preview_page_and_js(self):
        page = await self.client.get("/preview/shop_a")
        self.assertEqual(page.status, 200)
        self.assertIn("text/html", page.headers.get("Content-Type", ""))
        body = await page.text()
        self.assertIn("测试直播 · 未推 Shopee", body)
        self.assertIn('const SHOP_ID = "shop_a"', body)
        self.assertIn("'/preview/flv/' + encodeURIComponent(SHOP_ID)", body)

        js = await self.client.get("/preview/flv.min.js")
        self.assertEqual(js.status, 200)
        self.assertGreater(len(await js.read()), 10000)
        # HLS 兼容路由仍保留
        hls_js = await self.client.get("/preview/hls.min.js")
        self.assertEqual(hls_js.status, 200)


if __name__ == "__main__":
    unittest.main()
