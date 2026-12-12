"""Archive of compacted-away messages + `recall` search over it.

Compaction replaces old turns with a summary; the summary inevitably loses details (exact error text,
a file listing, a number). Instead of losing them, every compaction archives the dropped messages here,
and the model can search them with the `recall` tool. Each recall is a traced "memory access".
"""
from __future__ import annotations

import json
from pathlib import Path

from .tools.index import BM25, tokenize

SNIPPET = 1200


def message_text(m: dict) -> str:
    parts = []
    content = m.get("content")
    if content:
        parts.append(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False))
    for tc in m.get("tool_calls") or []:
        fn = tc.get("function", {})
        parts.append(f"CALL {fn.get('name')}({fn.get('arguments', '')})")
    return "\n".join(parts)


def snippet(text: str, terms: list[str], width: int = SNIPPET) -> str:
    if len(text) <= width:
        return text
    low = text.lower()
    pos = min((p for t in terms if (p := low.find(t)) >= 0), default=0)
    start = max(0, pos - width // 3)
    return ("..." if start else "") + text[start:start + width] + ("..." if start + width < len(text) else "")


class MemoryArchive:
    def __init__(self, directory: Path | None = None):
        self.dir = Path(directory) if directory else None
        self.items: list[dict] = []   # {"compaction", "index", "role", "text"}
        self.compactions = 0
        self._bm25: BM25 | None = None

    def add(self, messages: list[dict]) -> str | None:
        """Archive messages dropped by one compaction; returns the archive file path (relative to run dir)."""
        self.compactions += 1
        for i, m in enumerate(messages):
            text = message_text(m)
            if text.strip():
                self.items.append({"compaction": self.compactions, "index": i, "role": m["role"], "text": text})
        self._bm25 = None
        if not self.dir:
            return None
        self.dir.mkdir(parents=True, exist_ok=True)
        f = self.dir / f"compaction_{self.compactions}.json"
        f.write_text(json.dumps(messages, ensure_ascii=False, indent=1), encoding="utf-8")
        return f"{self.dir.name}/{f.name}"

    def search(self, query: str, k: int = 5) -> list[dict]:
        if not self.items:
            return []
        if self._bm25 is None:
            self._bm25 = BM25([tokenize(it["text"]) for it in self.items])
        terms = tokenize(query)
        scores = self._bm25.scores(terms)
        top = max(scores, default=0.0)
        order = [i for i in sorted(range(len(scores)), key=lambda i: -scores[i]) if scores[i] > 0 and scores[i] >= 0.3 * top]
        return [{**self.items[i], "score": round(scores[i], 2), "snippet": snippet(self.items[i]["text"], terms)}
                for i in order[:k]]

    @staticmethod
    def render(hits: list[dict]) -> str:
        return "\n\n".join(f"[archived by compaction #{h['compaction']}, message {h['index']}, {h['role']}]\n{h['snippet']}"
                           for h in hits)
