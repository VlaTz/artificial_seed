"""Agent loop with dynamic tool exposure, prompt-cache-aware context compaction and a live trace.

`Agent.send(text)` runs one user turn and keeps the conversation, so the same agent can be chatted with
(UI sessions); `Agent.run(task)` is the one-shot form used by the CLI and the benchmark.
"""
from __future__ import annotations

import json
import logging
import platform
import re
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .compaction import Compactor
from .config import Settings
from .llm import ContextOverflowError, LLMClient, LLMError
from .state import AgentState
from .memory import MemoryArchive
from .metrics import Metrics
from .tokens import estimate_messages, estimate_tools
from .toolbox import Toolbox
from .tools.base import Provider
from .tools.builtin import Workspace, builtin_provider
from .tools.index import Embedder, ToolIndex
from .tools.mcp_provider import load_mcp_config
from .tools.registry import Registry
from .tools.skills import SkillsProvider

log = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent

SYSTEM_TEMPLATE = """You are an autonomous coding agent working in a local workspace.
Workspace root: {workdir}
OS: {os}. The `bash` tool runs: {shell}.

How to work:
1. Make a short plan, then execute it step by step with tools. Prefer specialised tools (read_file, edit_file, \
grep, run_tests, git_*, sqlite_* ...) over raw shell commands when they exist.
2. Verify your work (run tests, re-read changed code) before finishing.
3. Tool errors are feedback: read them, fix the call and continue. Never repeat an identical failing call.
4. Do not ask the user questions unless the task is impossible without an answer; make reasonable decisions yourself.
5. When the task is complete, reply with a final message WITHOUT tool calls summarizing what you did.
6. Language: think, plan and work in English (reasoning, tool arguments, search_tools queries, code, comments, \
commit messages, files you write). Only the text addressed to the user - questions and final replies - is written \
in the language the user writes in.

{tools_section}"""


@dataclass
class RunResult:
    status: str  # done | max_steps | stuck | token_budget | context_overflow | llm_error | empty_reply | stopped
    final: str
    steps: int
    metrics: dict = field(default_factory=dict)


class Agent:
    def __init__(self, settings: Settings, *, llm: LLMClient | None = None, registry: Registry | None = None,
                 metrics: Metrics | None = None, printer=print):
        self.s = settings
        self.workdir = Path(settings.workdir).resolve()
        self.metrics = metrics or Metrics()
        self.llm = llm or LLMClient(settings)
        self.print = printer if settings.verbose else (lambda *a, **k: None)
        self.sandbox = None
        if settings.sandbox == "docker":  # fail now (no Docker...) rather than on the model's first command
            from .sandbox import DockerSandbox
            self.sandbox = DockerSandbox(self.workdir, image=settings.sandbox_image, network=settings.sandbox_network,
                                         memory=settings.sandbox_memory, cpus=settings.sandbox_cpus)
            self.sandbox.start()
        self.registry = registry or self._default_registry()
        embedder = Embedder(settings.embed_base_url, settings.embed_model, settings.embed_api_key) \
            if settings.embed_base_url and settings.embed_model else None
        self.index = ToolIndex(self.registry, embedder)
        self.toolbox = Toolbox(self.registry, self.index, settings, self.workdir, self.metrics)
        self.archive = MemoryArchive(self.metrics.run_dir / "archive" if self.metrics.run_dir else None) \
            if settings.compaction else None
        self.toolbox.archive = self.archive
        self.compactor = Compactor(self.llm, settings, self.metrics)
        self.state = AgentState()
        self._compact_floor = 0   # after an ineffective compaction: do not compact again before this size
        self.messages: list[dict] = []
        self.task = ""
        self.step = 0
        self.busy = False
        self._stop = threading.Event()
        self._counted: tuple[int, int] | None = None  # (prompt_tokens, n_messages) from the last response
        self._sent = 0                                 # len(messages) of the last request

    # ------------------------------------------------------------------ setup
    def _default_registry(self) -> Registry:
        reg = Registry()
        ws = Workspace(self.workdir, self.s.shell, self.s.command_timeout, sandbox=self.sandbox)
        reg.add_provider(builtin_provider(ws))
        reg.add_provider(SkillsProvider(self.s.skills_dir or REPO_ROOT / "skills"))
        if self.s.mcp_config:
            for p in load_mcp_config(self.s.mcp_config):
                if self._start(p):
                    reg.add_provider(p)
        return reg

    def _start(self, provider: Provider) -> bool:
        """A source that fails to start is skipped (logged), never fatal for the run."""
        try:
            if hasattr(provider, "start"):
                provider.start()
            return True
        except Exception as e:  # noqa: BLE001
            self.metrics.event("source_failed", source=provider.name, error=str(e)[:300])
            self.print(f"[warn] tool source {provider.name!r} unavailable: {e}")
            return False

    def connect(self, provider: Provider) -> bool:
        """Attach a tool source at runtime. The model learns about it via a notice at the end of the
        context on the next step; the cached prefix (system prompt, tools) is not touched."""
        if not self._start(provider):
            return False
        self.registry.add_provider(provider)
        return True

    def system_prompt(self) -> str:
        if self.sandbox is not None:
            net = "no network access" if self.s.sandbox_network == "none" else f"network: {self.s.sandbox_network}"
            return SYSTEM_TEMPLATE.format(workdir="/workspace", os=f"Linux (isolated Docker sandbox, {net})",
                                          shell="bash inside the sandbox; python, pytest and git are installed",
                                          tools_section=self.toolbox.system_section()).strip()
        ws_shell = Workspace(self.workdir, self.s.shell).bash or "cmd.exe (no bash found)"
        return SYSTEM_TEMPLATE.format(workdir=self.workdir, os=platform.system(), shell=ws_shell,
                                      tools_section=self.toolbox.system_section()).strip()

    def stop(self) -> None:
        """Ask the running turn to stop before its next LLM call."""
        self._stop.set()

    def close(self) -> None:
        self.registry.close()
        if self.sandbox is not None:
            self.sandbox.close()

    # ------------------------------------------------------------------ helpers
    def _estimate(self, tools: list[dict]) -> int:
        if self._counted and self._counted[0] > 0:
            prompt, n = self._counted
            return prompt + int(estimate_messages(self.messages[n:]) * self.compactor.calibration)
        return self.compactor.estimate(self.messages, tools)

    def _append_user(self, text: str) -> None:
        """Append text at the END of the context. Messages already sent to the server are never edited
        (that would break the cached prefix): text is merged into a not-yet-sent tool/user message,
        otherwise it becomes a new user message."""
        last = self.messages[-1]
        if len(self.messages) > self._sent and last["role"] in ("tool", "user"):
            last["content"] = f"{last['content']}\n\n{text}"
        else:
            self.messages.append({"role": "user", "content": text})

    def _notice(self, text: str, step: int) -> None:
        self._append_user(text)
        self.metrics.event("notice", step=step, text=text)

    def _compact(self, step: int, reason: str, aggressive: bool = False) -> None:
        self.print(f"[compaction] step {step}: {reason}")
        old_tools = self.toolbox.native_tools  # the summary request must reuse the cached prefix as-is
        est = self._estimate(old_tools)
        self.metrics.event("compaction_start", step=step, reason=reason, tokens_est=est,
                           threshold=self.s.compact_threshold, window=self.s.context_window, aggressive=aggressive)
        tools_block = self.toolbox.on_compaction(step)
        self.messages = self.compactor.compact(
            self.messages, old_tools, system_prompt=self.system_prompt(), task=self.task, tools_block=tools_block,
            step=step, reason=reason, aggressive=aggressive, archive=self.archive, state=self.state,
            info={"tools_reinjected": self.toolbox.last_kept, "tools_evicted": self.toolbox.last_evicted})
        self._counted = None
        after = self._estimate(self.toolbox.native_tools)
        # A compaction that could not get below the threshold (the window is too small for the fixed part: system,
        # task, tool schemas) must not repeat on every step - each one rebuilds the prefix and may cost an LLM call.
        # Until the context fits again, compact only when the next request would not fit at all.
        hard_limit, margin = self.s.context_window - self.s.max_tokens, max(500, self.s.compact_threshold // 10)
        self._compact_floor = max(after + margin, hard_limit) if after > self.s.compact_threshold - margin else 0
        if self._compact_floor:
            self.metrics.event("compaction_deferred", step=step, tokens_after=after, threshold=self.s.compact_threshold,
                               next_at=self._compact_floor, window=self.s.context_window)

    @staticmethod
    def _normalize_calls(tool_calls: list[dict], step: int) -> list[dict]:
        out = []
        for i, tc in enumerate(tool_calls):
            fn = tc.get("function") or {}
            args = fn.get("arguments", "")
            out.append({"id": tc.get("id") or f"call_{step}_{i}", "type": "function",
                        "function": {"name": fn.get("name", ""),
                                     "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)}})
        return out

    def _init_session(self) -> None:
        tools = self.toolbox.freeze()
        system = self.system_prompt()
        self.messages = [{"role": "system", "content": system}]
        cfg = {k: v for k, v in asdict(self.s).items() if "key" not in k}
        self.metrics.event("run_start", task=self.task, settings=cfg, system_prompt=system,
                           native_tools=[t["function"]["name"] for t in tools],
                           catalog=[{"name": t.name, "source": t.source, "kind": t.kind} for t in self.registry.all()],
                           threshold=self.s.compact_threshold, window=self.s.context_window)

    # ------------------------------------------------------------------ public API
    def run(self, task: str) -> RunResult:
        return self.send(task)

    def send(self, text: str) -> RunResult:
        """Run one user turn (the first one starts the session)."""
        if self.busy:
            raise RuntimeError("agent is busy with another turn")
        first = not self.messages
        if first:
            self.task = text
            self._init_session()
        self.state.user(text, first)
        self.metrics.event("user_message", step=self.step, text=text)
        pre = self.toolbox.prefetch(text, step=self.step)
        if pre:
            self.metrics.event("prefetch", step=self.step, text=pre, tools=re.findall(r"^## (\S+)", pre, re.M))
        self._append_user(text + ("\n\n" + pre if pre else ""))
        return self._loop()

    # ------------------------------------------------------------------ main loop
    def _loop(self) -> RunResult:
        s = self.s
        self.busy = True
        self._stop.clear()
        tools = self.toolbox.native_tools
        status, final, first_step = "max_steps", "", self.step
        empty_replies, overflow_retried = 0, False
        try:
            while self.step - first_step < s.max_steps:
                if self._stop.is_set():
                    status = "stopped"
                    break
                self.step += 1
                step = self.step
                notice = self.toolbox.poll_sources(step)
                if notice:
                    self._notice(notice, step)
                    tools = self.toolbox.native_tools
                if s.compaction and self._estimate(tools) > max(s.compact_threshold, self._compact_floor):
                    self._compact(step, "threshold")
                    tools = self.toolbox.native_tools
                stable, reusable = self.metrics.prefix.check(self.messages, tools)
                self._sent = len(self.messages)
                self.metrics.event("llm_request", step=step, n_messages=len(self.messages),
                                   tokens_est=self._estimate(tools), prefix_stable=stable)
                raw_est = estimate_messages(self.messages) + estimate_tools(tools)
                try:
                    resp = self.llm.chat(self.messages, tools)
                except ContextOverflowError as e:
                    self.metrics.event("context_overflow", step=step, error=str(e)[:300])
                    if s.compaction and not overflow_retried:
                        overflow_retried = True
                        self._compact(step, "overflow", aggressive=True)
                        tools = self.toolbox.native_tools
                        continue
                    status, final = "context_overflow", str(e)
                    break
                except LLMError as e:
                    self.metrics.event("llm_error", step=step, error=str(e)[:500])
                    status, final = "llm_error", str(e)
                    break
                overflow_retried = False
                self.metrics.record_call(step, resp.usage, resp.latency, prefix_stable=stable,
                                         reusable_prefix_est=reusable, n_messages=len(self.messages))
                self.compactor.calibrate(resp.usage.prompt_tokens, raw_est)
                calls = self._normalize_calls(resp.tool_calls, step)
                self.metrics.event("assistant", step=step, content=resp.content, tool_calls=calls,
                                   finish_reason=resp.finish_reason)
                self.print(f"\n--- step {step} | prompt={resp.usage.prompt_tokens} cached={resp.usage.cached_tokens} "
                           f"completion={resp.usage.completion_tokens}" + ("" if stable else " | prefix rebuilt"))
                if resp.content:
                    self.print(f"assistant: {resp.content[:1500]}")

                if not calls:
                    if not resp.content:
                        empty_replies += 1
                        if empty_replies > 2:
                            status = "empty_reply"
                            break
                        self._notice("[harness] Your reply was empty. Continue the task with tool calls, "
                                     "or give the final answer.", step)
                        continue
                    self.messages.append({"role": "assistant", "content": resp.content})
                    self._counted = (resp.usage.prompt_tokens, len(self.messages) - 1)
                    if resp.finish_reason == "length":
                        self._notice("[harness] Your message was cut off by the output limit. Continue.", step)
                        continue
                    status, final = "done", resp.content
                    break

                self.messages.append({"role": "assistant", "content": resp.content or None, "tool_calls": calls})
                self._counted = (resp.usage.prompt_tokens, len(self.messages) - 1)
                stop = False
                for tc in calls:
                    fn = tc["function"]
                    self.print(f"tool: {fn['name']}({fn['arguments'][:300]})")
                    self.metrics.event("tool_start", step=step, call_id=tc["id"], tool=fn["name"])
                    res = self.toolbox.execute(fn["name"], fn["arguments"], step,
                                               truncated_output=resp.finish_reason == "length", call_id=tc["id"])
                    self.state.observe(step, fn["name"], fn["arguments"], res.text, res.ok)
                    self.print(f"  -> {res.text[:400]}{'...' if len(res.text) > 400 else ''}")
                    self.messages.append({"role": "tool", "tool_call_id": tc["id"], "content": res.text})
                    stop |= res.stop
                if stop:
                    status = "stuck"
                    break
                used = sum(c["prompt_tokens"] + c["completion_tokens"] for c in self.metrics.calls)
                if used > s.max_total_tokens:
                    status = "token_budget"
                    break
        except Exception as e:  # noqa: BLE001 - never lose the trace of a crashed turn
            log.exception("agent turn crashed")
            status, final = "error", f"{type(e).__name__}: {e}"
            self.metrics.event("error", step=self.step, error=final)
        finally:
            self.busy = False
        result = RunResult(status, final, self.step - first_step, self.metrics.summary())
        self.metrics.event("turn_end", step=self.step, status=status, final=final, steps=result.steps,
                           metrics=result.metrics)
        self.metrics.save(self.messages, {"status": status, "steps": self.step, "tool_mode": s.tool_mode,
                                          "compaction": s.compaction, "context_window": s.context_window})
        self.print(f"\n=== {status} after {result.steps} steps | {json.dumps(result.metrics)}")
        return result
