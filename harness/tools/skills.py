"""Skills: folders with SKILL.md (frontmatter + markdown instructions), hot-reloaded on change.

A skill is knowledge, not code: the model reads it via load_skill and acts with ordinary tools.
`tools:` in the frontmatter lists tools whose schemas are loaded together with the skill.
"""
from __future__ import annotations

from pathlib import Path

from .base import ToolSpec

SKILL_PREFIX = "skill:"


def parse_skill(path: Path) -> ToolSpec | None:
    text = path.read_text(encoding="utf-8")
    meta: dict[str, str] = {}
    body = text
    if text.startswith("---"):
        _, fm, body = text.split("---", 2)
        for line in fm.strip().splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
    name = meta.get("name") or path.parent.name
    requires = tuple(t.strip() for t in meta.get("tools", "").strip("[]").split(",") if t.strip())
    content = body.strip()
    return ToolSpec(
        name=SKILL_PREFIX + name,
        description=meta.get("description", content.splitlines()[0] if content else name),
        parameters={"type": "object", "properties": {}},
        handler=lambda: content,
        source="skills",
        kind="skill",
        tags=tuple(t.strip() for t in meta.get("tags", "").strip("[]").split(",") if t.strip()),
        requires=requires,
    )


class SkillsProvider:
    def __init__(self, root: str | Path, name: str = "skills"):
        self.name = name
        self.root = Path(root)
        self._sig = None
        self._specs: list[ToolSpec] = []

    def _signature(self):
        if not self.root.is_dir():
            return ()
        return tuple(sorted((str(p), p.stat().st_mtime_ns) for p in self.root.glob("*/SKILL.md")))

    def list_tools(self) -> list[ToolSpec]:
        sig = self._signature()
        if sig != self._sig:
            self._specs = [s for p in sorted(self.root.glob("*/SKILL.md")) if (s := parse_skill(p))] \
                if self.root.is_dir() else []
            self._sig = sig
        return list(self._specs)

    def poll_changed(self) -> bool:
        return self._signature() != self._sig

    def close(self) -> None:
        pass
