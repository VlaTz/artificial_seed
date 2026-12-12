"""Registry: merges tools from all providers into one catalog and tracks changes."""
from __future__ import annotations

import difflib
import logging
from dataclasses import dataclass, field

from .base import Provider, ToolSpec

log = logging.getLogger(__name__)


@dataclass
class CatalogDiff:
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.added or self.removed)


class Registry:
    def __init__(self):
        self.providers: dict[str, Provider] = {}
        self._tools: dict[str, ToolSpec] = {}
        self.version = 0  # bumped on every catalog change; the search index rebuilds lazily

    # ---- providers ----
    def add_provider(self, provider: Provider) -> CatalogDiff:
        self.providers[provider.name] = provider
        return self._rebuild()

    def remove_provider(self, name: str) -> CatalogDiff:
        p = self.providers.pop(name, None)
        if p:
            try:
                p.close()
            except Exception:  # noqa: BLE001 - closing must never break the agent
                log.exception("closing provider %s", name)
        return self._rebuild()

    def refresh(self) -> CatalogDiff:
        """Poll providers for changes (cheap); rebuild only if something changed."""
        changed = False
        for p in list(self.providers.values()):
            try:
                changed |= bool(p.poll_changed())
            except Exception:  # noqa: BLE001
                log.exception("polling provider %s", p.name)
        return self._rebuild() if changed else CatalogDiff()

    def close(self) -> None:
        for name in list(self.providers):
            self.remove_provider(name)

    def _rebuild(self) -> CatalogDiff:
        new: dict[str, ToolSpec] = {}
        for p in self.providers.values():
            try:
                specs = p.list_tools()
            except Exception:  # noqa: BLE001 - a broken source must not take the agent down
                log.exception("listing tools of %s", p.name)
                specs = [t for t in self._tools.values() if t.source == p.name]
            for t in specs:
                if t.name in new:
                    log.warning("duplicate tool name %s from %s ignored", t.name, p.name)
                    continue
                new[t.name] = t
        diff = CatalogDiff(added=sorted(set(new) - set(self._tools)), removed=sorted(set(self._tools) - set(new)))
        self._tools = new
        if diff:
            self.version += 1
        return diff

    # ---- lookup ----
    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def all(self, kind: str | None = None) -> list[ToolSpec]:
        return [t for t in self._tools.values() if kind is None or t.kind == kind]

    def suggest(self, name: str, n: int = 3) -> list[str]:
        return difflib.get_close_matches(name, list(self._tools), n=n, cutoff=0.5)

    def sources_index(self) -> str:
        """One line per source: what exists, without per-tool schemas (goes into the system prompt)."""
        lines = []
        for pname in self.providers:
            tools = [t for t in self._tools.values() if t.source == pname]
            if not tools:
                continue
            kinds = "skills" if all(t.kind == "skill" for t in tools) else "tools"
            names = ", ".join(t.name for t in tools[:12]) + (", ..." if len(tools) > 12 else "")
            lines.append(f"- {pname} ({len(tools)} {kinds}): {names}")
        return "\n".join(lines)
