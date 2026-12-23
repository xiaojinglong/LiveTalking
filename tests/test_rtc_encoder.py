import unittest
from fractions import Fraction
from unittest import mock

import numpy as np
from av import VideoFrame

from server import rtc_encoder as enc


class RtcEncoderTest(unittest.TestCase):
    def test_target_bitrate_can_exceed_aiortc_cap(self):
        encoder = enc.QualityVp8Encoder()
        # aiortc 原实现上限 1.5 Mbps，这里必须允许高清码率
        encoder.target_bitrate = 8_000_000
        self.assertEqual(encoder.target_bitrate, 8_000_000)
        encoder.target_bitrate = 1
        self.assertEqual(encoder.target_bitrate, 100_000)
        encoder.target_bitrate = 100_000_000
        self.assertEqual(encoder.target_bitrate, 30_000_000)

    def test_encode_returns_vp8_payloads(self):
        encoder = enc.QualityVp8Encoder(bitrate=2_000_000)
        frame = VideoFrame.from_ndarray(
            np.full((64, 64, 3), 128, dtype=np.uint8), format='rgb24')
        frame.pts = 0
        frame.time_base = Fraction(1, 25)
        payloads, timestamp = encoder.encode(frame)
        self.assertTrue(payloads)
        self.assertTrue(all(p for p in payloads))
        self.assertEqual(timestamp, 0)

    def test_auto_tuning_scales_with_resolution(self):
        self.assertEqual(enc.auto_tuning(544, 960), (-3, 2))
        self.assertEqual(enc.auto_tuning(720, 1280), (-4, 2))
        self.assertEqual(enc.auto_tuning(1080, 1920), (-6, 3))

    def test_install_swaps_only_vp8_encoder(self):
        from aiortc import rtcrtpsender

        original_get = rtcrtpsender.get_encoder
        self.addCleanup(setattr, rtcrtpsender, 'get_encoder', original_get)
        with mock.patch.object(enc, '_installed', False), \
                mock.patch.dict('os.environ', {'LIVE_RTC_VP8_ENABLED': '1'}):
            enc.install()
        vp8 = rtcrtpsender.get_encoder(mock.Mock(mimeType='video/VP8'))
        self.assertIsInstance(vp8, enc.QualityVp8Encoder)
        self.assertIsNot(
            rtcrtpsender.get_encoder, original_get)


if __name__ == '__main__':
    unittest.main()
