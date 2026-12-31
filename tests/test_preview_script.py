"""测试直播页纯只读话术显示（不产生、不发送任何话术）"""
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

    async def test_page_is_readonly_subtitle_only(self):
        r = await self.client.get("/preview/shop_a")
        self.assertEqual(r.status, 200)
        html_text = await r.text()
        for kw in ("本页只读", "实时话术", "正在播报", "/preview/events/", "EventSource"):
            self.assertIn(kw, html_text)
        for forbidden in ("让主播说出来", "自动演示话术", "/preview/speak/",
                          "sendManual", "DEMO_LINES", "DEMO_COOLDOWN_MS", "<input"):
            self.assertNotIn(forbidden, html_text)

    async def test_page_speak_route_removed(self):
        await self._start(False)
        r = await self.client.post("/preview/speak/shop_a",
                                   json={"text": "should not be accepted", "request_id": "preview-t1"})
        self.assertEqual(r.status, 400)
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

    async def test_page_has_sound_unlock(self):
        r = await self.client.get("/preview/shop_a")
        html_text = await r.text()
        for kw in ("点击开启主播声音", "unmute()", "audiostate",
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

    async def test_multiple_sse_subscribers_all_receive_events(self):
        """多个编排端/测试页同时连 SSE 时，每条事件必须广播给所有连接，不能互相抢。"""
        await self._start(False)
        headers = {"X-Gateway-Token": "test-token"}
        conns = [
            await self.client.get("/v1/events?shop_id=shop_a", headers=headers),
            await self.client.get("/v1/events?shop_id=shop_a", headers=headers),
            await self.client.get("/preview/events/shop_a"),
        ]
        for r in conns:
            self.assertEqual(r.status, 200)

        async def read_event(resp):
            async for line in resp.content:
                s = line.decode("utf-8", "replace").strip()
                if s.startswith("data: ") and "broadcast-check" in s:
                    return json.loads(s[6:])
            return None

        readers = [asyncio.create_task(read_event(r)) for r in conns]
        await asyncio.sleep(0.1)
        await self.gw._emit({
            "event": "status", "shop_id": "shop_a", "status": "end",
            "text": "broadcast-check", "request_id": "bc-1",
            "callback_url": "https://secret.example/hook", "payload": {"internal": "secret"},
        })
        results = await asyncio.wait_for(asyncio.gather(*readers), timeout=5)
        for i, d in enumerate(results):
            self.assertIsNotNone(d)
            self.assertEqual(d["request_id"], "bc-1")
            self.assertNotIn("callback_url", d)
            if i == 2:  # 预览页只暴露白名单字段
                self.assertNotIn("payload", d)
                self.assertNotIn("run_id", d)
        for r in conns:
            r.close()


if __name__ == "__main__":
    unittest.main()
