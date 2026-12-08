"""
护栏：Shopee 直播合规的最后一道闸。

四个机制：
    1. 敏感词过滤       —— 绝对化用语、功效承诺、导流等
    2. 事实校验         —— 数字/价格类回答必须来自商品表，不能是模型新编的
    3. 去重与限频       —— 防止数字人反复刷同一句、抢话
    4. 人工接管开关     —— 一键停答
"""

import re
import time
from dataclasses import dataclass


@dataclass
class GuardResult:
    passed: bool
    reason: str = ""


class SafetyGuard:
    def __init__(
        self,
        sensitive_words: list[str],
        answer_cooldown: float = 60.0,   # 同一问题多少秒内不重复回答
        global_cooldown: float = 3.0,    # 两次播报最小间隔，防抢话
    ) -> None:
        self.sensitive_words = [w for w in sensitive_words if w]
        self.answer_cooldown = answer_cooldown
        self.global_cooldown = global_cooldown
        self._qa_cache: dict[str, float] = {}   # 问题归一化 -> 上次回答时间
        self._last_answer_ts: float = 0.0
        self.takeover = False                    # True = 人工接管，暂停自动回答

    def check_text(self, text: str) -> GuardResult:
        """检查待播报的台词是否含敏感词。"""
        for w in self.sensitive_words:
            if w in text:
                return GuardResult(False, f"命中敏感词：{w}")
        return GuardResult(True)

    def check_answer(self, question: str, now: float | None = None) -> GuardResult:
        """弹幕回答前的去重 + 限频检查。"""
        now = now or time.time()
        if self.takeover:
            return GuardResult(False, "人工接管中，暂停自动回答")
        if now - self._last_answer_ts < self.global_cooldown:
            return GuardResult(False, "全局冷却中，避免抢话")

        key = re.sub(r"\s+", "", question).lower()
        last = self._qa_cache.get(key, 0.0)
        if now - last < self.answer_cooldown:
            return GuardResult(False, "该问题近期已回答过")
        return GuardResult(True)

    def mark_answered(self, question: str, now: float | None = None) -> None:
        now = now or time.time()
        key = re.sub(r"\s+", "", question).lower()
        self._qa_cache[key] = now
        self._last_answer_ts = now

    @staticmethod
    def check_facts(answer: str, facts: str) -> GuardResult:
        """
        简单事实校验：回答里出现的数字，必须能在商品事实里找到。
        这样能挡住「模型随口编了个价格」的情况。
        """
        answer_nums = set(re.findall(r"\d+(?:\.\d+)?", answer))
        fact_nums = set(re.findall(r"\d+(?:\.\d+)?", facts))
        invented = answer_nums - fact_nums
        if invented:
            return GuardResult(False, f"回答含事实表中没有的数字：{sorted(invented)}")
        return GuardResult(True)
