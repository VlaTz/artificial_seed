"""Tool search: BM25 over names/descriptions/params, optionally fused with embeddings (RRF)."""
from __future__ import annotations

import hashlib
import logging
import math
import re
from collections import Counter

import requests

from .base import ToolSpec
from .registry import Registry

log = logging.getLogger(__name__)
_WORD = re.compile(r"[a-zа-яё0-9]+")
_STOP = {"the", "a", "an", "of", "to", "and", "or", "in", "on", "for", "with", "is", "by", "from", "as", "at",
         "it", "be", "this", "that", "file", "files"}


def tokenize(text: str) -> list[str]:
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text).replace("_", " ").replace("-", " ").lower()
    out = []
    for w in _WORD.findall(text):
        if w in _STOP:
            continue
        out.append(w)
        if len(w) > 5:          # crude stemming: "queries"/"query", "commits"/"commit"
            out.append(w[:5])
    return out


def doc_text(t: ToolSpec) -> str:
    props = t.parameters.get("properties", {}) or {}
    param_text = " ".join(f"{k} {v.get('description', '')}" for k, v in props.items() if isinstance(v, dict))
    # name twice: it is the most informative field
    return f"{t.name} {t.name} {t.source} {' '.join(t.tags)} {t.description} {param_text}"


class BM25:
    def __init__(self, docs: list[list[str]], k1: float = 1.4, b: float = 0.75):
        self.docs = [Counter(d) for d in docs]
        self.lens = [len(d) for d in docs]
        self.avg = sum(self.lens) / max(len(docs), 1)
        self.k1, self.b = k1, b
        df = Counter(w for d in self.docs for w in d)
        n = len(docs)
        self.idf = {w: math.log(1 + (n - f + 0.5) / (f + 0.5)) for w, f in df.items()}

    def scores(self, query: list[str]) -> list[float]:
        out = []
        for d, dl in zip(self.docs, self.lens):
            s = 0.0
            for w in set(query):
                if w in d:
                    tf = d[w]
                    s += self.idf[w] * tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * dl / self.avg))
            out.append(s)
        return out


class Embedder:
    """OpenAI-compatible /embeddings with an in-memory cache keyed by text hash."""

    def __init__(self, base_url: str, model: str, api_key: str = "EMPTY", timeout: float = 30):
        self.url = f"{base_url.rstrip('/')}/embeddings"
        self.model, self.timeout = model, timeout
        self.headers = {"Authorization": f"Bearer {api_key or 'EMPTY'}"}
        self.cache: dict[str, list[float]] = {}

    def embed(self, texts: list[str]) -> list[list[float]]:
        keys = [hashlib.sha1(t.encode()).hexdigest() for t in texts]
        missing = [(k, t) for k, t in zip(keys, texts) if k not in self.cache]
        for i in range(0, len(missing), 64):
            batch = missing[i:i + 64]
            r = requests.post(self.url, json={"model": self.model, "input": [t for _, t in batch]},
                              headers=self.headers, timeout=self.timeout)
            r.raise_for_status()
            for (k, _), item in zip(batch, sorted(r.json()["data"], key=lambda d: d["index"])):
                self.cache[k] = item["embedding"]
        return [self.cache[k] for k in keys]


def _cos(a: list[float], b: list[float]) -> float:
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


class ToolIndex:
    def __init__(self, registry: Registry, embedder: Embedder | None = None):
        self.registry = registry
        self.embedder = embedder
        self._version = -1
        self._specs: list[ToolSpec] = []
        self._bm25: BM25 | None = None
        self._vecs: list[list[float]] | None = None

    def _ensure(self) -> None:
        if self._version == self.registry.version and self._bm25 is not None:
            return
        self._specs = self.registry.all()
        texts = [doc_text(t) for t in self._specs]
        self._bm25 = BM25([tokenize(t) for t in texts])
        self._vecs = None
        if self.embedder:
            try:
                self._vecs = self.embedder.embed(texts)
            except Exception as e:  # noqa: BLE001 - deterministic fallback to BM25
                log.warning("embeddings unavailable, BM25 only: %s", e)
        self._version = self.registry.version

    def search(self, query: str, k: int = 5, exclude: set[str] | None = None) -> list[ToolSpec]:
        self._ensure()
        exclude = exclude or set()
        bm = self._bm25.scores(tokenize(query)) if self._bm25 else []
        top = max(bm, default=0.0)
        # weak lexical matches are noise: keep only hits within 30% of the best score
        rankings = [[i for i in sorted(range(len(bm)), key=lambda i: -bm[i]) if bm[i] > 0 and bm[i] >= 0.3 * top]]
        if self._vecs and self.embedder:
            try:
                q = self.embedder.embed([query])[0]
                sims = [_cos(q, v) for v in self._vecs]
                rankings.append(sorted(range(len(sims)), key=lambda i: -sims[i])[: max(k * 3, 10)])
            except Exception as e:  # noqa: BLE001
                log.warning("query embedding failed, BM25 only: %s", e)
        # Reciprocal Rank Fusion
        fused: dict[int, float] = {}
        for ranking in rankings:
            for rank, i in enumerate(ranking):
                fused[i] = fused.get(i, 0.0) + 1.0 / (60 + rank)
        order = sorted(fused, key=lambda i: -fused[i])
        return [self._specs[i] for i in order if self._specs[i].name not in exclude][:k]
