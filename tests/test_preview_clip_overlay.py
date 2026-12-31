"""测试页把编排端 play_clip 的展示片段叠加可视化（不切真实推流源）。

record 模式下 play_clip 只记录/回传事件，测试页据此叠加播放同一份 clip
资产，便于验收"商品展示视频"；真实推流切源仍需 LIVE_CLIP_PLAYBACK_MODE=switch。
"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from server import live_gateway as gw_mod
from server import test_live_preview as preview_mod


class PreviewClipOverlayTest(unittest.IsolatedAsyncioTestCase):
    def test_preview_page_contains_clip_overlay(self):
        page = preview_mod.render_preview_page("961649735")
        self.assertIn('id="clipv"', page)
        self.assertIn("clip_playback_started", page)
        self.assertIn("/v1/clip-assets/", page)
        self.assertIn("clip_playback_done", page)
        # 只读页面不能重新引入自发话术/推送
        self.assertNotIn("/preview/speak/", page)

    async def test_preview_events_forwards_clip_fields_only(self):
        tok = patch.object(gw_mod, "TOKEN", "test-token")
        tok.start()
        self.addCleanup(tok.stop)
        app, gw = gw_mod.create_app()
        gw.shops["961649735"] = gw_mod.ShopState(shop_id="961649735")
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/preview/events/961649735")
            first = await asyncio.wait_for(resp.content.readline(), 3)
            self.assertIn(b"ready", first)
            await gw._emit({
                "event": "clip_playback", "status": "clip_playback_started",
                "shop_id": "961649735", "asset_id": "display_demo",
                "duration": 5.084, "mode": "record",
                "request_id": "rid-clip-1", "callback_url": "https://internal/secret",
                "credential": "must-not-leak",
            })
            data = None
            for _ in range(8):
                line = await asyncio.wait_for(resp.content.readline(), 3)
                if line.startswith(b"data: ") and len(line.strip()) > 8:
                    data = json.loads(line[6:].decode("utf-8"))
                    if data.get("event") == "clip_playback":
                        break
            self.assertIsNotNone(data, "应收到 clip 事件数据行")
            self.assertEqual(data["asset_id"], "display_demo")
            self.assertEqual(data["duration"], 5.084)
            self.assertEqual(data["mode"], "record")
            for secret in ("callback_url", "credential"):
                self.assertNotIn(secret, data, "测试页事件不得泄露内部字段")
            await resp.release()
        finally:
            await client.close()

    async def test_record_done_event_carries_shop_and_asset(self):
        app, gw = gw_mod.create_app()
        emitted = []
        gw.clips = type("FakeClips", (), {"playback_finish": AsyncMock()})()

        async def fake_emit(ev):
            emitted.append(ev)

        with patch.object(gw, "_emit", side_effect=fake_emit):
            await gw._finish_playback_after(
                "961649735", "display_demo", "rid-clip-1", 0.01, "run-1", "")
        self.assertEqual(len(emitted), 1)
        ev = emitted[0]
        self.assertEqual(ev["status"], "clip_playback_done")
        self.assertEqual(ev["shop_id"], "961649735")
        self.assertEqual(ev["asset_id"], "display_demo")
        self.assertEqual(ev["request_id"], "rid-clip-1")


if __name__ == "__main__":
    unittest.main()
