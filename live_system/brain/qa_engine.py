"""
弹幕问答引擎：收到一条评论 -> 产出一句可播报的回答。

优先级（成本从低到高，速度从快到慢）：
    规则匹配 FAQ  >  商品知识直读  >  LLM 组织语言
高风险问题（功效/疗效/夸大）直接不答，转人工。

所有回答在交给数字人前，必须经过 SafetyGuard。
"""

import logging
from dataclasses import dataclass

from .knowledge import Product, ProductKnowledge
from .llm import LLMClient
from .safety import SafetyGuard

logger = logging.getLogger(__name__)


# 意图 -> 是否可由规则直接回答
RULE_INTENTS = {
    "price": ["多少钱", "几块钱", "价格", "什么价", "how much"],
    "promotion": ["优惠", "折扣", "便宜", "券", "活动"],
    "spec": ["规格", "尺寸", "颜色", "型号", "多大"],
    "stock": ["有货", "库存", "发货", "什么时候发"],
    "usage": ["怎么用", "使用", "适合", "好用吗"],
}

# 高风险：不自动回答
RISKY_KEYWORDS = ["治疗", "疗效", "治好", "包治", "治病", "绝对", "第一", "最好"]


@dataclass
class AnswerResult:
    should_answer: bool
    text: str = ""
    intent: str = ""
    reason: str = ""


class QAEngine:
    def __init__(
        self,
        knowledge: ProductKnowledge,
        llm: LLMClient,
        guard: SafetyGuard,
    ) -> None:
        self.knowledge = knowledge
        self.llm = llm
        self.guard = guard

    def _detect_intent(self, question: str) -> str:
        for intent, keywords in RULE_INTENTS.items():
            if any(k in question for k in keywords):
                return intent
        return "other"

    async def answer(self, question: str, product_id: str) -> AnswerResult:
        q = question.strip()
        if not q:
            return AnswerResult(False, reason="空问题")

        # 1) 高风险直接不答
        if any(k in q for k in RISKY_KEYWORDS):
            return AnswerResult(False, reason="命中高风险词，转人工")

        # 2) 去重 / 限频
        guard = self.guard.check_answer(q)
        if not guard.passed:
            return AnswerResult(False, reason=guard.reason)

        p: Product = self.knowledge.get(product_id)
        intent = self._detect_intent(q)

        # 3) FAQ 精确匹配（最稳）
        for kw, ans in p.faq.items():
            if kw in q:
                text = ans
                break
        else:
            # 4) 规则直读事实
            if intent == "price":
                text = f"这款{product_name(p)}现在是{p.price}。"
            elif intent == "promotion" and p.promotion:
                text = f"目前的活动是：{p.promotion}。"
            elif intent == "stock" and p.stock:
                text = f"关于发货：{p.stock}。"
            elif intent == "spec" and p.specs:
                text = f"规格有：{'、'.join(p.specs)}。"
            else:
                # 5) LLM 兜底组织语言（只喂事实，不允许编造）
                system = (
                    "你是电商直播主播。只能使用下面商品信息回答，不要编造任何数字或承诺，"
                    "回答控制在两句话内，口语化。回答不了就说'这个我请客服确认一下'。\n"
                    + p.facts_block()
                )
                text = await self.llm.chat(system, q)

        # 6) 出闸前统一检查：敏感词 + 事实数字
        if not self.guard.check_text(text).passed:
            return AnswerResult(False, reason="回答命中敏感词，已拦截")
        if not self.guard.check_facts(text, p.facts_block()).passed:
            return AnswerResult(False, reason="回答含虚构事实，已拦截")

        self.guard.mark_answered(q)
        return AnswerResult(True, text=text, intent=intent)


def product_name(p: Product) -> str:
    return p.name
