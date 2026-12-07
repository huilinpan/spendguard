"""模型客户端：只负责"把话说顺"，不参与任何判断。

三档实现：
- `NullLLM`   ：不调用，直接返回模板（默认，保证离线可用）；
- `ScriptedLLM`：测试用，返回固定文本或抛异常；
- `DeepSeekLLM`：真实调用（需要 `LLM_API_KEY`，走 OpenAI 兼容接口）。

**任何实现都拿不到 DocumentSet、拿不到引擎函数**——它只能看到一段提示词。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class LLMResponse:
    text: str
    tokens: int = 0


class LLMClient(Protocol):
    name: str

    def complete(self, system: str, user: str) -> LLMResponse: ...


class NullLLM:
    """默认实现：不联网，返回空串，由调用方回退模板。"""

    name = "null"

    def complete(self, system: str, user: str) -> LLMResponse:
        return LLMResponse(text="", tokens=0)


class ScriptedLLM:
    """测试用：返回预置文本；`raises=True` 时模拟调用失败。"""

    def __init__(self, text: str, *, tokens: int = 0, name: str = "scripted", raises: bool = False) -> None:
        self._text = text
        self._tokens = tokens
        self._raises = raises
        self.name = name
        self.calls = 0

    def complete(self, system: str, user: str) -> LLMResponse:
        self.calls += 1
        if self._raises:
            raise RuntimeError("模拟模型超时")
        return LLMResponse(text=self._text, tokens=self._tokens)


class DeepSeekLLM:
    """真实模型。只依赖 httpx（环境里已有）。"""

    name = "deepseek-chat"

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str = "deepseek-chat",
        timeout: float = 20.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("LLM_API_KEY") or os.environ.get("DEEPSEEK_API_KEY") or ""
        self._base_url = (base_url or os.environ.get("LLM_BASE_URL") or "https://api.deepseek.com").rstrip("/")
        self._model = model
        self._timeout = timeout
        self.name = model

    def available(self) -> bool:
        return bool(self._api_key)

    def complete(self, system: str, user: str) -> LLMResponse:
        if not self._api_key:
            raise RuntimeError("未配置 LLM_API_KEY")
        import httpx  # 延迟导入，未装也能用其他实现

        resp = httpx.post(
            f"{self._base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self._api_key}"},
            json={
                "model": self._model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "temperature": 0.0,  # 措辞层要可复现，便于前后对比
                "max_tokens": 600,
            },
            timeout=self._timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        text = data["choices"][0]["message"]["content"]
        tokens = int(data.get("usage", {}).get("total_tokens", 0))
        return LLMResponse(text=text, tokens=tokens)


def default_client() -> LLMClient:
    """有 key 用真模型，没有就用 NullLLM（离线可跑）。"""
    ds = DeepSeekLLM()
    return ds if ds.available() else NullLLM()
