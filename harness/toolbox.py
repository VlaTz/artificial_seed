"""Toolbox: what the model sees of the catalog, and how calls are executed.

Prompt-cache rules implemented here:
* the native `tools` list is frozen for the session (recomputed only at compaction, when the
  prefix is rebuilt anyway);
* schemas of catalog tools reach the model as text appended to the END of the conversation
  (prefetch block in the user message, search_tools results), so the prefix is never edited;
* the loaded set only grows between compactions; pruning happens in on_compaction().
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import jsonschema

from .config import Settings
from .metrics import Metrics
from .tokens import estimate_text
from .tools.base import ToolError, ToolSpec, params
from .tools.index import ToolIndex
from .tools.registry import Registry
from .tools.skills import SKILL_PREFIX

log = logging.getLogger(__name__)

SEARCH, CALL, SKILL, RECALL = "search_tools", "call_tool", "load_skill", "recall"
TRACE_TEXT_LIMIT = 20000  # tool result chars kept in the trace

META_TOOLS = {
    SEARCH: ToolSpec(SEARCH, "Search the tool & skill catalog by describing the capability you need "
                             "(e.g. 'query sqlite database', 'git commit'). Returns full schemas of matching tools; "
                             "call them with call_tool.",
                     params(["query"], query=("string", "What you need to do"),
                            k=("integer", "Max results", 6)), source="harness"),
    CALL: ToolSpec(CALL, "Call a catalog tool by exact name. `arguments` must match the tool's schema "
                         "(shown in <available_tools> blocks or returned by search_tools).",
                   {"type": "object", "properties": {
                       "name": {"type": "string", "description": "Exact tool name"},
                       "arguments": {"type": "object", "description": "Arguments object for the tool"}},
                    "required": ["name", "arguments"]}, source="harness"),
    SKILL: ToolSpec(SKILL, "Load a skill: step-by-step instructions for a kind of task (also loads the tools it needs).",
                    params(["name"], name=("string", "Skill name")), source="harness"),
    RECALL: ToolSpec(RECALL, "Search the earlier part of this session that was compacted away (exact tool outputs, "
                             "file contents, errors, decisions). Use it when the progress summary lacks a detail.",
                     params(["query"], query=("string", "Names, paths, error text or facts to look for"),
                            k=("integer", "Max hits", 5)), source="harness"),
}


class ArgumentsError(Exception):
    pass


def parse_arguments(raw) -> dict:
    """Parse tool-call arguments; silently repair common, unambiguous formatting slips."""
    if isinstance(raw, dict):
        return raw
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    text = raw.strip()
    try:
        val = json.loads(text)
    except json.JSONDecodeError as first:
        candidate = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)      # markdown fences
        candidate = re.sub(r",\s*([}\]])", r"\1", candidate)            # trailing commas
        try:
            val = json.loads(candidate)
        except json.JSONDecodeError:
            try:
                val = ast.literal_eval(candidate)                       # single quotes / Python literals
            except Exception:  # noqa: BLE001
                raise ArgumentsError(f"arguments are not valid JSON ({first.msg} at char {first.pos})") from None
    if isinstance(val, str):  # double-encoded JSON
        try:
            val = json.loads(val)
        except json.JSONDecodeError:
            pass
    if not isinstance(val, dict):
        raise ArgumentsError("arguments must be a JSON object")
    return val


def coerce(args: dict, schema: dict) -> dict:
    """Fix unambiguous type slips ("10" -> 10, "true" -> True) for top-level properties."""
    props = schema.get("properties", {}) or {}
    out = dict(args)
    for k, v in args.items():
        typ = (props.get(k) or {}).get("type")
        if not isinstance(v, str):
            continue
        try:
            if typ == "integer" and re.fullmatch(r"-?\d+", v.strip()):
                out[k] = int(v)
            elif typ == "number" and re.fullmatch(r"-?\d+(\.\d+)?", v.strip()):
                out[k] = float(v)
            elif typ == "boolean" and v.strip().lower() in ("true", "false"):
                out[k] = v.strip().lower() == "true"
            elif typ in ("object", "array") and v.strip()[:1] in "{[":
                out[k] = json.loads(v)
        except (ValueError, json.JSONDecodeError):
            pass
    return out


@dataclass
class ToolResult:
    text: str
    ok: bool
    tool: str
    stop: bool = False


class Toolbox:
    def __init__(self, registry: Registry, index: ToolIndex, settings: Settings, workdir: Path, metrics: Metrics):
        self.registry, self.index, self.s, self.metrics = registry, index, settings, metrics
        self.dynamic = settings.tool_mode == "dynamic"
        self.output_dir = Path(workdir) / ".harness" / "outputs"
        self.loaded: dict[str, int] = {}      # catalog tool/skill name -> step its schema/body was shown
        self.last_used: dict[str, int] = {}
        self._native: list[dict] = []
        self._native_names: set[str] = set()
        self._seen: set[str] = set()
        self._history: deque = deque(maxlen=8)
        self.step = 0
        self.archive = None                    # MemoryArchive, set by the agent when compaction is on
        self.last_kept: list[str] = []
        self.last_evicted: list[str] = []

    # ------------------------------------------------------------------ exposure
    def freeze(self) -> list[dict]:
        """Compute the native `tools` list. Called at session start and at compaction only."""
        if self.dynamic:
            specs = [t for n in self.s.pinned if (t := self.registry.get(n))]
            specs += [META_TOOLS[SEARCH], META_TOOLS[CALL]]
            if self.registry.all("skill"):
                specs.append(META_TOOLS[SKILL])
        else:
            specs = self.registry.all("tool")
        if self.s.compaction:
            specs = specs + [META_TOOLS[RECALL]]
        self._native = [t.openai_schema() for t in specs]
        self._native_names = {t.name for t in specs}
        self._seen = {t.name for t in self.registry.all()}
        return self._native

    @property
    def native_tools(self) -> list[dict]:
        return self._native

    def system_section(self) -> str:
        skills = self.registry.all("skill")
        memory = ("## Memory\nLong sessions are compacted: old turns are replaced by a progress summary. "
                  "`recall(query)` searches the exact compacted messages.") if self.s.compaction else ""
        if not self.dynamic:
            parts = ["## Skills (reference instructions)"] if skills else []
            parts += [f"### {s.name[len(SKILL_PREFIX):]}\n{s.handler()}" for s in skills]
            return "\n\n".join(parts + ([memory] if memory else []))
        lines = [
            "## Tools",
            "Core tools are available natively. Many more live in a catalog and are loaded on demand:",
            "- search_tools(query): describe what you need; returns full schemas of matching tools.",
            "- call_tool(name, arguments): call any catalog tool by exact name with arguments per its schema.",
        ]
        if skills:
            lines.append("- load_skill(name): load instructions for a kind of task (and the tools it needs).")
        lines += [
            "Schemas shown in <available_tools> blocks stay valid for the whole session. If you need a capability "
            "you do not see, search for it instead of improvising with bash.",
            "",
            "Catalog sources:",
            self.registry.sources_index(),
        ]
        if skills:
            lines += ["", "Skills:"] + [f"- {s.name[len(SKILL_PREFIX):]}: {s.summary}" for s in skills]
        if memory:
            lines += ["", memory]
        return "\n".join(lines)

    def _render(self, specs: list[ToolSpec], header: str) -> str:
        tools = [s for s in specs if s.kind == "tool"]
        skills = [s for s in specs if s.kind == "skill"]
        parts = [header]
        parts += [t.render() for t in tools]
        if skills:
            parts.append("Relevant skills (load with load_skill): " + "; ".join(
                f"{s.name[len(SKILL_PREFIX):]} — {s.summary}" for s in skills))
        return "<available_tools>\n" + "\n\n".join(parts) + "\n</available_tools>"

    def _mark_loaded(self, specs: list[ToolSpec], step: int) -> None:
        for t in specs:
            if t.kind == "tool" and t.name not in self.loaded:
                self.loaded[t.name] = step
                self.metrics.event("tool_loaded", step=step, tool=t.name)

    def prefetch(self, query: str, step: int = 0) -> str:
        """Pre-select tools for a user message (BM25/embeddings). Appended to that message."""
        if not self.dynamic or self.s.prefetch_k <= 0:
            return ""
        specs = self.index.search(query, self.s.prefetch_k, exclude=self._native_names | set(self.loaded))
        if not specs:
            return ""
        self._mark_loaded(specs, step)
        return self._render(specs, "Tools pre-selected for this request (call via call_tool):")

    # ------------------------------------------------------------------ meta tools
    def _search(self, query: str, k: int = 6) -> str:
        if not isinstance(query, str) or not query.strip():
            raise ToolError("query must be a non-empty description of the capability you need.")
        k = max(1, min(int(k or self.s.search_k), 12))
        found = self.index.search(query, k, exclude=self._native_names)
        if not found:
            return "No matching tools. Try other words, or use bash."
        new = [t for t in found if t.name not in self.loaded]
        old = [t.name for t in found if t.name in self.loaded]
        self._mark_loaded(new, self.step)
        text = self._render(new, f"Search results for {query!r}:") if new else ""
        if old:
            text += ("\n" if text else "") + "Already loaded earlier (schemas above in the conversation): " + ", ".join(old)
        return text

    def _load_skill(self, name: str) -> str:
        spec = self.registry.get(name if name.startswith(SKILL_PREFIX) else SKILL_PREFIX + name)
        if not spec:
            names = [s.name[len(SKILL_PREFIX):] for s in self.registry.all("skill")]
            raise ToolError(f"Unknown skill {name!r}. Available skills: {', '.join(names) or 'none'}.")
        self.loaded[spec.name] = self.step
        self.last_used[spec.name] = self.step
        body = spec.handler()
        need = [t for n in spec.requires if (t := self.registry.get(n))
                and n not in self._native_names and n not in self.loaded]
        self._mark_loaded(need, self.step)
        if need:
            body += "\n\n" + self._render(need, "Tools used by this skill (call via call_tool):")
        return body

    def _recall(self, query: str, k: int = 5) -> str:
        if not isinstance(query, str) or not query.strip():
            raise ToolError("query must describe what to look for (names, paths, error text...).")
        if self.archive is None or not self.archive.items:
            self.metrics.event("memory_access", step=self.step, source="recall", query=query, hits=[])
            return "Nothing has been compacted yet: the whole session is still in your context."
        hits = self.archive.search(query, max(1, min(int(k or 5), 10)))
        self.metrics.event("memory_access", step=self.step, source="recall", query=query,
                           hits=[{k_: h[k_] for k_ in ("compaction", "index", "role", "score")} |
                                 {"preview": h["snippet"][:300]} for h in hits])
        if not hits:
            return f"No compacted messages match {query!r}. Try other keywords."
        return self.archive.render(hits)

    # ------------------------------------------------------------------ execution
    def execute(self, name: str, raw_args, step: int, truncated_output: bool = False, call_id: str = "") -> ToolResult:
        self.step = step
        args: dict = {}
        target = name
        via = "native"
        t0 = time.monotonic()
        try:
            try:
                args = parse_arguments(raw_args)
            except ArgumentsError as e:
                hint = (" Your reply hit the output token limit, so the arguments were cut off: send smaller "
                        "pieces (e.g. write a file in several edits)." if truncated_output else
                        " Re-send the call with a valid JSON object.")
                raise ToolError(f"{e}.{hint}")
            if self.dynamic and name == SEARCH:
                text = self._search(args.get("query", ""), args.get("k", self.s.search_k))
            elif name == RECALL and self.s.compaction:
                text = self._recall(args.get("query", ""), args.get("k", 5))
            elif self.dynamic and name == CALL:
                via = "call_tool"
                target = args.get("name")
                inner = args.get("arguments", {})
                if not isinstance(target, str) or not target:
                    raise ToolError("call_tool needs `name` (string) and `arguments` (object).")
                if not isinstance(inner, dict):
                    try:
                        inner = parse_arguments(inner)
                    except ArgumentsError as e:
                        raise ToolError(f"`arguments` for {target}: {e}")
                if target in (SEARCH, CALL, SKILL):
                    raise ToolError(f"{target} is a native tool; call it directly, not via call_tool.")
                text = self._invoke(target, inner)
            elif self.dynamic and name == SKILL:
                text = self._load_skill(str(args.get("name", "")))
            elif name in self._native_names or self.registry.get(name):
                # A catalog tool called directly (models do this after seeing its schema as text):
                # the intent is unambiguous, so the harness reroutes instead of failing.
                if name not in self._native_names:
                    via = "rerouted"
                    self.metrics.event("rerouted_call", step=step, tool=name)
                text = self._invoke(name, args)
            else:
                raise ToolError(self._unknown(name))
            ok = True
        except ToolError as e:
            text, ok = f"Error: {e}", False
        except Exception as e:  # noqa: BLE001 - a crashing tool must not crash the agent
            log.exception("tool %s crashed", target)
            text, ok = f"Error: tool {target!r} failed internally: {type(e).__name__}: {e}", False
        text = self._truncate(text, str(target), step)
        stop, notice = self._loop_guard(str(target), args, text)
        if ".harness/outputs/" in json.dumps(args, ensure_ascii=False).replace("\\\\", "/"):
            self.metrics.event("memory_access", step=step, source="saved_output", tool=str(target), args=args)
        self.metrics.event("tool_call", step=step, call_id=call_id, tool=str(target), requested=name, via=via,
                           args=args, ok=ok, chars=len(text), duration=round(time.monotonic() - t0, 3),
                           text=text[:TRACE_TEXT_LIMIT] + notice)
        if not ok:
            self.metrics.event("tool_error", step=step, tool=str(target), error=text[:300])
        return ToolResult(text + notice, ok, str(target), stop)

    def _unknown(self, name: str) -> str:
        close = self.registry.suggest(name)
        hint = f" Did you mean: {', '.join(close)}?" if close else ""
        if self.dynamic:
            return f"Unknown tool {name!r}.{hint} Use search_tools to find tools, then call them via call_tool."
        return f"Unknown tool {name!r}.{hint}"

    def _invoke(self, name: str, args: dict) -> str:
        spec = self.registry.get(name)
        if spec is None:
            raise ToolError(self._unknown(name))
        if spec.kind == "skill":
            raise ToolError(f"{name!r} is a skill, not a tool: use load_skill.")
        args = coerce(args, spec.parameters)
        props = spec.parameters.get("properties", {}) or {}
        if spec.source == "builtin":
            extra = [k for k in args if k not in props]
            if extra:
                raise ToolError(f"Unknown argument(s) {extra} for {name}. Schema:\n{spec.render()}")
        errors = sorted(jsonschema.Draft202012Validator(spec.parameters).iter_errors(args), key=lambda e: list(e.path))
        if errors:
            msgs = "; ".join(f"{'/'.join(map(str, e.path)) or '(root)'}: {e.message}" for e in errors[:5])
            raise ToolError(f"Invalid arguments for {name}: {msgs}. Schema:\n{spec.render()}")
        self.last_used[name] = self.step
        if name not in self._native_names and name not in self.loaded:
            self.loaded[name] = self.step  # called without a prior search: fine, it is known now
        result = spec.handler(**args)
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)

    def _truncate(self, text: str, name: str, step: int) -> str:
        limit = self.s.tool_output_max_tokens * 4
        if len(text) <= limit or estimate_text(text) <= self.s.tool_output_max_tokens:
            return text
        self.output_dir.mkdir(parents=True, exist_ok=True)
        f = self.output_dir / f"step{step:03d}_{re.sub(r'[^A-Za-z0-9_-]', '_', name)}.txt"
        f.write_text(text, encoding="utf-8")
        head, tail = text[: int(limit * 0.6)], text[-int(limit * 0.3):]
        rel = f.relative_to(self.output_dir.parent.parent).as_posix()
        self.metrics.event("output_truncated", step=step, tool=name, chars=len(text))
        return (f"{head}\n\n[... {len(text) - len(head) - len(tail)} characters omitted. Full output saved to "
                f"{rel} — inspect it with grep or read_file(offset=...) instead of re-running ...]\n\n{tail}")

    def _loop_guard(self, name: str, args: dict, text: str) -> tuple[bool, str]:
        sig = hashlib.sha1(f"{name}|{json.dumps(args, sort_keys=True, default=str)}|{text}".encode()).hexdigest()
        self._history.append(sig)
        streak = 0
        for s in reversed(self._history):
            if s != sig:
                break
            streak += 1
        if streak >= 6:
            self.metrics.event("stuck", step=self.step, tool=name)
            return True, "\n[harness] Same call with the same result 6 times in a row: stopping the run."
        if streak >= 3:
            return False, (f"\n[harness] You made this exact call {streak} times with the same result. "
                           f"It will not change: try a different approach.")
        return False, ""

    # ------------------------------------------------------------------ catalog changes / compaction
    def poll_sources(self, step: int) -> str:
        """Pick up tools added/removed at runtime. Returns a notice to append at the END of the context."""
        self.registry.refresh()
        now = {t.name for t in self.registry.all()}
        added, removed = sorted(now - self._seen), sorted(self._seen - now)
        if not added and not removed:
            return ""
        self._seen = now
        self.metrics.event("catalog_changed", step=step, added=added, removed=removed)
        for n in removed:
            self.loaded.pop(n, None)
        if not self.dynamic:
            # Static exposure has no choice but to rewrite `tools` -> full prefix re-prefill.
            self.freeze()
        parts = ["[harness] Tool catalog changed."]
        if added:
            parts.append(f"New: {', '.join(added[:30])}" + (" ..." if len(added) > 30 else "") +
                         (". Use search_tools to get their schemas." if self.dynamic else "."))
        if removed:
            parts.append(f"No longer available: {', '.join(removed)}.")
        return " ".join(parts)

    def on_compaction(self, step: int) -> str:
        """Prune the loaded set to recently used items and return their schemas/bodies for re-injection."""
        horizon = step - self.s.keep_tools_steps
        keep = [n for n, t in self.loaded.items() if max(t, self.last_used.get(n, -1)) >= horizon and self.registry.get(n)]
        dropped = [n for n in self.loaded if n not in keep]
        self.loaded = {n: step for n in keep}
        self.last_kept, self.last_evicted = keep, dropped
        if dropped:
            self.metrics.event("tools_evicted", step=step, tools=dropped)
        self.freeze()
        specs = [self.registry.get(n) for n in keep]
        tools = [s for s in specs if s.kind == "tool"]
        skills = [s for s in specs if s.kind == "skill"]
        parts = []
        if tools:
            parts.append(self._render(tools, "Catalog tools loaded earlier (call via call_tool):"))
        for s in skills:
            parts.append(f"<skill name=\"{s.name[len(SKILL_PREFIX):]}\">\n{s.handler()}\n</skill>")
        return "\n\n".join(parts)
