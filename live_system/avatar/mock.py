"""
本地模拟数字人（Mock）。

用途：在你还没买服务商之前，让整条链路能跑起来、能看到流程。
它会把「送进去的台词」直接打印出来，并模拟「说完」回调，
这样团队可以先验证内容编排、弹幕问答、状态机的逻辑是否正确。

等真实服务商确定后，把 main.py 里的一行 provider 换掉即可。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from .base import (
    AvatarConfig,
    AvatarProvider,
    SpeakCallback,
    SpeakEvent,
    SpeakState,
)

logger = logging.getLogger(__name__)


class MockAvatarProvider(AvatarProvider):
    """不依赖任何外部服务的数字人模拟器。"""

    def __init__(self, speak_delay: float = 1.0) -> None:
        self._sessions: dict = {}
        self._callback: Optional[SpeakCallback] = None
        self.speak_delay = speak_delay  # 模拟一句话要说的时长（秒）

    async def start_session(self, config: AvatarConfig) -> str:
        sid = f"mock-session-{int(time.time())}"
        self._sessions[sid] = {
            "config": config,
            "stream_url": "mock://live/stream",
            "busy": False,
        }
        logger.info("[MOCK] 会话启动 session_id=%s 形象=%s 音色=%s",
                    sid, config.avatar_id, config.voice_id)
        return sid

    async def send_text(
        self, session_id: str, text: str, interrupt: bool = False
    ) -> str:
        info = self._sessions[session_id]
        if info["busy"] and not interrupt:
            logger.warning("[MOCK] 上句未说完，排队中（interrupt=False）")
        task_id = f"task-{int(time.time()*1000)}"
        info["busy"] = True
        logger.info("[MOCK] 数字人开口说：%s", text)

        async def finish() -> None:
            await asyncio.sleep(self.speak_delay)
            info["busy"] = False
            if self._callback:
                await self._callback(
                    SpeakEvent(session_id, task_id, SpeakState.END, text=text)
                )

        asyncio.create_task(finish())
        return task_id

    async def interrupt(self, session_id: str) -> None:
        self._sessions[session_id]["busy"] = False
        logger.info("[MOCK] 打断当前播报")

    def get_stream_url(self, session_id: str) -> str:
        return self._sessions[session_id]["stream_url"]

    async def stop_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        logger.info("[MOCK] 会话关闭")

    def on_speak_event(self, callback: SpeakCallback) -> None:
        self._callback = callback
