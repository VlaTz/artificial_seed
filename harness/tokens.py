"""Cheap token estimates. Exact numbers come from `usage` in LLM responses;
estimates are only used for the part of the context the server has not counted yet."""
from __future__ import annotations

import json

MESSAGE_OVERHEAD = 6  # role tags / separators added by chat templates


def estimate_text(text: str | None) -> int:
    if not text:
        return 0
    # ~4 bytes per token for English/code, UTF-8 Cyrillic is 2 bytes/char -> ~2 chars per token.
    return len(text.encode("utf-8")) // 4 + 1


def estimate_message(msg: dict) -> int:
    n = MESSAGE_OVERHEAD + estimate_text(msg.get("content") if isinstance(msg.get("content"), str) else
                                         json.dumps(msg.get("content"), ensure_ascii=False))
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function", {})
        n += estimate_text(fn.get("name", "")) + estimate_text(fn.get("arguments", "")) + 4
    return n


def estimate_messages(messages: list[dict]) -> int:
    return sum(estimate_message(m) for m in messages)


def estimate_tools(tools: list[dict] | None) -> int:
    return estimate_text(json.dumps(tools, ensure_ascii=False)) if tools else 0
