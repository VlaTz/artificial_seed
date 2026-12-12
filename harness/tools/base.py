"""Core tool abstractions shared by all providers (builtin, skills, MCP)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol


class ToolError(Exception):
    """An error the model caused and can fix (bad path, bad args, failing command...).
    Its message is returned to the model verbatim, so it must be short and actionable."""


@dataclass
class ToolSpec:
    name: str                                   # globally unique, [A-Za-z0-9_-] (valid OpenAI function name)
    description: str
    parameters: dict = field(default_factory=lambda: {"type": "object", "properties": {}})
    handler: Callable[..., str] | None = None   # called as handler(**arguments)
    source: str = "builtin"
    kind: str = "tool"                          # "tool" | "skill"
    tags: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()              # skills: tools to load together with the skill

    @property
    def summary(self) -> str:
        return self.description.strip().splitlines()[0] if self.description.strip() else ""

    def openai_schema(self) -> dict:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description, "parameters": self.parameters}}

    def render(self) -> str:
        """Compact text form of the schema, used when a tool is exposed via call_tool."""
        props = self.parameters.get("properties", {}) or {}
        required = set(self.parameters.get("required", []) or [])
        simple = all(isinstance(p, dict) and p.get("type") in ("string", "integer", "number", "boolean")
                     and "enum" not in p for p in props.values())
        lines = [f"## {self.name}", self.description.strip()]
        if not props:
            lines.append("arguments: {}")
        elif simple:
            lines.append("arguments:")
            for k, p in props.items():
                req = "required" if k in required else "optional"
                default = f", default={json.dumps(p['default'])}" if "default" in p else ""
                desc = f" — {p['description']}" if p.get("description") else ""
                lines.append(f"  {k}: {p.get('type')} ({req}{default}){desc}")
        else:
            lines.append("arguments JSON schema: " + json.dumps(self.parameters, ensure_ascii=False,
                                                                 separators=(",", ":")))
        return "\n".join(lines)


class Provider(Protocol):
    """A source of tools. New providers can be attached to a running agent at any time."""
    name: str

    def list_tools(self) -> list[ToolSpec]: ...

    def poll_changed(self) -> bool:
        """True if the tool list changed since the last list_tools() (hot reload, MCP list_changed)."""
        ...

    def close(self) -> None: ...


def params(required: list[str] | None = None, **props: Any) -> dict:
    """Build a JSON schema: params(["path"], path=("string", "File path"), limit=("integer", "Max lines", 200))."""
    properties = {}
    for name, spec in props.items():
        typ, desc, *rest = spec
        p: dict = {"type": typ, "description": desc}
        if rest:
            p["default"] = rest[0]
        properties[name] = p
    schema: dict = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


class StaticProvider:
    """Provider over a fixed list of ToolSpecs (builtins, tests)."""

    def __init__(self, name: str, tools: list[ToolSpec]):
        self.name = name
        self._tools = tools

    def list_tools(self) -> list[ToolSpec]:
        return list(self._tools)

    def poll_changed(self) -> bool:
        return False

    def close(self) -> None:
        pass
