"""模型适配层（需求 5.2：封装不同供应商的调用与流式解析）。

业务模块只依赖本模块暴露的接口，切换供应商不影响业务代码。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Iterator, Protocol


@dataclass
class ChatMessage:
    role: str          # system / user / assistant
    content: str


@dataclass
class LLMRequest:
    messages: list[ChatMessage]
    temperature: float = 0.2
    max_tokens: int = 900
    json_mode: bool = False
    scene: str = "chat"


@dataclass
class LLMChunk:
    delta: str = ""
    done: bool = False
    error: str | None = None


@dataclass
class LLMResult:
    text: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = ""
    provider: str = ""
    latency_ms: int = 0
    error_code: str | None = None
    extra: dict = field(default_factory=dict)


class Provider(Protocol):
    name: str

    def available(self) -> bool: ...

    def stream(self, req: LLMRequest) -> Iterator[LLMChunk]: ...

    def complete(self, req: LLMRequest) -> LLMResult: ...


class ProviderError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def rough_tokens(text: str) -> int:
    """粗略 token 估算：中文按字符、英文按 4 字符。仅用于成本统计。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, cjk + other // 4)
