"""
Shopee 评论/弹幕接入适配器 —— 占位接口。

你们团队已有 Shopee API 能力，这里只需要把「收到的评论」转成统一的 Comment 对象，
然后 push 给主循环即可。有两种接法：

    方式 A（轮询）：定时调 Shopee 直播评论接口，拉增量，push 进来
    方式 B（推送）：如果平台提供 webhook/长连接，收到消息后 push 进来

无论哪种，下游只认 Comment 这个结构。
"""

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

import logging

logger = logging.getLogger(__name__)


@dataclass
class Comment:
    comment_id: str
    user_id: str
    text: str
    product_id: str       # 当前正在讲的商品，便于问答引擎定位
    timestamp: float


CommentHandler = Callable[[Comment], Awaitable[None]]


class ShopeeCommentAdapter:
    def __init__(self) -> None:
        self._handler: Optional[CommentHandler] = None

    def on_comment(self, handler: CommentHandler) -> None:
        """注册评论处理回调：收到评论 -> 交给 QA 引擎。"""
        self._handler = handler

    async def _emit(self, comment: Comment) -> None:
        if self._handler:
            await self._handler(comment)

    # ---------- 下面两个方法，团队按你们实际的 Shopee 接入方式二选一实现 ----------

    async def poll_loop(self, interval: float = 2.0) -> None:
        """
        方式 A：轮询拉取。
        TODO(团队): 在这里调用你们的 Shopee API 拉增量评论，
        对每条新评论构造 Comment 并 await self._emit(comment)。
        """
        logger.info("[Shopee] 轮询模式启动（当前为占位，未拉真实数据）")
        seen = set()
        while True:
            # comments = await your_shopee_api.fetch_live_comments(...)
            # for c in comments:
            #     if c.id in seen: continue
            #     seen.add(c.id)
            #     await self._emit(Comment(...))
            await asyncio.sleep(interval)

    async def handle_webhook(self, payload: dict) -> None:
        """
        方式 B：webhook 推送。
        TODO(团队): 在你们的 HTTP 服务收到 Shopee 回调时调用本方法，
        把 payload 解析成 Comment 并 emit。
        """
        logger.info("[Shopee] 收到 webhook（占位）：%s", payload)
        # comment = parse_shopee_payload(payload)
        # await self._emit(comment)

    # ---------- 演示用：注入一条模拟评论，方便无平台时验证 ----------
    async def inject_mock(self, text: str, product_id: str) -> None:
        await self._emit(
            Comment(
                comment_id=f"mock-{id(text)}",
                user_id="mock-user",
                text=text,
                product_id=product_id,
                timestamp=asyncio.get_event_loop().time(),
            )
        )
