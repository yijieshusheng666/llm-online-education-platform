"""OpenAI 兼容协议提供方（智谱 GLM / DeepSeek / OpenAI 均适用）。

仅使用标准库 urllib，避免额外依赖。配置项：
  EDU_LLM_PROVIDER=glm
  EDU_LLM_BASE_URL=https://open.bigmodel.cn/api/paas/v4
  EDU_LLM_API_KEY=...
  EDU_LLM_MODEL=glm-4.5-flash
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Iterator

from ... import config
from .base import LLMChunk, LLMRequest, LLMResult, ProviderError, rough_tokens

DEFAULTS = {
    "glm": ("https://open.bigmodel.cn/api/paas/v4", "glm-4.5-flash", "EDU_ZHIPU_API_KEY"),
    "zhipu": ("https://open.bigmodel.cn/api/paas/v4", "glm-4.5-flash", "EDU_ZHIPU_API_KEY"),
    "deepseek": ("https://api.deepseek.com/v1", "deepseek-chat", "EDU_DEEPSEEK_API_KEY"),
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini", "EDU_OPENAI_API_KEY"),
}


class OpenAICompatProvider:
    def __init__(self, name: str, model: str | None = None):
        base, default_model, key_env = DEFAULTS[name]
        self.name = name
        self.base = os.getenv("EDU_LLM_BASE_URL", base).rstrip("/")
        self.model = (config.LLM_PRIMARY_MODEL if model is None else model) or default_model
        self.api_key = os.getenv(key_env) or os.getenv("EDU_LLM_API_KEY") or ""

    def available(self) -> bool:
        return bool(self.api_key)

    def _payload(self, req: LLMRequest, stream: bool) -> bytes:
        body: dict = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in req.messages],
            "temperature": req.temperature,
            "max_tokens": req.max_tokens,
            "stream": stream,
        }
        if req.json_mode:
            body["response_format"] = {"type": "json_object"}
        return json.dumps(body, ensure_ascii=False).encode()

    def _open(self, req: LLMRequest, stream: bool):
        r = urllib.request.Request(
            self.base + "/chat/completions",
            data=self._payload(req, stream),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        try:
            timeout = min(config.LLM_TIMEOUT_SEC, config.STREAM_TIMEOUT_SEC) if stream else config.LLM_TIMEOUT_SEC
            return urllib.request.urlopen(r, timeout=timeout)
        except urllib.error.HTTPError as e:
            raise ProviderError(f"HTTP_{e.code}", e.read()[:200].decode("utf-8", "ignore"))
        except urllib.error.URLError as e:
            raise ProviderError("NETWORK", str(e.reason))

    def complete(self, req: LLMRequest) -> LLMResult:
        with self._open(req, False) as resp:
            data = json.loads(resp.read().decode())
        choice = data["choices"][0]["message"]["content"]
        if not isinstance(choice, str) or not choice.strip():
            raise ProviderError("EMPTY_RESPONSE")
        usage = data.get("usage") or {}
        return LLMResult(
            text=choice,
            prompt_tokens=usage.get("prompt_tokens", rough_tokens("\n".join(m.content for m in req.messages))),
            completion_tokens=usage.get("completion_tokens", rough_tokens(choice)),
            model=self.model,
            provider=self.name,
        )

    def stream(self, req: LLMRequest) -> Iterator[LLMChunk]:
        with self._open(req, True) as resp:
            for line in resp:
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                payload = line[5:].strip()
                if payload == b"[DONE]":
                    break
                try:
                    data = json.loads(payload)
                except json.JSONDecodeError:
                    raise ProviderError("INVALID_STREAM")
                if data.get("error"):
                    raise ProviderError("STREAM_ERROR")
                delta = (data.get("choices") or [{}])[0].get("delta", {}).get("content")
                if delta:
                    yield LLMChunk(delta=delta)
        yield LLMChunk(done=True)
