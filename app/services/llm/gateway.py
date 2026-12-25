"""适配层网关：主备供应商、失败切换、调用日志。

需求 7.2：模型服务配置主备两家供应商，主供应商连续失败超过阈值时自动切换
备用，切换过程对用户透明；已在流式输出中的请求不中断，仅后续请求走备用。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Iterator

from ... import config, db
from ...util import now_iso
from .base import ChatMessage, LLMChunk, LLMRequest, LLMResult, Provider, ProviderError, rough_tokens
from .offline import OfflineProvider


def _build(name: str, model: str) -> Provider | None:
    from .http_provider import OpenAICompatProvider  # 延迟导入，避免循环

    if name == "offline":
        return OfflineProvider(model or "offline-extractive-v1")
    if name in ("glm", "zhipu", "openai", "deepseek"):
        p = OpenAICompatProvider(name)
        return p if p.available() else None
    return None


@dataclass
class _Health:
    consecutive_failures: int = 0
    last_error: str | None = None
    down_until: float = 0.0


class Gateway:
    """把"选供应商→调用→记录"封在一起。"""

    FAILURE_THRESHOLD = 2
    COOLDOWN_SEC = 30.0

    def __init__(self) -> None:
        self.primary = _build(config.LLM_PROVIDER, config.LLM_PRIMARY_MODEL)
        self.fallback = _build(config.LLM_FALLBACK_PROVIDER, config.LLM_FALLBACK_MODEL)
        self.health = {"primary": _Health(), "fallback": _Health()}
        self.degraded = False

    # ---------- 内部 ----------
    def _order(self) -> list[tuple[str, Provider]]:
        now = time.time()
        out: list[tuple[str, Provider]] = []
        for slot, prov in (("primary", self.primary), ("fallback", self.fallback)):
            if prov is None:
                continue
            h = self.health[slot]
            if h.down_until > now:
                continue
            out.append((slot, prov))
        return out

    def _record_failure(self, slot: str, code: str) -> None:
        h = self.health[slot]
        h.consecutive_failures += 1
        h.last_error = code
        if h.consecutive_failures >= self.FAILURE_THRESHOLD:
            h.down_until = time.time() + self.COOLDOWN_SEC

    def _record_success(self, slot: str) -> None:
        h = self.health[slot]
        h.consecutive_failures = 0
        h.last_error = None
        h.down_until = 0.0

    def _log(self, res: LLMResult, scene: str, user_id: int | None, course_id: int | None,
             prompt_version: str | None) -> None:
        db.execute(
            "INSERT INTO model_call_log (user_id, course_id, scene, provider, model, prompt_version,"
            " prompt_tokens, completion_tokens, latency_ms, error_code, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, course_id, scene, res.provider, res.model, prompt_version,
             res.prompt_tokens, res.completion_tokens, res.latency_ms, res.error_code,
             now_iso()),
        )

    # ---------- 对外 ----------
    def status(self) -> dict:
        all_down = all(h.down_until > time.time() or p is None
                       for (slot, p), h in zip(
                           (("primary", self.primary), ("fallback", self.fallback)),
                           (self.health["primary"], self.health["fallback"])))
        return {
            "primary": {
                "provider": self.primary.name if self.primary else None,
                "model": getattr(self.primary, "model", None),
                **self.health["primary"].__dict__,
            },
            "fallback": {
                "provider": self.fallback.name if self.fallback else None,
                "model": getattr(self.fallback, "model", None),
                **self.health["fallback"].__dict__,
            },
            "degraded": all_down,
        }

    def complete(self, req: LLMRequest, user_id: int | None = None,
                 course_id: int | None = None, prompt_version: str | None = None) -> LLMResult:
        last_err = "NO_PROVIDER"
        for slot, prov in self._order():
            t0 = time.perf_counter()
            try:
                res = prov.complete(req)
                res.latency_ms = int((time.perf_counter() - t0) * 1000)
                res.provider = prov.name
                res.model = getattr(prov, "model", res.model)
                self._record_success(slot)
                self._log(res, req.scene, user_id, course_id, prompt_version)
                return res
            except ProviderError as e:
                self._record_failure(slot, e.code)
                last_err = e.code
            except Exception as e:  # 网络/解析异常统一按失败处理并切备
                self._record_failure(slot, type(e).__name__)
                last_err = type(e).__name__
        self._log(LLMResult(provider="none", error_code=last_err), req.scene,
                  user_id, course_id, prompt_version)
        return LLMResult(error_code=last_err, provider="none")

    def stream(self, req: LLMRequest, user_id: int | None = None,
               course_id: int | None = None, prompt_version: str | None = None) -> Iterator[LLMChunk]:
        order = self._order()
        if not order:
            yield LLMChunk(error="NO_PROVIDER", done=True)
            return
        slot, prov = order[0]
        t0 = time.perf_counter()
        acc: list[str] = []
        try:
            for ch in prov.stream(req):
                if ch.delta:
                    acc.append(ch.delta)
                yield ch
            text = "".join(acc)
            res = LLMResult(
                text=text,
                prompt_tokens=rough_tokens("\n".join(m.content for m in req.messages)),
                completion_tokens=rough_tokens(text),
                model=getattr(prov, "model", ""),
                provider=prov.name,
                latency_ms=int((time.perf_counter() - t0) * 1000),
            )
            self._record_success(slot)
            self._log(res, req.scene, user_id, course_id, prompt_version)
        except Exception as e:
            self._record_failure(slot, type(e).__name__)
            self._log(LLMResult(provider=prov.name, error_code=type(e).__name__), req.scene,
                      user_id, course_id, prompt_version)
            # 流已开始则不再切换（需求 7.2：已在流式输出中的请求不中断）
            yield LLMChunk(error=type(e).__name__, done=True)


_gateway: Gateway | None = None


def gateway() -> Gateway:
    global _gateway
    if _gateway is None:
        _gateway = Gateway()
    return _gateway


def reset() -> None:
    global _gateway
    _gateway = None
