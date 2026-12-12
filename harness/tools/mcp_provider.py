"""MCP provider: exposes tools of an MCP server (stdio transport) through the registry.

The MCP SDK is async; the agent loop is sync. Each provider owns a background thread with its
own event loop that keeps the session open; calls are marshalled with run_coroutine_threadsafe.
`notifications/tools/list_changed` from the server marks the catalog dirty -> registry.refresh()
re-lists tools on the next step.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import threading
from pathlib import Path

from .base import ToolError, ToolSpec

log = logging.getLogger(__name__)


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


class MCPProvider:
    def __init__(self, name: str, command: str, args: list[str] | None = None, env: dict | None = None,
                 cwd: str | None = None, call_timeout: float = 120, start_timeout: float = 30):
        self.name = _safe(name)
        self.command, self.args, self.env, self.cwd = command, list(args or []), env, cwd
        self.call_timeout, self.start_timeout = call_timeout, start_timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._session = None
        self._stop: asyncio.Event | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._changed = False
        self._specs: list[ToolSpec] = []

    # ---- lifecycle ----
    def start(self) -> "MCPProvider":
        self._thread = threading.Thread(target=self._run, name=f"mcp-{self.name}", daemon=True)
        self._thread.start()
        if not self._ready.wait(self.start_timeout):
            raise RuntimeError(f"MCP server {self.name} did not start within {self.start_timeout}s")
        if self._error:
            raise RuntimeError(f"MCP server {self.name} failed to start: {self._error}") from self._error
        return self

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        try:
            self._loop.run_until_complete(self._main())
        except BaseException as e:  # noqa: BLE001
            self._error = e
            self._ready.set()
        finally:
            self._loop.close()

    async def _main(self) -> None:
        from mcp import ClientSession, StdioServerParameters, stdio_client

        params = StdioServerParameters(command=self.command, args=self.args, env=self.env, cwd=self.cwd)
        self._stop = asyncio.Event()
        errlog = open(os.devnull, "w", encoding="utf-8")  # server tracebacks are not model input
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write, message_handler=self._on_message) as session:
                await session.initialize()
                self._session = session
                await self._refresh_specs()
                self._ready.set()
                await self._stop.wait()

    async def _on_message(self, message) -> None:
        if isinstance(message, Exception):
            log.warning("MCP %s transport error: %s", self.name, message)
            return
        root = getattr(message, "root", message)
        if getattr(root, "method", "") == "notifications/tools/list_changed":
            self._changed = True

    async def _refresh_specs(self) -> None:
        result = await self._session.list_tools()
        specs = []
        for t in result.tools:
            schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {"type": "object"}
            schema = schema if isinstance(schema, dict) else json.loads(json.dumps(schema, default=str))
            schema.setdefault("properties", {})
            specs.append(ToolSpec(
                name=f"{self.name}__{_safe(t.name)}",
                description=(t.description or t.name).strip(),
                parameters=schema,
                handler=self._make_handler(t.name),
                source=self.name,
                tags=("mcp", self.name),
            ))
        self._specs = specs

    def _submit(self, coro, timeout: float):
        if not self._loop or not self._session:
            raise ToolError(f"MCP server '{self.name}' is not connected.")
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    def _make_handler(self, tool_name: str):
        def handler(**arguments) -> str:
            try:
                result = self._submit(self._session.call_tool(tool_name, arguments), self.call_timeout)
            except TimeoutError:
                raise ToolError(f"MCP tool {tool_name} timed out after {self.call_timeout}s")
            except ToolError:
                raise
            except Exception as e:  # protocol-level MCPError etc.: message is meant for the caller
                raise ToolError(f"MCP server '{self.name}' rejected the call: {e}") from e
            parts = []
            for block in getattr(result, "content", None) or []:
                text = getattr(block, "text", None)
                parts.append(text if text is not None else f"[{getattr(block, 'type', 'content')} block]")
            if not parts and getattr(result, "structured_content", None) is not None:
                parts.append(json.dumps(result.structured_content, ensure_ascii=False))
            text = "\n".join(parts) or "(empty result)"
            if getattr(result, "is_error", False) or getattr(result, "isError", False):
                raise ToolError(text)
            return text
        return handler

    # ---- Provider protocol ----
    def list_tools(self) -> list[ToolSpec]:
        return list(self._specs)

    def poll_changed(self) -> bool:
        if not self._changed:
            return False
        self._changed = False
        self._submit(self._refresh_specs(), 30)
        return True

    def close(self) -> None:
        if self._loop and self._stop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._thread:
            self._thread.join(timeout=10)


def load_mcp_config(path: str | Path) -> list[MCPProvider]:
    """{"servers": {"tracker": {"command": "python", "args": ["mcp_servers/tracker.py"], "env": {...}}}}
    "python" is replaced with the current interpreter so servers run in the same venv."""
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    out = []
    for name, s in (cfg.get("servers") or cfg.get("mcpServers") or {}).items():
        cmd = sys.executable if s.get("command") in ("python", "python3") else s["command"]
        out.append(MCPProvider(name, cmd, s.get("args"), s.get("env"), s.get("cwd")))
    return out
