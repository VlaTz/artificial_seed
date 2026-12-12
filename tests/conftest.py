"""Test helpers: a scripted fake LLM that also simulates a server-side prefix (KV) cache."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harness.config import Settings  # noqa: E402
from harness.llm import LLMResponse, Usage  # noqa: E402
from harness.tokens import estimate_message, estimate_tools  # noqa: E402


def call(_name: str, _id: str | None = None, **args) -> dict:
    return {"id": _id or f"c_{_name}_{abs(hash(json.dumps(args, sort_keys=True))) % 10**6}", "type": "function",
            "function": {"name": _name, "arguments": json.dumps(args)}}


def raw_call(name: str, arguments: str, _id: str = "c_raw") -> dict:
    return {"id": _id, "type": "function", "function": {"name": name, "arguments": arguments}}


def fake_usage(prompt: int, completion: int, cached: int) -> Usage:
    """Like an OpenRouter reply: $0.30/M input, $0.03/M cached input, $1/M output."""
    cost = ((prompt - cached) * 0.30 + cached * 0.03 + completion * 1.0) / 1e6
    return Usage(prompt, completion, cached, cost=round(cost, 8))


class FakeLLM:
    """policy(messages, tools, n) -> LLMResponse | list[tool_call] | str | Exception."""

    def __init__(self, policy):
        self.policy = policy
        self.requests: list[dict] = []
        self._prev: list[str] | None = None
        self._prev_tools = None

    def chat(self, messages, tools=None, *, tool_choice="auto", max_tokens=None):
        msgs = copy.deepcopy(messages)
        self.requests.append({"messages": msgs, "tools": copy.deepcopy(tools)})
        prompt = sum(estimate_message(m) for m in msgs) + estimate_tools(tools)
        # simulated automatic prefix caching: reuse = identical leading messages (+tools)
        ser = [json.dumps(m, sort_keys=True) for m in msgs]
        cached = 0
        if self._prev is not None and json.dumps(tools, sort_keys=True) == self._prev_tools:
            for i, (a, b) in enumerate(zip(self._prev, ser)):
                if a != b:
                    break
                cached += estimate_message(msgs[i])
            cached += estimate_tools(tools) if cached else 0
        self._prev, self._prev_tools = ser, json.dumps(tools, sort_keys=True)
        out = self.policy(msgs, tools, len(self.requests))
        if isinstance(out, Exception):
            raise out
        if isinstance(out, LLMResponse):
            out.usage = out.usage if out.usage.prompt_tokens else fake_usage(prompt, 20, cached)
            return out
        if isinstance(out, str):
            return LLMResponse(out, [], fake_usage(prompt, 20, cached), "stop")
        return LLMResponse("", list(out), fake_usage(prompt, 30, cached), "tool_calls")


def check_pairing(messages: list[dict]) -> None:
    """Every assistant tool_call is followed by its tool results; no orphan tool messages."""
    i = 0
    while i < len(messages):
        m = messages[i]
        if m["role"] == "tool":
            raise AssertionError(f"orphan tool message at {i}")
        if m["role"] == "assistant" and m.get("tool_calls"):
            ids = [tc["id"] for tc in m["tool_calls"]]
            got = [messages[i + 1 + k].get("tool_call_id") for k in range(len(ids)) if i + 1 + k < len(messages)]
            assert got == ids, f"tool results {got} do not match calls {ids} at {i}"
            i += len(ids)
        i += 1


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n\n\nclass Calc:\n    def mul(self, a, b):\n        return a * b\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    import sqlite3
    con = sqlite3.connect(tmp_path / "data" / "shop.db")
    con.execute("CREATE TABLE products (sku TEXT, qty INTEGER)")
    con.executemany("INSERT INTO products VALUES (?, ?)", [("A", 1), ("B", 10), ("C", 3)])
    con.commit()
    con.close()
    return tmp_path


@pytest.fixture
def settings(workspace: Path) -> Settings:
    return Settings(workdir=str(workspace), model="fake", verbose=False, skills_dir=str(ROOT / "skills"), sandbox="none",
                    context_window=32768, max_tokens=1000, max_steps=30)
