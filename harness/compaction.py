"""Context compaction.

Design (prompt-cache aware):
* compaction is RARE and BIG: triggered at `compact_trigger` of the usable window, it shrinks the context to a
  target that leaves real room (`compact_target`), so the next compaction is many steps away. One prefix
  rebuild, then many append-only (cache-hitting) requests. A per-step sliding window would miss the cache every step.
* stages, cheapest first (`compaction_strategy`):
  1. observation masking (no LLM): old tool outputs become one-line placeholders and long arguments of old
     calls (file contents written) are elided; the assistant's own messages stay. Originals go to the archive
     (`recall`). Enough on its own most of the time: tool outputs are ~50-60% of an agent's context.
  2. if still above target: the oldest turns are dropped and replaced by the deterministic AgentState
     (files changed, tests, side effects, errors - recorded by the harness, no LLM) and, in `hybrid`, by a
     structured LLM summary. `masking` never calls the LLM; `summary` skips stage 1 (the old behaviour).
  3. if still above the threshold: mask everything but the last turn.
* the summary is produced as a continuation of the CURRENT request prefix (same messages, same
  tools + one instruction message), so the server prefills only the instruction - not the history.
* cuts happen on turn boundaries: an assistant message with tool_calls is never separated from
  its tool results.
* fallbacks are deterministic: condensed transcript (masked tool outputs) if the full history no
  longer fits, then a mechanical summary if the LLM is unavailable.
"""
from __future__ import annotations

import json
import logging

from .config import Settings
from .llm import ContextOverflowError, LLMClient, LLMError
from .metrics import Metrics
from .tokens import estimate_messages, estimate_text, estimate_tools

log = logging.getLogger(__name__)

SUMMARY_INSTRUCTIONS = """[harness] The context window is almost full. Do NOT call tools now. Write a handoff summary \
of all work so far; you will continue the task with ONLY this summary plus the last few messages.
Use exactly these sections:
## Task & requirements - every user requirement and constraint, with exact names/paths/values.
## Done so far - completed steps and their outcomes.
## Current state - files created/modified (paths + what changed), test status, what is in progress.
## Key facts - findings needed later: identifiers, paths, line numbers, IDs, numbers, command results.
## Failed attempts - what did not work and why, so it is not repeated.
## Next steps - the concrete remaining plan.
Write the summary in English and state which language the user writes in (replies to the user stay in it).
Be specific and dense."""

SUMMARY_MAX_TOKENS = 2000
MASK_MIN_TOKENS = 120        # smaller outputs are kept: a placeholder would save almost nothing
ARG_ELIDE_CHARS = 400        # longer string arguments of old calls are elided (write_file content etc.)
MASK_MARK = "[output elided by compaction"
NOTES_KEPT = 6
NEVER_MASK = {"search_tools", "load_skill"}  # their outputs are the schemas/instructions of loaded tools and skills


def _call_index(messages: list[dict]) -> dict[str, tuple[str, str]]:
    out = {}
    for m in messages:
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            out[tc.get("id", "")] = (fn.get("name", ""), str(fn.get("arguments", "")))
    return out


def mask_output(m: dict, call: tuple[str, str] | None) -> dict:
    content = m.get("content") or ""
    name, args = call or ("tool", "")
    lines = [l for l in content.splitlines() if l.strip()]
    head = lines[0][:160] if lines else ""
    tail = lines[-1][:160] if len(lines) > 1 else ""
    args_short = args if len(args) <= 160 else args[:160] + "…"
    text = (f"{MASK_MARK}: {name}({args_short}) returned {estimate_text(content)} tokens / {len(lines)} lines. "
            f"First line: {head!r}" + (f"; last line: {tail!r}" if tail else "") +
            ". Use `recall` with keywords from it to see the full output, or re-run the tool if the data may have changed.]")
    return {**m, "content": text}


def elide_args(m: dict) -> tuple[dict, int]:
    """Shorten long string arguments of an old assistant message; the JSON stays valid."""
    n, calls = 0, []
    for tc in m.get("tool_calls") or []:
        fn = dict(tc.get("function") or {})
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except (TypeError, ValueError):
            args = None
        if isinstance(args, dict):
            changed = False
            for k, v in args.items():
                if isinstance(v, str) and len(v) > ARG_ELIDE_CHARS:
                    args[k] = f"<{len(v)} chars elided by compaction; the result is on disk / in the archive>"
                    changed = True
            if changed:
                fn["arguments"] = json.dumps(args, ensure_ascii=False)
                n += 1
        calls.append({**tc, "function": fn})
    return ({**m, "tool_calls": calls} if n else m), n


def turn_groups(messages: list[dict], start: int) -> list[tuple[int, int]]:
    """[start, end) ranges; a group = user msg | assistant msg + its tool results."""
    groups: list[list[int]] = []
    for i in range(start, len(messages)):
        if messages[i]["role"] == "tool" and groups:
            groups[-1][1] = i + 1
        else:
            groups.append([i, i + 1])
    return [(a, b) for a, b in groups]


def render_transcript(messages: list[dict], max_tool_chars: int = 400, max_text_chars: int = 1500) -> str:
    out = []
    for m in messages:
        role, content = m["role"], m.get("content") or ""
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        if role == "tool":
            c = content if len(content) <= max_tool_chars else content[:max_tool_chars] + f" ...[{len(content)} chars]"
            out.append(f"RESULT: {c}")
            continue
        if content:
            c = content if len(content) <= max_text_chars else content[:max_text_chars] + " ...[cut]"
            out.append(f"{role.upper()}: {c}")
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            out.append(f"CALL {fn.get('name')}({str(fn.get('arguments', ''))[:300]})")
    return "\n".join(out)


def mechanical_summary(messages: list[dict]) -> str:
    calls, last_text = [], ""
    for m in messages:
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            calls.append(f"- {fn.get('name')}({str(fn.get('arguments', ''))[:120]})")
        if m["role"] == "assistant" and m.get("content"):
            last_text = m["content"]
    return ("## Done so far (mechanical log; LLM summary unavailable)\n" + "\n".join(calls[-60:]) +
            f"\n\n## Last assistant note\n{last_text[:1500]}")


class Compactor:
    def __init__(self, llm: LLMClient, settings: Settings, metrics: Metrics):
        self.llm, self.s, self.metrics = llm, settings, metrics
        self.calibration = 1.0          # real prompt tokens / our estimate, learned from `usage`
        self.notes: list[str] = []      # the assistant's own notes from dropped turns (no-LLM strategies)

    def estimate(self, messages: list[dict], tools: list[dict]) -> int:
        return int((estimate_messages(messages) + estimate_tools(tools)) * self.calibration)

    def calibrate(self, real_prompt_tokens: int, estimated: int) -> None:
        if real_prompt_tokens > 0 and estimated > 0:
            ratio = min(1.6, max(0.8, real_prompt_tokens / estimated))
            self.calibration = round(0.5 * self.calibration + 0.5 * ratio, 3)

    def split_point(self, messages: list[dict], keep_tokens: int, start: int = 2) -> int:
        """Index where the verbatim tail starts (always at a group boundary, >= start; the last group is always kept)."""
        groups = turn_groups(messages, start)
        cut, total = len(messages), 0
        for a, b in reversed(groups):
            t = int(estimate_messages(messages[a:b]) * self.calibration)
            if cut < len(messages) and total + t > keep_tokens:
                break
            total, cut = total + t, a
        return cut

    def summary_budget(self, room: int) -> int:
        return max(300, min(SUMMARY_MAX_TOKENS, self.s.max_tokens, room // 4))

    def summarize(self, messages: list[dict], tools: list[dict], step: int, out_tokens: int) -> tuple[str, str, bool]:
        """Returns (summary, method, truncated)."""
        budget = self.s.context_window - out_tokens
        instructions = (SUMMARY_INSTRUCTIONS + f"\nHard limit: at most {int(out_tokens * 0.6)} words - the reply is cut "
                        "off beyond that. A <agent_state> block with files/tests/side effects is kept separately: "
                        "do not repeat it, focus on decisions, findings and the plan.")
        # 1) continuation of the cached prefix
        req = messages + [{"role": "user", "content": instructions}]
        if estimate_messages(req) + estimate_tools(tools) < budget:
            try:
                r = self.llm.chat(req, tools, max_tokens=out_tokens)
                self.metrics.record_call(step, r.usage, r.latency, purpose="summary", n_messages=len(req))
                if r.content:  # a stray tool call is ignored; only the text matters here
                    return r.content, "prefix", r.finish_reason == "length"
            except (ContextOverflowError, LLMError) as e:
                log.warning("prefix summary failed: %s", e)
        # 2) condensed transcript in a fresh small request
        body = messages[1:]
        max_chars = max(4000, (budget - 1500) * 3)
        transcript = render_transcript(body)
        if len(transcript) > max_chars:  # keep the beginning (task) and the most recent part
            transcript = transcript[: max_chars // 4] + "\n...[middle omitted]...\n" + transcript[-(max_chars * 3 // 4):]
        req2 = [{"role": "system", "content": "You write handoff summaries of an AI agent's work log."},
                {"role": "user", "content": f"<log>\n{transcript}\n</log>\n\n{instructions}"}]
        try:
            r = self.llm.chat(req2, None, max_tokens=out_tokens)
            self.metrics.record_call(step, r.usage, r.latency, purpose="summary", n_messages=len(req2))
            if r.content:
                return r.content, "transcript", r.finish_reason == "length"
        except (ContextOverflowError, LLMError) as e:
            log.warning("transcript summary failed: %s", e)
        # 3) deterministic
        return mechanical_summary(messages), "mechanical", False

    def mask(self, messages: list[dict], start: int, end: int, min_tokens: int = MASK_MIN_TOKENS) -> tuple[int, int]:
        """Observation masking in place on messages[start:end] (a fresh copy, never the sent list)."""
        calls = _call_index(messages)
        masked = elided = 0
        for i in range(start, min(end, len(messages))):
            m = messages[i]
            if m["role"] == "tool":
                c = m.get("content") or ""
                call = calls.get(m.get("tool_call_id", ""))
                if call and call[0] in NEVER_MASK:
                    continue
                if not c.startswith(MASK_MARK) and estimate_text(c) >= min_tokens:
                    messages[i] = mask_output(m, call)
                    masked += 1
            elif m["role"] == "assistant" and m.get("tool_calls"):
                messages[i], n = elide_args(m)
                elided += n
        return masked, elided

    def compact(self, messages: list[dict], tools: list[dict], *, system_prompt: str, task: str, tools_block: str,
                step: int, reason: str, aggressive: bool = False, archive=None, state=None,
                info: dict | None = None) -> list[dict]:
        """`messages`/`tools` are what the previous requests used (the summary call reuses that cached prefix);
        `tools_block` is the re-injected schemas/skills prepared by the toolbox; `state` is the AgentState."""
        strategy = self.s.compaction_strategy
        before = self.estimate(messages, tools)
        threshold = self.s.compact_threshold
        fixed = self.estimate(messages[:2], tools)  # tools + system prompt + task message: present after any compaction
        room = max(0, threshold - fixed)
        target = fixed + int(room * self.s.compact_target * (0.5 if aggressive else 1.0))
        recent = min(int(self.s.context_window * self.s.compact_keep), int(room * 0.35))
        work = [dict(m) for m in messages]
        stages, masked, elided, llm_used, truncated = [], 0, 0, False, False
        summary, method = "", ""

        # 1) observation masking: no LLM, keeps every turn, only old observations shrink
        if strategy in ("masking", "hybrid"):
            protect = self.split_point(work, recent)
            masked, elided = self.mask(work, 2, protect)
            if masked or elided:
                stages.append("masking")
        new = work
        dropped = 0

        # 2) drop the oldest turns: AgentState (+ LLM summary in hybrid/summary) replaces them
        if strategy == "summary" or self.estimate(work, tools) > target:
            state_text = state.render() if state is not None else ""
            out_tokens = self.summary_budget(room) if strategy in ("hybrid", "summary") else 0
            head_extra = estimate_text(state_text) + estimate_text(tools_block) + out_tokens + 150
            tail_start = self.split_point(work, max(0, target - fixed - head_extra))
            dropped = tail_start - 2
            if dropped > 0:
                if strategy in ("hybrid", "summary"):
                    summary, method, truncated = self.summarize(messages, tools, step, out_tokens)
                    llm_used = method != "mechanical"
                    if truncated:
                        summary += "\n\n[harness: this summary was cut off at the output limit]"
                    stages.append("summary")
                else:
                    self.notes += [m["content"] for m in work[2:tail_start] if m["role"] == "assistant" and m.get("content")]
                    self.notes = [n if len(n) <= 600 else n[:600] + "…" for n in self.notes[-NOTES_KEPT:]]
                if state_text:
                    stages.append("state")
                head = task
                if state_text:
                    head += "\n\n" + state_text
                if summary:
                    head += ("\n\n<progress_summary>\nThe earlier part of this session was compacted to save context. "
                             f"Summary of the work so far:\n\n{summary}\n</progress_summary>")
                elif self.notes:
                    head += ("\n\n<your_notes>\nThe earlier part of this session was compacted. Your own notes from it, "
                             "oldest first:\n\n" + "\n\n".join(f"- {n}" for n in self.notes) + "\n</your_notes>")
                if tools_block:
                    head += f"\n\n{tools_block}"
                if archive is not None:
                    head += "\n\nExact details of the compacted part (outputs, file contents, errors) can be searched with `recall`."
                head += "\n\nContinue the task from where you left off. The most recent messages follow verbatim."
                tail = work[tail_start:]
                if tail and tail[0]["role"] == "user":  # keep strict user/assistant alternation
                    head += "\n\n" + (tail.pop(0).get("content") or "")
                new = [{"role": "system", "content": system_prompt}, {"role": "user", "content": head}] + tail

        # 3) still above the threshold (one huge recent turn): mask everything but the last turn
        if self.estimate(new, tools) > threshold:
            last = turn_groups(new, 2)[-1][0] if len(new) > 2 else len(new)
            m2, e2 = self.mask(new, 2, last, min_tokens=40)
            if m2 or e2:
                masked, elided = masked + m2, elided + e2
                stages.append("masking_all")

        # archive the originals of everything that was dropped or masked now (placeholders were archived before)
        archive_path = None
        if archive is not None:
            survivors = {json.dumps(m, sort_keys=True, ensure_ascii=False) for m in new[2:]}
            changed = [m for m in messages[2:] if json.dumps(m, sort_keys=True, ensure_ascii=False) not in survivors
                       and not str(m.get("content") or "").startswith(MASK_MARK) and (m.get("content") or m.get("tool_calls"))]
            archive_path = archive.add(changed) if changed else None
        after = self.estimate(new, tools)
        composition = {
            "tools": int(estimate_tools(tools) * self.calibration), "system": estimate_text(system_prompt),
            "task": estimate_text(task), "summary": estimate_text(summary),
            "state": estimate_text(state.render()) if state is not None and dropped > 0 else 0,
            "tools_block": estimate_text(tools_block) if dropped > 0 else 0,
            "tail": self.estimate(new[2:], []),
        }
        self.metrics.event("compaction", step=step, reason=reason, strategy=strategy, method=method or "none",
                           stages=stages, llm_used=llm_used, summary_truncated=truncated,
                           tokens_before=before, tokens_after=after, target=target, fits=after <= threshold,
                           kept_messages=len(new) - 2, dropped_messages=max(0, dropped),
                           masked_outputs=masked, elided_args=elided, summary_tokens=estimate_text(summary), summary=summary,
                           notes=self.notes if not summary and dropped > 0 else [],
                           archive=archive_path, composition=composition, threshold=threshold,
                           window=self.s.context_window, calibration=self.calibration, **(info or {}))
        return new
