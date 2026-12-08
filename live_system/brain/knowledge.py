"""
商品知识库。

原则：
    价格、优惠、库存、规格这类「事实」只能从商品表读，绝不交给大模型编。
    大模型只负责把这些事实组织成好听的一句话。
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import List


@dataclass
class Product:
    product_id: str
    name: str
    price: str                      # 真实价格，字符串避免浮点误差
    promotion: str = ""             # 真实优惠
    stock: str = ""                 # 库存描述
    selling_points: List[str] = field(default_factory=list)
    specs: List[str] = field(default_factory=list)
    target_users: List[str] = field(default_factory=list)
    faq: dict = field(default_factory=dict)          # 问题关键词 -> 标准答案
    forbidden_claims: List[str] = field(default_factory=list)  # 禁止宣传内容

    def facts_block(self) -> str:
        """拼成给 LLM 的事实块，明确告诉模型只能用这些。"""
        return (
            f"商品：{self.name}\n"
            f"价格：{self.price}\n"
            f"优惠：{self.promotion or '无'}\n"
            f"库存：{self.stock or '不详'}\n"
            f"卖点：{'；'.join(self.selling_points)}\n"
            f"规格：{'；'.join(self.specs)}\n"
            f"适合人群：{'；'.join(self.target_users)}"
        )


class ProductKnowledge:
    def __init__(self) -> None:
        self._products: dict = {}

    def load(self, path: str) -> None:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        for item in data.get("products", []):
            p = Product(
                product_id=item["product_id"],
                name=item["name"],
                price=str(item.get("price", "")),
                promotion=item.get("promotion", ""),
                stock=item.get("stock", ""),
                selling_points=item.get("selling_points", []),
                specs=item.get("specs", []),
                target_users=item.get("target_users", []),
                faq=item.get("faq", {}),
                forbidden_claims=item.get("forbidden_claims", []),
            )
            self._products[p.product_id] = p

    def get(self, product_id: str) -> Product:
        return self._products[product_id]

    def all(self) -> List[Product]:
        return list(self._products.values())
