"""流式落盘构建与内存/磁盘预算保护测试。"""
import os
import pickle
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

from server import asset_builder, asset_sync


def _make_video(path: Path, frames: int = 12, w: int = 240, h: int = 426, fps: float = 25.0):
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
    assert writer.isOpened(), "VideoWriter unavailable"
    try:
        for i in range(frames):
            img = np.full((h, w, 3), 120 + (i % 5), dtype=np.uint8)
            cv2.rectangle(img, (40, 80), (200, 260), (200, 160, 140), -1)
            writer.write(img)
    finally:
        writer.release()


class TestStreamingAssetBuild(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lt_build_test_"))
        self.video = self.tmp / "source.mp4"
        _make_video(self.video)
        self._cache = asset_builder.CACHE_ROOT
        self._sync_cache = asset_sync.CACHE_ROOT
        self._contact = asset_builder.CONTACT_ROOT
        asset_builder.CACHE_ROOT = self.tmp / "cache"
        asset_sync.CACHE_ROOT = asset_builder.CACHE_ROOT
        asset_builder.CONTACT_ROOT = self.tmp / "contacts"
        asset_builder.CACHE_ROOT.mkdir(exist_ok=True)
        asset_builder.CONTACT_ROOT.mkdir(exist_ok=True)
        self.detect = mock.patch.object(
            asset_builder, "_detect_faces",
            side_effect=lambda frames, device, nosmooth=False: [
                (40, 80, 200, 260) for _ in range(len(frames))
            ],
        )
        self.detect.start()

    def tearDown(self):
        self.detect.stop()
        asset_builder.CACHE_ROOT = self._cache
        asset_sync.CACHE_ROOT = self._sync_cache
        asset_builder.CONTACT_ROOT = self._contact
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_disk_frame_store_roundtrip(self):
        d = self.tmp / "frames"
        d.mkdir()
        store = asset_builder._DiskFrameStore(d)
        for i in range(3):
            size = store.append(np.full((16, 16, 3), i * 30, dtype=np.uint8))
            self.assertGreater(size, 0)
        self.assertEqual(len(store), 3)
        self.assertEqual(store[1].mean(), 30)
        self.assertEqual(len(store[0:2]), 2)
        self.assertEqual(len(list(store)), 3)

    def test_build_streaming_full_and_sampled(self):
        for step, expected in ((1, 12), (2, 6)):
            with self.subTest(sample_step=step):
                aid = f"stream_test_{step}"
                res = asset_builder.build_asset(
                    aid, "action_pack", str(self.video), sample_step=step
                )
                dest = asset_builder.CACHE_ROOT / aid
                full = sorted((dest / "full_imgs").glob("*.png"))
                face = sorted((dest / "face_imgs").glob("*.png"))
                self.assertEqual(len(full), expected)
                self.assertEqual(len(face), expected)
                self.assertEqual(res["frames"], expected)
                with open(dest / "coords.pkl", "rb") as f:
                    self.assertEqual(len(pickle.load(f)), expected)
                self.assertFalse(list(asset_builder.CACHE_ROOT.glob(".tmp_build_*")))

    def test_quality_metrics_resolution_invariant(self):
        """同一素材放大到 1080p 后质检结论不应翻转（drift/motion 与分辨率无关）。"""
        base = []
        for i in range(20):
            img = np.full((640, 360, 3), 110 + (i % 4), dtype=np.uint8)
            cv2.rectangle(img, (60, 100 + (i % 3)), (300, 440), (190, 150, 130), -1)
            base.append(img)
        boxes = [(70, 120 + (i % 3), 290, 420) for i in range(20)]
        q1, w1 = asset_builder._quality_metrics(base, boxes, 25.0, "avatar")
        up = [cv2.resize(f, (1080, 1920), interpolation=cv2.INTER_CUBIC) for f in base]
        boxes_up = [tuple(int(v * 3) for v in b) for b in boxes]
        q2, w2 = asset_builder._quality_metrics(up, boxes_up, 25.0, "avatar")
        self.assertEqual(w1, w2)
        self.assertTrue(q2["hd_ready"])
        for key in ("face_drift_mean", "frame_diff_mean", "brightness_jump_mean"):
            self.assertLess(abs(q1[key] - q2[key]), 0.02, (key, q1[key], q2[key]))

    def test_runtime_memory_budget_error(self):
        with mock.patch.object(asset_builder, "MAX_ASSET_MEMORY_MB", 0.01):
            with self.assertRaises(ValueError) as cm:
                asset_builder.build_asset("mem_test", "avatar", str(self.video))
            self.assertIn("runtime memory budget", str(cm.exception))
        self.assertFalse(list(asset_builder.CACHE_ROOT.glob(".tmp_build_*")))

    def test_disk_budget_error(self):
        with mock.patch.object(asset_builder, "MAX_ASSET_DISK_MB", 0.001):
            with self.assertRaises(ValueError) as cm:
                asset_builder.build_asset("disk_test", "avatar", str(self.video))
            self.assertIn("disk budget", str(cm.exception))
        self.assertFalse(list(asset_builder.CACHE_ROOT.glob(".tmp_build_*")))


if __name__ == "__main__":
    unittest.main()
