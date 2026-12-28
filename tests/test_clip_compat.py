"""旧编排契约兼容回归：9 组端点全部存在、统一 JSON 错误、任务持久化。"""

import asyncio
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from server import clip_manager as cm
from server import live_gateway as gw_mod


class ClipCompatTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lt_clip_test_"))
        self.token_patch = patch.object(gw_mod, "TOKEN", "test-token")
        self.token_patch.start()
        self.clip_root_patch = patch.object(cm, "CLIP_ROOT", self.tmp)
        self.clip_root_patch.start()
        self.app, self.gw = gw_mod.create_app()

        def fake_probe(path):
            return {"duration": 2.0, "width": 720, "height": 1280,
                    "fps": 25.0, "video_codec": "h264",
                    "audio_codec": "aac", "has_audio": True}

        def fake_normalize(src, dst, target_size=None, fps=0):
            Path(dst).write_bytes(b"fake-mp4")
            return {**fake_probe(dst), "qc": {"samples": 2, "jumps": 0, "black": 0, "ok": True}}

        def fake_download(url, sha256, dst, max_bytes, label):
            Path(dst).write_bytes(b"fake-source")
            return 11

        self.probe_patch = patch.object(cm.ClipManager, "_ffprobe", staticmethod(fake_probe))
        self.norm_patch = patch.object(cm.ClipManager, "_normalize", staticmethod(fake_normalize))
        self.dl_patch = patch.object(cm, "_download_source", side_effect=fake_download)
        for p in (self.probe_patch, self.norm_patch, self.dl_patch):
            p.start()

        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        for p in (self.dl_patch, self.norm_patch, self.probe_patch,
                  self.clip_root_patch, self.token_patch):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def headers(self):
        return {"X-Gateway-Token": "test-token"}

    async def test_legacy_routes_never_return_html_404(self):
        cases = [
            ("POST", "/v1/assets/jobs", {}),
            ("GET", "/v1/assets/contact/avatar_probe", None),
            ("POST", "/v1/command", {"cmd": "speak", "shop_id": "probe", "request_id": "p1", "text": "hi"}),
            ("POST", "/v1/command", {"cmd": "interrupt", "shop_id": "probe", "request_id": "p2"}),
            ("POST", "/v1/command", {"cmd": "play_clip", "shop_id": "probe", "request_id": "p3"}),
            ("POST", "/v1/clip-assets", {}),
            ("POST", "/v1/clips", {}),
            ("GET", "/v1/clips/probe", None),
            ("GET", "/v1/clips/probe/video", None),
            ("GET", "/v1/clip-playbacks/probe", None),
            ("GET", "/does-not-exist", None),
        ]
        for method, path, payload in cases:
            kw = {"headers": self.headers()}
            if payload is not None:
                kw["json"] = payload
            resp = await self.client.request(method, path, **kw)
            self.assertIn("application/json", resp.headers.get("Content-Type", ""),
                          f"{method} {path} returned non-JSON: {resp.status}")
            self.assertNotEqual(resp.status, 404,
                                f"{method} {path} returned 404 (platform would replace with HTML)")
            data = await resp.json()
            self.assertEqual(set(["code", "msg"]).issubset(data.keys()), True)

    async def test_jobs_list_and_aliases(self):
        resp = await self.client.post("/v1/assets/jobs", json={"action": "list"}, headers=self.headers())
        self.assertEqual(resp.status, 200)
        self.assertIn("jobs", (await resp.json())["data"])

        job = self.gw.builder.submit({"asset_id": "a1", "kind": "avatar"})
        for path in (f"/v1/assets/jobs/{job['job_id']}",
                     f"/v1/assets/job/{job['job_id']}",
                     f"/v1/assets/build/{job['job_id']}"):
            resp = await self.client.get(path, headers=self.headers())
            self.assertEqual(resp.status, 200, path)
            self.assertEqual((await resp.json())["data"]["job_id"], job["job_id"])

    async def test_clip_asset_clip_job_and_video(self):
        resp = await self.client.post("/v1/clip-assets", json={
            "asset_id": "sku_demo_01", "url": "https://example.com/demo.mp4", "sku_id": "SKU1",
        }, headers=self.headers())
        self.assertEqual(resp.status, 200)
        asset = (await resp.json())["data"]
        self.assertEqual(asset["asset_id"], "sku_demo_01")
        self.assertTrue(Path(asset["path"]).is_file())

        resp = await self.client.post("/v1/clips", json={
            "request_id": "clip-req-1", "asset_id": "sku_demo_01", "sku_id": "SKU1",
        }, headers=self.headers())
        self.assertEqual(resp.status, 202)
        job = (await resp.json())["data"]
        jid = job["job_id"]
        for _ in range(50):
            resp = await self.client.get(f"/v1/clips/{jid}", headers=self.headers())
            body = (await resp.json())["data"]
            if body["status"] in ("done", "failed"):
                break
            await asyncio.sleep(0.02)
        self.assertEqual(body["status"], "done", body.get("error"))
        self.assertEqual(body["request_id"], "clip-req-1")

        resp = await self.client.post("/v1/clips", json={"action": "list"}, headers=self.headers())
        self.assertEqual(resp.status, 200)
        self.assertTrue(any(j["job_id"] == jid for j in (await resp.json())["data"]["jobs"]))

        resp = await self.client.get(f"/v1/clips/{jid}/video", headers=self.headers())
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.read(), b"fake-source")

        resp = await self.client.get("/v1/clip-assets/sku_demo_01/video", headers=self.headers())
        self.assertEqual(resp.status, 200)

    async def test_play_clip_and_playback_query(self):
        from server.live_gateway import ShopState
        self.gw.shops["shop_a"] = ShopState(shop_id="shop_a")
        with patch.object(self.gw, "_internal", return_value=(200, {"code": 0})):
            resp = await self.client.post("/v1/clip-assets", json={
                "asset_id": "clip_play_1", "url": "https://example.com/p.mp4",
            }, headers=self.headers())
            self.assertEqual(resp.status, 200)
            resp = await self.client.post("/v1/command", json={
                "shop_id": "shop_a", "cmd": "play_clip",
                "request_id": "play-1", "clip_id": "clip_play_1",
            }, headers=self.headers())
            self.assertEqual(resp.status, 202)
            pb = (await resp.json())["data"]
            self.assertEqual(pb["status"], "playing")
            resp = await self.client.get("/v1/clip-playbacks/play-1", headers=self.headers())
            self.assertEqual(resp.status, 200)
            self.assertEqual((await resp.json())["data"]["request_id"], "play-1")

    async def test_prompt_only_clip_fails_fast_not_unknown(self):
        resp = await self.client.post("/v1/clips", json={
            "request_id": "gen-only", "prompt": "a product demo",
        }, headers=self.headers())
        self.assertEqual(resp.status, 202)
        jid = (await resp.json())["data"]["job_id"]
        for _ in range(50):
            data = (await (await self.client.get(f"/v1/clips/{jid}", headers=self.headers())).json())["data"]
            if data["status"] == "failed":
                break
            await asyncio.sleep(0.02)
        self.assertEqual(data["status"], "failed")
        self.assertIn("text-to-video", data["error"])

    async def test_clip_state_survives_restart(self):
        resp = await self.client.post("/v1/clip-assets", json={
            "asset_id": "persist_1", "url": "https://example.com/p.mp4",
        }, headers=self.headers())
        self.assertEqual(resp.status, 200)
        resp = await self.client.post("/v1/clips", json={
            "request_id": "persist-req", "asset_id": "persist_1",
        }, headers=self.headers())
        jid = (await resp.json())["data"]["job_id"]
        for _ in range(50):
            data = (await (await self.client.get(f"/v1/clips/{jid}", headers=self.headers())).json())["data"]
            if data["status"] == "done":
                break
            await asyncio.sleep(0.02)
        fresh = cm.ClipManager(root=self.tmp)
        self.assertEqual(fresh.get_job(jid)["status"], "done")
        self.assertIsNotNone(fresh.video_path(jid))


if __name__ == "__main__":
    unittest.main()
