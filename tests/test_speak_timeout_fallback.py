"""speak 在途超时兜底：TTS 失败/打断时补发明确终态，避免编排端任务卡在 CLAIMED。"""
import asyncio
import json
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from server import live_gateway as gw_mod
from tests.test_true_live_switch import VALID_SC


class _SSELines:
    def __init__(self, queue: asyncio.Queue):
        self._queue = queue

    async def __anext__(self):
        line = await self._queue.get()
        if line is None:
            raise StopAsyncIteration
        return line

    def __aiter__(self):
        return self


class _SSEResp:
    def __init__(self, queue: asyncio.Queue):
        self.status = 200
        self.content = _SSELines(queue)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class SpeakTimeoutFallbackTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.token_patch = patch.object(gw_mod, "TOKEN", "test-token")
        self.token_patch.start()
        self.start_timeout_patch = patch.object(gw_mod, "SPEAK_START_TIMEOUT", 0.05)
        self.start_timeout_patch.start()
        self.end_timeout_patch = patch.object(gw_mod, "SPEAK_END_TIMEOUT", 0.08)
        self.end_timeout_patch.start()

        self.sse_queue: asyncio.Queue = asyncio.Queue()
        self.calls = []
        self.callback_posts = []

        async def fake_internal(method, url, body=None, **kwargs):
            self.calls.append((method, url, body))
            if url.endswith("/credentials"):
                return 200, {"ok": True}
            if url.endswith("/api/admin/sessions"):
                return 200, {"data": {"sessions": []}}
            return 200, {"code": 0, "msg": "ok"}

        self.app, self.gw = gw_mod.create_app()
        self.internal_patch = patch.object(self.gw, "_internal", side_effect=fake_internal)
        self.internal_patch.start()
        self.preview_patch = patch.object(gw_mod.preview_mod, "manager")
        mgr = self.preview_patch.start()
        mgr.return_value.ensure.return_value = True
        mgr.return_value.stop.return_value = None
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.sse_get_patch = patch.object(
            self.gw.client, "get", side_effect=lambda *a, **kw: _SSEResp(self.sse_queue)
        )
        self.sse_get_patch.start()

        def fake_post(url, json=None, headers=None, **kwargs):
            self.callback_posts.append((url, json, headers))
            return _Resp(200)

        self.post_patch = patch.object(self.gw.client, "post", side_effect=fake_post)
        self.post_patch.start()

    async def asyncTearDown(self):
        await self.client.close()
        for p in (self.post_patch, self.sse_get_patch, self.preview_patch,
                  self.internal_patch, self.end_timeout_patch,
                  self.start_timeout_patch, self.token_patch):
            if p:
                p.stop()

    async def _start(self, callback_url=""):
        body = {"action": "start", "shop_id": "shop_a", "avatar": "avatar_x",
                "refaudio": "en-US-AriaNeural", "action_pack": None,
                "run_id": "livetalking:15:29390708",
                "callback_url": callback_url, "callback_token": "cb-secret"}
        r = await self.client.post("/v1/shops", json=body,
                                   headers={"X-Gateway-Token": "test-token"})
        self.assertEqual(r.status, 200)
        return await r.json()

    async def _speak(self, rid="speak-r1", sku="53203634399", text="直播话术状态事件测试。"):
        r = await self.client.post("/v1/command", json={
            "shop_id": "shop_a", "cmd": "speak", "request_id": rid,
            "sku_id": sku, "text": text,
        }, headers={"X-Gateway-Token": "test-token"})
        self.assertEqual(r.status, 200)
        data = await r.json()
        self.assertTrue(data["data"]["accepted"])
        return data

    async def _engine_status(self, rid, status):
        payload = {"status": status, "request_id": rid, "text": "直播话术状态事件测试。"}
        await self.sse_queue.put(("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8"))

    async def _next_event(self, timeout=2):
        return await asyncio.wait_for(self.gw.event_queue.get(), timeout=timeout)

    async def test_start_timeout_emits_failed_terminal(self):
        await self._start()
        await self._speak()
        ev = await self._next_event()
        self.assertEqual(ev["event"], "status")
        self.assertEqual(ev["status"], "failed")
        self.assertEqual(ev["reason"], "speak_start_timeout")
        self.assertEqual(ev["request_id"], "speak-r1")
        self.assertEqual(ev["sku_id"], "53203634399")
        self.assertEqual(ev["run_id"], "livetalking:15:29390708")
        self.assertEqual(self.gw.inflight, {})
        # 不重复补发
        await asyncio.sleep(0.12)
        self.assertTrue(self.gw.event_queue.empty())

    async def test_engine_start_and_end_clear_inflight(self):
        await self._start()
        await self._speak()
        await self._engine_status("speak-r1", "start")
        ev_start = await self._next_event()
        self.assertEqual(ev_start["status"], "start")
        await self._engine_status("speak-r1", "end")
        ev_end = await self._next_event()
        self.assertEqual(ev_end["status"], "end")
        self.assertEqual(self.gw.inflight, {})
        await asyncio.sleep(0.2)
        self.assertTrue(self.gw.event_queue.empty())

    async def test_engine_start_without_end_emits_failed_terminal(self):
        await self._start()
        await self._speak(text="你好")
        await self._engine_status("speak-r1", "start")
        ev_start = await self._next_event()
        self.assertEqual(ev_start["status"], "start")
        ev = await self._next_event()
        self.assertEqual(ev["status"], "failed")
        self.assertEqual(ev["reason"], "speak_end_timeout")
        self.assertEqual(ev["request_id"], "speak-r1")
        self.assertEqual(self.gw.inflight, {})

    async def test_interrupt_emits_failed_terminal_immediately(self):
        await self._start()
        await self._speak()
        r = await self.client.post("/v1/command", json={
            "shop_id": "shop_a", "cmd": "interrupt",
            "request_id": "speak-r1:interrupt",
        }, headers={"X-Gateway-Token": "test-token"})
        self.assertEqual(r.status, 200)
        ev = await self._next_event()
        self.assertEqual(ev["status"], "failed")
        self.assertEqual(ev["reason"], "interrupted")
        self.assertEqual(ev["request_id"], "speak-r1")
        self.assertEqual(self.gw.inflight, {})
        await asyncio.sleep(0.12)
        self.assertTrue(self.gw.event_queue.empty())

    async def test_failed_terminal_reaches_webhook_and_preview_sse(self):
        await self._start(callback_url="https://orch.example.com/hook")
        r = await self.client.get("/preview/events/shop_a")
        self.assertEqual(r.status, 200)

        async def collect():
            async for line in r.content:
                s = line.decode("utf-8", "replace").strip()
                if s.startswith("data: "):
                    d = json.loads(s[6:])
                    if d.get("status") == "failed":
                        return d
            return None

        reader = asyncio.create_task(collect())
        await self._speak()
        try:
            ev = await asyncio.wait_for(reader, timeout=2)
        finally:
            reader.cancel()
        self.assertEqual(ev["reason"], "speak_start_timeout")
        self.assertEqual(ev["request_id"], "speak-r1")
        self.assertNotIn("callback_url", ev)
        cb = [p for p in self.callback_posts if p[1] and p[1].get("status") == "failed"]
        self.assertEqual(len(cb), 1)
        self.assertEqual(cb[0][0], "https://orch.example.com/hook")
        self.assertEqual(cb[0][2].get("X-Orchestrator-Token"), "cb-secret")
        self.assertNotIn("callback_url", cb[0][1])


class _Resp:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


if __name__ == "__main__":
    unittest.main()
