"""测试直播页话术显示与页面 speak（仅测试模式）"""
import asyncio
import json
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from server import live_gateway as gw_mod
from tests.test_true_live_switch import VALID_SC


class PreviewScriptTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.token_patch = patch.object(gw_mod, "TOKEN", "test-token")
        self.token_patch.start()
        self.calls = []

        async def fake_internal(method, url, body=None, **kwargs):
            self.calls.append((method, url, body))
            if url.endswith("/credentials"):
                return 200, {"ok": True}
            return 200, {"code": 0, "msg": "ok"}

        async def fake_watch(sid):
            return None

        self.app, self.gw = gw_mod.create_app()
        self.internal_patch = patch.object(self.gw, "_internal", side_effect=fake_internal)
        self.internal_patch.start()
        self.watch_patch = patch.object(self.gw, "watch_shop", side_effect=fake_watch)
        self.watch_patch.start()
        self.preview_patch = patch.object(gw_mod.preview_mod, "manager")
        mgr = self.preview_patch.start()
        mgr.return_value.ensure.return_value = True
        mgr.return_value.stop.return_value = None
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        for p in (self.preview_patch, self.watch_patch, self.internal_patch, self.token_patch):
            if p:
                p.stop()

    async def _start(self, true_live=False):
        body = {"action": "start", "shop_id": "shop_a", "avatar": "avatar_x",
                "refaudio": "en-US-AriaNeural", "action_pack": None, "run_id": "r1"}
        if true_live:
            body["is_true_live"] = 1
            body["stream_config"] = VALID_SC
        r = await self.client.post("/v1/shops", json=body,
                                   headers={"X-Gateway-Token": "test-token"})
        self.assertEqual(r.status, 200)
        return await r.json()

    async def test_page_renders_subtitle_and_speak_controls(self):
        r = await self.client.get("/preview/shop_a")
        self.assertEqual(r.status, 200)
        html_text = await r.text()
        for kw in ("实时话术", "正在播报", "让主播说出来", "自动演示话术",
                   "/preview/events/", "/preview/speak/", "EventSource"):
            self.assertIn(kw, html_text)

    async def test_preview_speak_works_in_test_mode(self):
        await self._start(False)
        r = await self.client.post("/preview/speak/shop_a",
                                   json={"text": "Welcome to our live demo.", "request_id": "preview-t1"})
        self.assertEqual(r.status, 200)
        data = await r.json()
        self.assertEqual(data["code"], 0)
        self.assertTrue(data["data"]["accepted"])
        human_calls = [c for c in self.calls if str(c[1]).endswith("/human")]
        self.assertEqual(len(human_calls), 1)
        self.assertEqual(human_calls[0][2]["text"], "Welcome to our live demo.")
        self.assertEqual(human_calls[0][2]["request_id"], "preview-t1")

        # 幂等
        r2 = await self.client.post("/preview/speak/shop_a",
                                    json={"text": "again", "request_id": "preview-t1"})
        self.assertTrue((await r2.json())["data"]["duplicate"])
        self.assertEqual(len([c for c in self.calls if str(c[1]).endswith("/human")]), 1)

    async def test_preview_speak_blocked_in_true_live_mode(self):
        await self._start(true_live=True)
        r = await self.client.post("/preview/speak/shop_a",
                                   json={"text": "should be blocked", "request_id": "preview-t2"})
        self.assertEqual(r.status, 400)
        body = await r.json()
        self.assertIn("true_live", body["msg"])
        self.assertEqual([c for c in self.calls if str(c[1]).endswith("/human")], [])

    async def test_preview_events_only_exposes_allowlisted_fields(self):
        await self._start(False)
        await self.gw._emit({
            "event": "status", "shop_id": "shop_a", "status": "start",
            "text": "Hello from orchestrator", "request_id": "orch-r1",
            "callback_url": "https://secret.example/hook", "run_id": "r1",
            "payload": {"internal": "secret"},
        })
        r = await self.client.get("/preview/events/shop_a")
        self.assertEqual(r.status, 200)

        async def read_text_event():
            async for line in r.content:
                s = line.decode("utf-8", "replace").strip()
                if not s.startswith("data: ") or s[6:].strip() in ("", "{}"):
                    continue
                d = json.loads(s[6:])
                if d.get("text"):
                    return d
            return None

        ev = await asyncio.wait_for(read_text_event(), timeout=5)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["text"], "Hello from orchestrator")
        self.assertEqual(ev["status"], "start")
        for secret in ("callback_url", "payload", "run_id"):
            self.assertNotIn(secret, ev)

    async def test_preview_speak_cjk_auto_switches_voice(self):
        await self._start(False)
        r = await self.client.post("/preview/speak/shop_a",
                                   json={"text": "欢迎来到直播间，今天带来充电宝。",
                                         "request_id": "preview-cjk-1"})
        self.assertEqual(r.status, 200)
        human_calls = [c for c in self.calls if str(c[1]).endswith("/human")]
        self.assertEqual(len(human_calls), 1)
        self.assertEqual(human_calls[0][2]["tts"]["ref_file"], gw_mod.PREVIEW_CJK_VOICE)

    async def test_command_cjk_speak_auto_switches_voice(self):
        await self._start(False)
        r = await self.client.post("/v1/command",
                                   json={"shop_id": "shop_a", "cmd": "speak",
                                         "text": "这款商品正在直播间展示。",
                                         "request_id": "cmd-cjk-1"},
                                   headers={"X-Gateway-Token": "test-token"})
        self.assertEqual(r.status, 200)
        human_calls = [c for c in self.calls if str(c[1]).endswith("/human")]
        self.assertEqual(len(human_calls), 1)
        self.assertEqual(human_calls[0][2]["tts"]["ref_file"], gw_mod.PREVIEW_CJK_VOICE)

    async def test_explicit_tts_voice_not_overridden(self):
        await self._start(False)
        r = await self.client.post("/v1/command",
                                   json={"shop_id": "shop_a", "cmd": "speak",
                                         "text": "欢迎来到直播间。",
                                         "tts": {"ref_file": "zh-CN-YunxiNeural"},
                                         "request_id": "cmd-cjk-2"},
                                   headers={"X-Gateway-Token": "test-token"})
        self.assertEqual(r.status, 200)
        human_calls = [c for c in self.calls if str(c[1]).endswith("/human")]
        self.assertEqual(human_calls[0][2]["tts"]["ref_file"], "zh-CN-YunxiNeural")

    async def test_page_has_sound_unlock_and_demo_cooldown(self):
        r = await self.client.get("/preview/shop_a")
        html_text = await r.text()
        for kw in ("点击开启主播声音", "unmute()", "audiostate", "DEMO_COOLDOWN_MS",
                   "pointerdown", "paintSound()"):
            self.assertIn(kw, html_text)

    async def test_page_uses_low_latency_flv(self):
        r = await self.client.get("/preview/shop_a")
        html_text = await r.text()
        for kw in ("/preview/flv.min.js", "/preview/flv/", "liveBufferLatencyChasing",
                   "enableStashBuffer:false", "pollLatency()", "延迟"):
            self.assertIn(kw, html_text)
        js = await self.client.get("/preview/flv.min.js")
        self.assertEqual(js.status, 200)
        self.assertGreater(len(await js.read()), 10000)


if __name__ == "__main__":
    unittest.main()
