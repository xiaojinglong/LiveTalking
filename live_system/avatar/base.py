"""
数字人服务统一抽象层。

设计目标：
    把「数字人」抽象成 5 个标准动作。上层（内容引擎、主编排）只依赖这个接口，
    不依赖任何具体厂商。你要换服务商时，只需新写一个子类实现这 5 个方法，
    上层代码一行都不用改。

    这正是把「我研究买谁家形象」和「团队先开发」解耦的关键。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Awaitable, Callable, Optional


class SpeakState(str, Enum):
    """一次播报的生命周期状态。"""
    START = "start"        # 数字人开始说这句话
    END = "end"            # 这句话说完
    ERROR = "error"        # 播报出错


@dataclass
class AvatarConfig:
    """
    启动一个数字人会话所需的配置。
    这些值来自你在云服务商控制台选的「形象 + 音色」。
    """
    avatar_id: str                    # 形象 ID，例如 "public_female_01"
    voice_id: str                     # 音色 ID，例如 "zh-CN-XiaoxiaoNeural"
    language: str = "zh-CN"           # 语言，决定口型和发音
    video_width: int = 1080           # 竖屏直播用 1080x1920
    video_height: int = 1920
    fps: int = 25
    watermark_text: str = "AI Host"   # Shopee 要求 AI 直播标识
    extra: dict = field(default_factory=dict)  # 各厂商私有参数放这里


@dataclass
class SpeakEvent:
    """播报状态回调携带的事件。"""
    session_id: str
    task_id: str
    state: SpeakState
    text: str = ""
    error_message: str = ""


# 回调签名：async def handler(event: SpeakEvent) -> None
SpeakCallback = Callable[[SpeakEvent], Awaitable[None]]


class AvatarProvider(ABC):
    """
    数字人服务抽象基类。

    任何服务商（阿里云 / 火山 / 其他）都实现这 5 个方法即可接入。
    方法全部设计为 async，因为要同时处理「送词」「收弹幕」「推流」多件事。
    """

    @abstractmethod
    async def start_session(self, config: AvatarConfig) -> str:
        """
        启动一个数字人会话，返回 session_id。
        会话一旦启动，视频流就开始持续产生（此时数字人静音待命，不会自动说话）。
        """
        raise NotImplementedError

    @abstractmethod
    async def send_text(
        self,
        session_id: str,
        text: str,
        interrupt: bool = False,
    ) -> str:
        """
        往会话里送一句台词，数字人立即开口说。这就是你说的「指挥它说啥」。

        参数:
            session_id: 会话 ID
            text: 要说的那一句话（不是提示词，是最终台词）
            interrupt: True=打断当前正在说的话，直接说这句（弹幕插话时用）
        返回:
            task_id: 这句台词的播报任务 ID，用于匹配回调事件
        """
        raise NotImplementedError

    @abstractmethod
    async def interrupt(self, session_id: str) -> None:
        """打断当前播报（人工接管 / 高风险问题跳过时用）。"""
        raise NotImplementedError

    @abstractmethod
    def get_stream_url(self, session_id: str) -> str:
        """
        取得这个会话的持续视频流地址（RTMP 或 RTC 拉流地址）。
        拿到后交给推流适配器，推给 Shopee。
        注意：这是一条一直在的流，不是每句话生成一段新视频。
        """
        raise NotImplementedError

    @abstractmethod
    async def stop_session(self, session_id: str) -> None:
        """关闭会话，停止推流。"""
        raise NotImplementedError

    @abstractmethod
    def on_speak_event(self, callback: SpeakCallback) -> None:
        """
        注册播报状态回调。
        数字人「开始说 / 说完 / 出错」时会调用 callback(event)，
        主编排靠这个事件决定「什么时候送下一句」，避免抢话。
        """
        raise NotImplementedError
