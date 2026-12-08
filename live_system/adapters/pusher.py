"""
推流适配器 —— 占位接口。

你们团队已有推流能力，这里定义统一入口：
    输入：数字人服务输出的持续媒体流地址（stream_url）
    动作：把这条流推给 Shopee 直播间

根据数字人服务的输出方式，有两种：
    1) 数字人直接给 RTMP 推流地址  -> 你直接推给 Shopee（最简单）
    2) 数字人给 RTC/WebRTC 拉流地址 -> 需要转推（可用 ffmpeg 或媒体网关）

Shopee 的推流地址通常带 key，属于敏感信息，从配置/环境变量读，不要写代码里。
"""

import logging
import shutil
import subprocess
from typing import Optional

logger = logging.getLogger(__name__)


class StreamPusher:
    def __init__(self, shopee_rtmp_url: str = "") -> None:
        # TODO(团队): 从环境变量/配置读 Shopee 给你的 RTMP 地址 + 推流码
        self.shopee_rtmp_url = shopee_rtmp_url
        self._proc: Optional[subprocess.Popen] = None

    def start(self, source_url: str) -> None:
        """
        开始推流。
        source_url 是「数字人抽象层 get_stream_url() 返回的地址」。
        """
        if not self.shopee_rtmp_url:
            logger.warning("[推流] 未配置 Shopee RTMP 地址，当前为占位模式")
            logger.info("[推流] 应当把 %s 推到 Shopee 直播间", source_url)
            return

        # 方案示例：用 ffmpeg 把源流转成 Shopee 要的 RTMP
        # TODO(团队): 按 Shopee 要求核对编码（H.264/AAC、分辨率、码率、关键帧间隔）
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("未找到 ffmpeg，无法转推")
        cmd = [
            "ffmpeg", "-y",
            "-i", source_url,
            "-c:v", "libx264", "-preset", "veryfast",
            "-c:a", "aac", "-ar", "44100",
            "-f", "flv", self.shopee_rtmp_url,
        ]
        logger.info("[推流] 启动 ffmpeg: %s", " ".join(cmd))
        self._proc = subprocess.Popen(cmd)

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            logger.info("[推流] 已停止")
        self._proc = None
