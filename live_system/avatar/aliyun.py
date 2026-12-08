"""
阿里云数字人流媒体适配器 —— 对齐真实 OpenAPI（avatar 2022-01-30）。

商品：3D 数字人流媒体 - 推流数字人（Channel.Type = RTMP，直推 Shopee）

接口对应关系：
    StartInstance  -> 启动一路数字人，RTMP 直推到 Shopee，返回 SessionId
    SendText       -> 送一句台词，数字人实时播报（弹幕回答也走这里）
    SendCommand    -> interrupt 打断当前播报
    StopInstance   -> 关播、停止推流

签名：阿里云 RPC 签名较复杂，生产建议直接用官方 SDK：
    pip install alibabacloud_avatar20220130 alibabacloud_tea_openapi
下面用官方 SDK 实现（推荐、稳定）。

⚠️ 配置从环境变量读取，不要写死在代码里。
⚠️ SDK 的具体模型类名/字段名以安装版本为准，配置到位后我会按真实 SDK 校准。
"""

from __future__ import annotations

import logging
import os
from typing import Dict, Optional

from .base import (
    AvatarConfig,
    AvatarProvider,
    SpeakCallback,
    SpeakEvent,
    SpeakState,
)

logger = logging.getLogger(__name__)


class AliyunAvatarProvider(AvatarProvider):
    """阿里云数字人流媒体服务（推流数字人 / RTMP）适配实现。"""

    def __init__(
        self,
        access_key_id: str | None = None,
        access_key_secret: str | None = None,
        tenant_id: int | None = None,
        app_id: str | None = None,
        region: str = "cn-zhangjiakou",
        shopee_rtmp_url: str | None = None,
        shopee_rtmp_token: str | None = None,
    ) -> None:
        self.ak = access_key_id or os.environ.get("ALIYUN_AK", "")
        self.secret = access_key_secret or os.environ.get("ALIYUN_SECRET", "")
        self.tenant_id = tenant_id or int(os.environ.get("ALIYUN_TENANT_ID", "0"))
        self.app_id = app_id or os.environ.get("ALIYUN_APP_ID", "")
        self.region = region
        self.shopee_rtmp_url = shopee_rtmp_url or os.environ.get("SHOPEE_RTMP_URL", "")
        self.shopee_rtmp_token = shopee_rtmp_token or os.environ.get("SHOPEE_RTMP_TOKEN", "")

        self._client = None
        self._sessions: Dict[str, dict] = {}
        self._callback: Optional[SpeakCallback] = None

    def _get_client(self):
        """懒加载官方 SDK Client。"""
        if self._client is None:
            from alibabacloud_tea_openapi import models as open_api_models
            from alibabacloud_avatar20220130.client import Client as AvatarClient

            config = open_api_models.Config(
                access_key_id=self.ak,
                access_key_secret=self.secret,
            )
            config.endpoint = f"avatar.{self.region}.aliyuncs.com"
            self._client = AvatarClient(config)
        return self._client

    def _validate(self) -> None:
        missing = []
        if not self.ak:
            missing.append("ALIYUN_AK")
        if not self.secret:
            missing.append("ALIYUN_SECRET")
        if not self.tenant_id:
            missing.append("ALIYUN_TENANT_ID")
        if not self.app_id:
            missing.append("ALIYUN_APP_ID")
        if not self.shopee_rtmp_url:
            missing.append("SHOPEE_RTMP_URL")
        if missing:
            raise RuntimeError(f"缺少配置，请检查环境变量: {', '.join(missing)}")

    # ---------- 统一接口的 5 个方法 ----------
    async def start_session(self, config: AvatarConfig) -> str:
        self._validate()
        # TODO(拿到配置后校准): 以安装的 SDK 模型类为准，下列类名对齐 avatar 2022-01-30
        from alibabacloud_avatar20220130 import models as m

        client = self._get_client()

        # 推流地址：url + token 拼一起；只有完整地址时 token 传空
        rtmp_url = self.shopee_rtmp_url
        if self.shopee_rtmp_token:
            rtmp_url = rtmp_url + self.shopee_rtmp_token

        # ⚠️ 开播前务必确认 RTMP 地址可访问 —— 官方警告：地址错误会持续计费
        channel = m.StartInstanceRequestChannel(type="RTMP", req_config={"url": rtmp_url})
        request = m.StartInstanceRequest(
            tenant_id=self.tenant_id,
            app=m.StartInstanceRequestApp(app_id=self.app_id),
            channel=channel,
            biz_id=config.extra.get("biz_id", ""),  # 幂等，避免重复开播
        )
        resp = await client.start_instance_async(request)
        session_id = resp.body.data.session_id
        if not session_id:
            raise RuntimeError(f"启动会话未拿到 SessionId: {resp.body}")

        self._sessions[session_id] = {"config": config, "tasks": {}}
        logger.info("数字人会话已启动 session_id=%s（RTMP 直推 Shopee）", session_id)
        return session_id

    async def send_text(self, session_id: str, text: str, interrupt: bool = False) -> str:
        if session_id not in self._sessions:
            raise ValueError(f"未知会话: {session_id}")
        from alibabacloud_avatar20220130 import models as m
        client = self._get_client()

        if interrupt:
            await self.interrupt(session_id)

        text_request = m.SendTextRequestTextRequest(text=text)
        request = m.SendTextRequest(
            session_id=session_id,
            text_request=text_request,
            feedback=True,  # 开回调，感知开始/结束播报
        )
        resp = await client.send_text_async(request)
        task_id = getattr(resp.body, "request_id", "") or ""
        self._sessions[session_id]["tasks"][task_id] = text

        # 阿里云播报事件是 webhook 回调，需在业务服务起 HTTP 接口接收后调用 _emit_event
        if self._callback:
            await self._callback(SpeakEvent(session_id, task_id, SpeakState.START, text=text))
        return task_id

    async def interrupt(self, session_id: str) -> None:
        """打断当前播报（SendCommand 目前仅支持 interrupt 指令）。"""
        from alibabacloud_avatar20220130 import models as m
        client = self._get_client()
        request = m.SendCommandRequest(
            session_id=session_id,
            command_request=m.SendCommandRequestCommandRequest(command="interrupt"),
        )
        await client.send_command_async(request)
        logger.info("已打断当前播报 session_id=%s", session_id)

    def get_stream_url(self, session_id: str) -> str:
        """
        推流数字人由阿里云直接把流推到 Shopee，容器不接收流，返回空表示"无需本地拉流"。
        若你的链路要中转，可在这里返回自建 RTMP 地址并调整推流适配器。
        """
        return ""

    async def stop_session(self, session_id: str) -> None:
        from alibabacloud_avatar20220130 import models as m
        client = self._get_client()
        await client.stop_instance_async(m.StopInstanceRequest(session_id=session_id))
        self._sessions.pop(session_id, None)
        logger.info("数字人会话已关闭 session_id=%s", session_id)

    def on_speak_event(self, callback: SpeakCallback) -> None:
        self._callback = callback

    async def _emit_event(self, event: SpeakEvent) -> None:
        """供回调 webhook 调用：把阿里云播报事件转成统一事件。"""
        if self._callback:
            await self._callback(event)
