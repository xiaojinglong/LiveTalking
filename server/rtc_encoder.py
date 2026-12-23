"""WHIP 出站视频编码（VP8）质量配置。

aiortc 默认 VP8 编码器是按浏览器通话调好的：默认 500 kbps、上限 1.5 Mbps，
并且开启 libvpx 的降噪（noise-sensitivity=4）与静态块丢弃（static-thresh=1），
背景、头发、皮肤纹理会被直接抹平，再进 Shopee 转推链路二次压缩后画面就糊了。

这里替换 aiortc 的 VP8 编码器，只改码率与 libvpx 质量参数，不改 RTP 打包方式：
  - LIVE_RTC_VP8_BITRATE          目标码率 bps，默认 8000000（8 Mbps）
  - LIVE_RTC_VP8_CPU_USED         libvpx cpu-used -16..16，默认 -4（越大越快）
  - LIVE_RTC_VP8_THREADS          单路编码线程数，默认 2
  - LIVE_RTC_VP8_NOISE_SENSITIVITY 降噪 0..6，默认 0（关闭，保留纹理）
  - LIVE_RTC_VP8_STATIC_THRESH    静态块丢弃阈值，默认 0（关闭）
  - LIVE_RTC_VP8_QMIN             rc_min_quantizer，默认 2
  - LIVE_RTC_VP8_ENABLED=0        退回 aiortc 原始编码器
"""

from __future__ import annotations

import os
import random

import av
from av import VideoFrame
from av.frame import Frame

from aiortc.codecs.vpx import Vp8Encoder
from aiortc.mediastreams import VIDEO_TIME_BASE, convert_timebase

from utils.logger import logger

_installed = False


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("invalid %s=%r, using %s", name, raw, default)
        return default


def _settings() -> dict:
    return {
        "bitrate": max(250_000, _env_int("LIVE_RTC_VP8_BITRATE", 8_000_000)),
        "cpu_used": max(-16, min(16, _env_int("LIVE_RTC_VP8_CPU_USED", -4))),
        "threads": max(1, min(16, _env_int("LIVE_RTC_VP8_THREADS", 2))),
        "noise_sensitivity": max(0, min(6, _env_int("LIVE_RTC_VP8_NOISE_SENSITIVITY", 0))),
        "static_thresh": max(0, _env_int("LIVE_RTC_VP8_STATIC_THRESH", 0)),
        "qmin": max(0, min(63, _env_int("LIVE_RTC_VP8_QMIN", 2))),
    }


class QualityVp8Encoder(Vp8Encoder):
    """沿用 aiortc VP8 的 RTP 打包与 PictureID 规则，只替换码率和编码参数。"""

    def __init__(self, bitrate: int | None = None):
        super().__init__()
        self._cfg = _settings()
        if bitrate:
            self._cfg["bitrate"] = int(bitrate)
        self._target_bitrate = self._cfg["bitrate"]
        self.codec = None
        self.picture_id = random.randint(0, (1 << 15) - 1)

    @property
    def target_bitrate(self) -> int:
        return self._target_bitrate

    @target_bitrate.setter
    def target_bitrate(self, bitrate: int) -> None:
        self._target_bitrate = max(100_000, min(int(bitrate), 30_000_000))

    def encode(self, frame: Frame, force_keyframe: bool = False):
        assert isinstance(frame, VideoFrame)
        if frame.format.name != "yuv420p":
            frame = frame.reformat(format="yuv420p")

        bitrate = self._target_bitrate
        if self.codec and (
            frame.width != self.codec.width
            or frame.height != self.codec.height
            or abs(bitrate - self.codec.bit_rate) / max(1, self.codec.bit_rate) > 0.1
        ):
            self.codec = None

        if force_keyframe:
            frame.pict_type = av.video.frame.PictureType.I

        if self.codec is None:
            cfg = self._cfg
            self.codec = av.CodecContext.create("libvpx", "w")
            self.codec.width = frame.width
            self.codec.height = frame.height
            self.codec.bit_rate = bitrate
            self.codec.pix_fmt = "yuv420p"
            self.codec.gop_size = 3000
            self.codec.qmin = cfg["qmin"]
            self.codec.qmax = 56
            self.codec.options = {
                # FFmpeg 的 libvpx 用 rc_buf_sz = bufsize * 1000 / bit_rate 计算缓冲区
                "bufsize": str(bitrate),
                "cpu-used": str(cfg["cpu_used"]),
                "deadline": "realtime",
                "lag-in-frames": "0",
                "minrate": str(bitrate),
                "maxrate": str(bitrate),
                "noise-sensitivity": str(cfg["noise_sensitivity"]),
                "overshoot-pct": "15",
                "partitions": "0",
                "static-thresh": str(cfg["static_thresh"]),
                "undershoot-pct": "100",
            }
            self.codec.thread_count = cfg["threads"]

        data = b""
        for package in self.codec.encode(frame):
            data += bytes(package)
        payloads = self._packetize(data, self.picture_id) if data else []
        timestamp = convert_timebase(frame.pts, frame.time_base, VIDEO_TIME_BASE)
        self.picture_id = (self.picture_id + 1) % (1 << 15)
        return payloads, timestamp


def install() -> None:
    """在创建 RTCPeerConnection 之前调用一次，接管本进程的 VP8 编码器。"""
    global _installed
    if _installed:
        return
    if os.environ.get("LIVE_RTC_VP8_ENABLED", "1").strip().lower() in ("0", "false", "no", "off"):
        logger.info("RTC VP8 quality override disabled by LIVE_RTC_VP8_ENABLED")
        return

    from aiortc import rtcrtpsender

    original = rtcrtpsender.get_encoder

    def get_encoder(codec):
        if str(codec.mimeType).lower() == "video/vp8":
            return QualityVp8Encoder()
        return original(codec)

    rtcrtpsender.get_encoder = get_encoder
    _installed = True
    cfg = _settings()
    logger.info(
        "RTC VP8 encoder: bitrate=%d bps cpu_used=%d threads=%d noise=%d static_thresh=%d",
        cfg["bitrate"], cfg["cpu_used"], cfg["threads"],
        cfg["noise_sensitivity"], cfg["static_thresh"],
    )
