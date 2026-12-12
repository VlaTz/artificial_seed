"""Run metrics and trace.

Every event and every LLM call is appended to <run_dir>/trace.jsonl as it happens, so the UI (or `tail -f`)
can follow a run live - also when the run is executed by another process (benchmark subprocess).
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from .llm import Usage
from .tokens import estimate_message, estimate_tools


class PrefixTracker:
    """Detects requests whose prefix differs from the previous request.

    A self-hosted server (vLLM/SGLang APC) reuses KV-cache only for an identical token prefix, so
    each "break" (tools changed, or an earlier message was edited/removed) forces a full re-prefill.
    This works even when the server does not report cached_tokens.
    """

    def __init__(self):
        self.prev: list[str] | None = None
        self.prev_tools: str | None = None

    def check(self, messages: list[dict], tools: list[dict] | None) -> tuple[bool, int]:
        ser = [json.dumps(m, sort_keys=True, ensure_ascii=False) for m in messages]
        tools_ser = json.dumps(tools, sort_keys=True, ensure_ascii=False)
        if self.prev is None:
            stable, reusable = True, 0
        elif tools_ser != self.prev_tools:
            stable, reusable = False, 0
        else:
            common = 0
            for a, b in zip(self.prev, ser):
                if a != b:
                    break
                common += 1
            stable = common == len(self.prev)
            reusable = estimate_tools(tools) + sum(estimate_message(m) for m in messages[:common])
        self.prev, self.prev_tools = ser, tools_ser
        return stable, reusable


class Metrics:
    def __init__(self, run_dir: str | Path | None = None):
        self.run_dir = Path(run_dir) if run_dir else None
        self.calls: list[dict] = []
        self.events: list[dict] = []
        self.started = time.monotonic()
        self.prefix = PrefixTracker()
        self._lock = threading.Lock()
        if self.run_dir:
            self.run_dir.mkdir(parents=True, exist_ok=True)

    @property
    def trace_path(self) -> Path | None:
        return self.run_dir / "trace.jsonl" if self.run_dir else None

    def _write(self, rec: dict) -> None:
        if not self.run_dir:
            return
        line = json.dumps(rec, ensure_ascii=False, default=str)
        with self._lock, self.trace_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def _stamp(self) -> dict:
        return {"t": round(time.monotonic() - self.started, 3), "ts": round(time.time(), 3)}

    def record_call(self, step: int, usage: Usage, latency: float, *, purpose: str = "agent",
                    prefix_stable: bool = True, reusable_prefix_est: int = 0, n_messages: int = 0) -> None:
        rec = dict(step=step, purpose=purpose, prompt_tokens=usage.prompt_tokens,
                   completion_tokens=usage.completion_tokens, cached_tokens=usage.cached_tokens,
                   reasoning_tokens=usage.reasoning_tokens, cost=usage.cost,
                   latency=round(latency, 3), prefix_stable=prefix_stable,
                   reusable_prefix_est=reusable_prefix_est, n_messages=n_messages)
        self.calls.append(rec)
        self._write({"kind": "llm_call", **self._stamp(), **rec})

    def event(self, kind: str, **data) -> None:
        rec = dict(kind=kind, **self._stamp(), **data)
        self.events.append(rec)
        self._write(rec)

    def count(self, kind: str) -> int:
        return sum(1 for e in self.events if e["kind"] == kind)

    def summary(self) -> dict:
        c = self.calls
        agent_calls = [x for x in c if x["purpose"] == "agent"]
        return {
            "llm_calls": len(c),
            "prompt_tokens": sum(x["prompt_tokens"] for x in c),
            "completion_tokens": sum(x["completion_tokens"] for x in c),
            "cached_tokens_reported": sum(x["cached_tokens"] for x in c),
            "reasoning_tokens": sum(x.get("reasoning_tokens", 0) for x in c),
            # None when the provider reports no cost; partial sums are flagged by cost_complete
            "cost_usd": round(sum(x["cost"] for x in c if x.get("cost") is not None), 6)
                        if any(x.get("cost") is not None for x in c) else None,
            "cost_complete": all(x.get("cost") is not None for x in c),
            "reusable_prefix_tokens_est": sum(x["reusable_prefix_est"] for x in c),
            "peak_prompt_tokens": max((x["prompt_tokens"] for x in c), default=0),
            "prefix_breaks": sum(1 for x in agent_calls[1:] if not x["prefix_stable"]),
            "compactions": self.count("compaction"),
            "compactions_llm": sum(1 for e in self.events if e["kind"] == "compaction" and e.get("llm_used")),
            "tool_calls": self.count("tool_call"),
            "tool_errors": self.count("tool_error"),
            "tools_loaded": self.count("tool_loaded"),
            "memory_accesses": self.count("memory_access"),
            "wall_time_s": round(time.monotonic() - self.started, 1),
        }

    def save(self, messages: list[dict] | None = None, extra: dict | None = None) -> None:
        if not self.run_dir:
            return
        (self.run_dir / "summary.json").write_text(
            json.dumps({**self.summary(), **(extra or {})}, indent=2, ensure_ascii=False), encoding="utf-8")
        with (self.run_dir / "calls.jsonl").open("w", encoding="utf-8") as f:
            for x in self.calls:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
        if messages is not None:
            (self.run_dir / "messages.json").write_text(
                json.dumps(messages, indent=1, ensure_ascii=False), encoding="utf-8")
