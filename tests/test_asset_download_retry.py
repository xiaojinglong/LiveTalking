"""源视频下载瞬时 TLS 断连重试测试"""
import hashlib
import io
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import asset_builder


class DownloadRetryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dst = Path(self.tmp.name) / "source.mp4"
        self.url = "https://resource.giikin.com/third/aitools/video/test.mp4"
        self.payload = b"video-bytes" * 100
        self.sleep_patch = patch.object(asset_builder.time, "sleep", return_value=None)
        self.sleep_patch.start()

    def tearDown(self):
        self.sleep_patch.stop()
        self.tmp.cleanup()

    def _resp(self, data):
        r = io.BytesIO(data)
        r.__enter__ = lambda self: self
        r.__exit__ = lambda self, *args: False
        return r

    def test_retries_transient_ssl_eof_then_succeeds(self):
        calls = {"n": 0}

        def fake_urlopen(url, timeout=None):
            calls["n"] += 1
            if calls["n"] < 3:
                raise ssl.SSLError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol")
            return self._resp(self.payload)

        with patch.object(asset_builder, "urlopen", side_effect=fake_urlopen):
            size = asset_builder._download_source(self.url, "", self.dst)
        self.assertEqual(size, len(self.payload))
        self.assertEqual(self.dst.read_bytes(), self.payload)
        self.assertEqual(calls["n"], 3)

    def test_all_attempts_fail_reports_retry_count(self):
        def fake_urlopen(url, timeout=None):
            raise ssl.SSLError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol")

        with patch.object(asset_builder, "urlopen", side_effect=fake_urlopen) as m:
            with self.assertRaises(RuntimeError) as ctx:
                asset_builder._download_source(self.url, "", self.dst)
        self.assertIn("after 3 attempts", str(ctx.exception))
        self.assertIn("UNEXPECTED_EOF_WHILE_READING", str(ctx.exception))
        self.assertEqual(m.call_count, 3)

    def test_sha256_mismatch_does_not_retry(self):
        with patch.object(asset_builder, "urlopen", return_value=self._resp(self.payload)) as m:
            with self.assertRaises(ValueError) as ctx:
                asset_builder._download_source(self.url, "0" * 64, self.dst)
        self.assertIn("sha256 mismatch", str(ctx.exception))
        self.assertEqual(m.call_count, 1)

    def test_valid_sha256_passes(self):
        digest = hashlib.sha256(self.payload).hexdigest()
        with patch.object(asset_builder, "urlopen", return_value=self._resp(self.payload)):
            size = asset_builder._download_source(self.url, digest, self.dst)
        self.assertEqual(size, len(self.payload))


if __name__ == "__main__":
    unittest.main()
