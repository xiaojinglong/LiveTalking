"""play_clip 的切源模式必须按会话分流，不能全局一刀切。

背景：LIVE_CLIP_PLAYBACK_MODE=switch 会把 8030 relay 的推流源临时切到片段
RTSP，只有 is_true_live=1 真播会话（start 时通过 /credentials 在 relay 注册
worker）才有对应 worker。若全局按环境变量切，测试预览会话调 /source 会得到
"未知店铺" 并连带破坏测试页叠加预览。

修复：只有 configured=switch 且 st.true_live 为真才走 switch，其余一律 record。
"""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import TestClient, TestServer

from server import clip_manager as cm
from server import live_gateway as gw_mod


class ClipSwitchModeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import shutil
        import tempfile
        from pathlib import Path
        self.tmp = Path(tempfile.mkdtemp(prefix="lt_clip_switch_"))
        self.tok = patch.object(gw_mod, "TOKEN", "test-token")
        self.tok.start()
        self.root = patch.object(cm, "CLIP_ROOT", self.tmp)
        self.root.start()
        fake_probe = lambda path: {"duration": 5.084, "width": 720, "height": 1280,
                                   "fps": 25.0, "video_codec": "h264",
                                   "audio_codec": "aac", "has_audio": True}
        self.probe = patch.object(cm.ClipManager, "_ffprobe", staticmethod(fake_probe))
        self.probe.start()
        self.app, self.gw = gw_mod.create_app()

        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()  # 触发 on_startup，clips 才被初始化
        # 登记一个本地 clip 资产，绕过下载，ffprobe 已打桩
        src = self.tmp / "src_demo.mp4"
        src.write_bytes(b"fake-mp4")
        await self.gw.clips.register_asset({
            "asset_id": "display_demo", "_tmp_file": str(src),
        })

    async def asyncTearDown(self):
        await self.client.close()
        self.probe.stop()
        self.root.stop()
        self.tok.stop()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def headers(self):
        return {"X-Gateway-Token": "test-token"}

    async def _play(self, shop_id="shop_true"):
        return await self.client.post("/v1/command", json={
            "shop_id": shop_id, "cmd": "play_clip", "request_id": "rid-switch-1",
            "clip_id": "display_demo",
        }, headers=self.headers())

    async def _mode_of(self, rid="rid-switch-1"):
        resp = await self.client.get(f"/v1/clip-playbacks/{rid}", headers=self.headers())
        return (await resp.json())["data"].get("mode")

    async def test_global_switch_preview_session_stays_record(self):
        """全局开 switch，但预览会话(is_true_live=false) 仍走 record。"""
        self.gw.shops["shop_prev"] = gw_mod.ShopState(shop_id="shop_prev", true_live=False)
        with patch.dict(os.environ, {"LIVE_CLIP_PLAYBACK_MODE": "switch"}), \
             patch.object(self.gw, "_internal", new=AsyncMock(return_value=(200, {"code": 0}))), \
             patch.object(self.gw, "_play_clip_switch", new=AsyncMock()) as sw:
            resp = await self._play("shop_prev")
            self.assertEqual(resp.status, 202)
            await asyncio.sleep(0.05)
            sw.assert_not_called()
        self.assertEqual(await self._mode_of(), "record")

    async def test_global_switch_true_live_session_uses_switch(self):
        """全局开 switch，真播会话(is_true_live=true) 走 switch 分支。"""
        self.gw.shops["shop_true"] = gw_mod.ShopState(shop_id="shop_true", true_live=True)
        with patch.dict(os.environ, {"LIVE_CLIP_PLAYBACK_MODE": "switch"}), \
             patch.object(self.gw, "_internal", new=AsyncMock(return_value=(200, {"code": 0}))), \
             patch.object(self.gw, "_play_clip_switch", new=AsyncMock()) as sw:
            resp = await self._play("shop_true")
            self.assertEqual(resp.status, 202)
            await asyncio.sleep(0.05)
            sw.assert_called_once()
        self.assertEqual(await self._mode_of(), "switch")

    async def test_true_live_but_env_record_uses_record(self):
        """真播会话但部署方仍用默认 record：仍走叠加预览，不切源。"""
        self.gw.shops["shop_true"] = gw_mod.ShopState(shop_id="shop_true", true_live=True)
        with patch.dict(os.environ, {"LIVE_CLIP_PLAYBACK_MODE": "record"}), \
             patch.object(self.gw, "_internal", new=AsyncMock(return_value=(200, {"code": 0}))), \
             patch.object(self.gw, "_play_clip_switch", new=AsyncMock()) as sw:
            resp = await self._play("shop_true")
            self.assertEqual(resp.status, 202)
            await asyncio.sleep(0.05)
            sw.assert_not_called()
        self.assertEqual(await self._mode_of(), "record")

    async def test_switch_done_event_and_restore_source(self):
        """switch 任务：切源->等待->发 done->恢复默认源。"""
        self.gw.shops["shop_true"] = gw_mod.ShopState(shop_id="shop_true", true_live=True)
        gw = self.gw
        calls = []

        async def fake_internal(method, url, payload=None, timeout=20):
            calls.append((method, url, payload))
            return (200, {"ok": True})

        emitted = []

        async def fake_emit(ev):
            emitted.append(ev)

        async def fake_sleep(_):
            return None

        fake_proc = MagicMock()
        fake_proc.returncode = None
        fake_proc.wait = AsyncMock(return_value=0)
        fake_proc.returncode = None
        with patch.object(gw, "_internal", side_effect=fake_internal), \
             patch.object(gw, "_emit", side_effect=fake_emit), \
             patch.object(gw.clips, "playback_finish", new=AsyncMock()), \
             patch.object(gw_mod.asyncio, "create_subprocess_exec", new=AsyncMock(return_value=fake_proc)), \
             patch.object(gw_mod.asyncio, "sleep", side_effect=fake_sleep):
            await gw._play_clip_switch(
                "shop_true", gw.shops["shop_true"],
                {"asset_id": "display_demo", "path": "/tmp/display_demo.mp4"},
                5.0, "rid-switch-1", "run-1")
        sources = [c[2]["source"] for c in calls if c[1].endswith("/source")]
        self.assertEqual(sources[0], "rtsp://127.0.0.1:8556/live/shop_true_clip")
        self.assertEqual(sources[-1], "", "播完必须恢复默认数字人源")
        self.assertTrue(any(e.get("status") == "clip_playback_done" for e in emitted))
        self.assertFalse(any(e.get("status") == "clip_playback_failed" for e in emitted))

    async def test_switch_failed_when_relay_rejects(self):
        """relay /source 返回非 200：发 failed 事件且不留未恢复的源。"""
        self.gw.shops["shop_true"] = gw_mod.ShopState(shop_id="shop_true", true_live=True)
        gw = self.gw
        emitted = []
        calls = []

        async def fake_internal(method, url, payload=None, timeout=20):
            calls.append((method, url, payload))
            if url.endswith("/source"):
                return (400, {"error": "未知店铺: shop_true"})
            return (200, {"ok": True})

        async def fake_emit(ev):
            emitted.append(ev)

        async def fake_sleep(_):
            return None

        fake_proc = MagicMock()
        fake_proc.returncode = None
        fake_proc.wait = AsyncMock(return_value=0)
        fake_proc.returncode = None
        with patch.object(gw, "_internal", side_effect=fake_internal), \
             patch.object(gw, "_emit", side_effect=fake_emit), \
             patch.object(gw.clips, "playback_finish", new=AsyncMock()), \
             patch.object(gw_mod.asyncio, "create_subprocess_exec", new=AsyncMock(return_value=fake_proc)), \
             patch.object(gw_mod.asyncio, "sleep", side_effect=fake_sleep):
            await gw._play_clip_switch(
                "shop_true", gw.shops["shop_true"],
                {"asset_id": "display_demo", "path": "/tmp/display_demo.mp4"},
                5.0, "rid-switch-1", "run-1")
        self.assertTrue(any(e.get("status") == "clip_playback_failed" for e in emitted))
        restore = [c for c in calls if c[1].endswith("/source") and (c[2] or {}).get("source") == ""]
        self.assertEqual(restore, [], "未成功切换不应误发恢复源")


if __name__ == "__main__":
    unittest.main()
