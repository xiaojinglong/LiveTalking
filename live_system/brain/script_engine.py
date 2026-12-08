"""
直播状态机：决定「下一句该讲什么」。

把一场直播拆成固定环节，逐环节推进。每次只产出「讲什么主题」，
具体句子交给 LLM 结合商品事实生成。这样数字人不会循环念同一段，
也满足 Shopee「不能纯重复、不能纯预录」的要求。
"""

from dataclasses import dataclass
from enum import Enum
from typing import List, Optional

from .knowledge import Product


class Stage(str, Enum):
    OPENING = "opening"          # 开场欢迎
    HIGHLIGHT = "highlight"      # 今日预告
    PRODUCT_PAIN = "pain"        # 痛点引入
    PRODUCT_POINT = "point"      # 卖点讲解
    PRODUCT_USE = "use"          # 使用场景
    PRODUCT_PRICE = "price"      # 价格优惠
    PRODUCT_QA = "qa"            # 答疑留白
    SWITCH = "switch"            # 换品过渡
    CLOSING = "closing"          # 收尾引导


@dataclass
class SpeakPlan:
    """一条播报计划：告诉上层「现在该讲哪个主题」。"""
    stage: Stage
    product: Optional[Product]
    instruction: str      # 给 LLM 的指令
    pause_after: float    # 说完这句后停多少秒再进入下一句


class ScriptEngine:
    def __init__(self, products: List[Product]) -> None:
        self.products = products
        self.cursor = 0                      # 当前讲到第几个商品
        self.point_cursor = 0                # 当前商品讲到第几个卖点
        self.total_products = len(products)

    def _current_product(self) -> Optional[Product]:
        if not self.products:
            return None
        return self.products[self.cursor % self.total_products]

    def next_plan(self) -> SpeakPlan:
        """
        每次调用返回一个环节，并推进内部游标。
        main 主循环不断调用它，就形成「连续的直播」。
        """
        p = self._current_product()

        if p is None:
            return SpeakPlan(Stage.CLOSING, None, "没有商品，做简短收尾。", 10)

        if self.point_cursor == 0 and self.cursor == 0:
            self.point_cursor = 1
            return SpeakPlan(
                Stage.OPENING, p,
                "热情欢迎观众，预告今天有几款好物，控制在两句话内。", 2.0,
            )

        # 围绕当前商品依次推进
        if self.point_cursor <= len(p.selling_points):
            point = p.selling_points[self.point_cursor - 1]
            self.point_cursor += 1
            return SpeakPlan(
                Stage.PRODUCT_POINT, p,
                f"自然地说出这个卖点，不要生硬罗列：{point}", 1.5,
            )

        if self.point_cursor == len(p.selling_points) + 1:
            self.point_cursor += 1
            return SpeakPlan(
                Stage.PRODUCT_PRICE, p,
                "报出真实价格和优惠，引导查看商品卡，不要夸大。", 2.0,
            )

        # 当前商品讲完，切换到下一个
        self.cursor += 1
        self.point_cursor = 0
        if self.cursor >= self.total_products:
            self.cursor = 0  # 一轮讲完从头再来，但话术由 LLM 重新组织，非原样循环
            return SpeakPlan(
                Stage.SWITCH, p,
                "第一轮商品已讲完，换一种说法回顾最受欢迎的一款，欢迎新进来的观众。", 2.0,
            )
        return SpeakPlan(
            Stage.SWITCH, p,
            "过渡到下一款商品，制造一点期待。", 1.5,
        )
