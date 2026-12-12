"""OpenAI-compatible chat client with deterministic error handling.

Everything here is handled by the harness, never shown to the model:
transient HTTP errors / rate limits -> retry with backoff; malformed responses -> retry;
context overflow -> typed exception so the agent can compact and retry.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass, field

import requests

from .config import Settings

RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
OVERFLOW_MARKERS = (
    "context length", "context_length", "maximum context", "context window", "too many tokens",
    "prompt is too long", "input is too long", "exceeds the model", "max_model_len", "reduce the length",
)


class LLMError(RuntimeError):
    pass


class ContextOverflowError(LLMError):
    pass


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0  # reported by the server's prefix cache (vLLM/OpenAI/DeepSeek), 0 if unknown
    cost: float | None = None  # USD, when the provider reports it (OpenRouter: usage.cost); None = unknown
    reasoning_tokens: int = 0  # part of completion_tokens spent on hidden reasoning

    @classmethod
    def parse(cls, raw: dict | None) -> "Usage":
        raw = raw or {}
        details = raw.get("prompt_tokens_details") or {}
        cached = (details.get("cached_tokens") or raw.get("cached_tokens")
                  or raw.get("prompt_cache_hit_tokens") or 0)
        cost = raw.get("cost")
        reasoning = (raw.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
        return cls(int(raw.get("prompt_tokens") or 0), int(raw.get("completion_tokens") or 0), int(cached),
                   float(cost) if isinstance(cost, (int, float)) else None, int(reasoning))


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[dict]
    usage: Usage
    finish_reason: str = ""
    latency: float = 0.0
    raw: dict = field(default_factory=dict)


def is_overflow(text: str) -> bool:
    t = text.lower()
    return any(m in t for m in OVERFLOW_MARKERS)


class LLMClient:
    def __init__(self, settings: Settings, session: requests.Session | None = None, sleep=time.sleep):
        self.s = settings
        self.http = session or requests.Session()
        self.sleep = sleep
        self.retries = 0  # counted for metrics

    def chat(self, messages: list[dict], tools: list[dict] | None = None, *, tool_choice: str = "auto",
             max_tokens: int | None = None) -> LLMResponse:
        payload: dict = {"model": self.s.model, "messages": messages, "temperature": self.s.temperature,
                         "max_tokens": max_tokens or self.s.max_tokens}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
        payload.update(self.s.extra)
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.s.api_key}"}
        url = f"{self.s.base_url.rstrip('/')}/chat/completions"
        last_error = "unknown"
        for attempt in range(self.s.max_retries + 1):
            if attempt:
                self.retries += 1
            t0 = time.monotonic()
            try:
                r = self.http.post(url, json=payload, headers=headers, timeout=self.s.request_timeout)
            except (requests.ConnectionError, requests.Timeout) as e:
                last_error = f"{type(e).__name__}: {e}"
                self._backoff(attempt)
                continue
            text = r.text or ""
            if r.status_code in RETRY_STATUS:
                last_error = f"HTTP {r.status_code}: {text[:300]}"
                self._backoff(attempt, r.headers.get("Retry-After"))
                continue
            if r.status_code >= 400:
                if is_overflow(text):
                    raise ContextOverflowError(text[:500])
                raise LLMError(f"HTTP {r.status_code}: {text[:500]}")
            try:
                data = r.json()
                if "error" in data and "choices" not in data:
                    err = str(data["error"])
                    if is_overflow(err):
                        raise ContextOverflowError(err[:500])
                    raise ValueError(err)
                choice = data["choices"][0]
                msg = choice.get("message") or {}
            except ContextOverflowError:
                raise
            except Exception as e:  # malformed body -> retry
                last_error = f"malformed response: {e}; body={text[:200]}"
                self._backoff(attempt)
                continue
            return LLMResponse(
                content=(msg.get("content") or "").strip(),
                tool_calls=list(msg.get("tool_calls") or []),
                usage=Usage.parse(data.get("usage")),
                finish_reason=choice.get("finish_reason") or "",
                latency=time.monotonic() - t0,
                raw=data,
            )
        raise LLMError(f"LLM request failed after {self.s.max_retries + 1} attempts: {last_error}")

    def _backoff(self, attempt: int, retry_after: str | None = None) -> None:
        delay = min(60.0, 2.0 ** attempt) + random.uniform(0, 0.5)
        if retry_after:
            try:
                delay = max(delay, float(retry_after))
            except ValueError:
                pass
        self.sleep(delay)
