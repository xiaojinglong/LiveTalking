"""
大模型客户端（OpenAI 兼容接口）。

豆包、通义千问、DeepSeek 等都提供 OpenAI 兼容的 /chat/completions，
只要换 base_url 和 model 即可，不用改调用代码。

注意边界：
    LLM 只负责「把想法组织成自然的句子」，
    绝不让 LLM 自己编造价格、优惠、库存 —— 这些必须从商品知识库读取后拼进去。
"""


class LLMClient:
    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        timeout: float = 15.0,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._client = None

    def _get_client(self):
        # 延迟导入，没装 openai 也能跑 mock 流程
        if self._client is None:
            from openai import AsyncOpenAI
            self._client = AsyncOpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=self.timeout,
            )
        return self._client

    async def chat(self, system: str, user: str, max_tokens: int = 200) -> str:
        """返回模型生成的一句话文本。"""
        client = self._get_client()
        resp = await client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            max_tokens=max_tokens,
            temperature=0.7,
        )
        return (resp.choices[0].message.content or "").strip()


class MockLLMClient(LLMClient):
    """离线模拟，直接回传固定句子，用于无 API Key 时验证流程。"""

    def __init__(self) -> None:
        super().__init__("mock", "mock", "mock")

    async def chat(self, system: str, user: str, max_tokens: int = 200) -> str:
        return f"（模拟生成）{user[:40]}"
