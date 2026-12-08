"""
主编排：把数字人、内容引擎、弹幕、推流串成一场直播。

这就是整套系统的「主循环」。读这一个文件就能看懂全局时序：

    1. 启动数字人会话 -> 得到一条持续的流
    2. 把流推给 Shopee
    3. 循环：状态机决定下一句讲什么 -> LLM 结合商品事实生成台词 -> send_text 送进去
    4. 收到弹幕 -> QA 引擎生成回答 -> 也通过 send_text 送进去（可打断）
    5. 收到"说完"回调 -> 再送下一句（不抢话）
    6. Ctrl+C -> 停播、清理

换服务商：只改下面 build_provider() 一行。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys

from avatar import AvatarConfig, AvatarProvider, MockAvatarProvider, SpeakEvent
from brain import (
    AnswerResult,
    MockLLMClient,
    ProductKnowledge,
    QAEngine,
    SafetyGuard,
    ScriptEngine,
)
from adapters import Comment, ShopeeCommentAdapter, StreamPusher

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("live")

HERE = os.path.dirname(os.path.abspath(__file__))


def build_provider(use_mock: bool) -> AvatarProvider:
    """唯一需要改的地方：决定用模拟数字人还是真实服务商。"""
    if use_mock:
        return MockAvatarProvider(speak_delay=1.0)
    # 真实服务商：改成你买的那家，例如
    # from avatar import AliyunAvatarProvider
    # return AliyunAvatarProvider(os.environ["ALIYUN_AK"], os.environ["ALIYUN_SECRET"])
    raise RuntimeError("真实服务商未配置：请先在 build_provider() 里登记")


async def main(use_mock: bool = True) -> None:
    # ---------- 1. 装配各环节 ----------
    knowledge = ProductKnowledge()
    knowledge.load(os.path.join(HERE, "data", "products.json"))
    products = knowledge.all()

    llm = MockLLMClient() if use_mock else _real_llm()
    guard = SafetyGuard(sensitive_words=["最好", "第一", "包治", "绝对", "加微信"])
    qa = QAEngine(knowledge, llm, guard)
    script = ScriptEngine(products)

    provider = build_provider(use_mock)
    pusher = StreamPusher()  # TODO(团队): 传入 Shopee RTMP 地址
    comment_adapter = ShopeeCommentAdapter()

    # ---------- 2. 状态：当前是否有话在播 ----------
    state = {"speaking": False, "product_id": products[0].product_id if products else ""}
    speak_done = asyncio.Event()

    async def on_speak(event: SpeakEvent) -> None:
        """数字人回调：说完一句 -> 通知主循环可以送下一句。"""
        if event.state.value == "end":
            state["speaking"] = False
            speak_done.set()

    provider.on_speak_event(on_speak)

    async def on_comment(comment: Comment) -> None:
        """收到弹幕 -> 生成回答 -> 送进数字人（打断当前播报）。"""
        result: AnswerResult = await qa.answer(comment.text, comment.product_id)
        if result.should_answer:
            await provider.send_text(state["session_id"], result.text, interrupt=True)
            logger.info("回答弹幕：%s", result.text)
        else:
            logger.info("跳过弹幕（%s）：%s", result.reason, comment.text)

    comment_adapter.on_comment(on_comment)

    # ---------- 3. 启动会话 + 推流 ----------
    config = AvatarConfig(
        avatar_id="public_female_01",
        voice_id="zh-CN-XiaoxiaoNeural",
        language="zh-CN",
        watermark_text="AI Host",
    )
    state["session_id"] = await provider.start_session(config)
    stream_url = provider.get_stream_url(state["session_id"])
    pusher.start(stream_url)
    logger.info("直播已开始，流地址：%s", stream_url)

    # 启动评论轮询（真实接入时换成你们的 Shopee API）
    poll_task = asyncio.create_task(comment_adapter.poll_loop())

    # ---------- 4. 主循环：一句一句送台词 ----------
    try:
        while True:
            plan = script.next_plan()
            if plan.product:
                state["product_id"] = plan.product.product_id

            instruction = plan.instruction
            if plan.product:
                instruction += "\n必须使用的真实商品信息：\n" + plan.product.facts_block()
            system = (
                "你是 Shopee 直播主播，用口语化中文讲一两句话，"
                "热情自然、不夸大、不承诺，严格使用给定的商品信息。"
            )
            line = await llm.chat(system, instruction)

            # 出闸检查
            if guard.check_text(line).passed:
                state["speaking"] = True
                speak_done.clear()
                await provider.send_text(state["session_id"], line)
                logger.info("[%s] 数字人讲：%s", plan.stage.value, line)
            else:
                logger.warning("台词被护栏拦截，跳过：%s", line)

            # 演示：3 秒后注入一条模拟弹幕，方便无平台时看问答流程
            if os.environ.get("DEMO_COMMENT") == "1":
                asyncio.create_task(
                    comment_adapter.inject_mock("多少钱？", state["product_id"])
                )

            # 等这句说完再送下一句（避免抢话）
            try:
                await asyncio.wait_for(speak_done.wait(), timeout=15)
            except asyncio.TimeoutError:
                logger.warning("等待播报回调超时，继续下一句")
                state["speaking"] = False

            await asyncio.sleep(plan.pause_after)

    except KeyboardInterrupt:
        logger.info("收到停止信号，正在收尾...")
    finally:
        poll_task.cancel()
        pusher.stop()
        await provider.stop_session(state["session_id"])
        if hasattr(provider, "close"):
            await provider.close()
        logger.info("直播已结束，资源已清理")


def _real_llm():
    from brain import LLMClient
    return LLMClient(
        api_key=os.environ["LLM_API_KEY"],
        base_url=os.environ.get("LLM_BASE_URL", "https://api.example.com/v1"),
        model=os.environ.get("LLM_MODEL", "doubao-pro-32k"),
    )


if __name__ == "__main__":
    use_mock = "--real" not in sys.argv
    if use_mock:
        logger.info("使用 MOCK 模式（无需买服务即可跑通全流程）；加 --real 切真实服务")
    asyncio.run(main(use_mock=use_mock))
