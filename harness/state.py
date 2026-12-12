"""Deterministic agent state: a running record of what the agent did, built from tool calls without any LLM.

It is re-injected verbatim whenever compaction drops old turns, so critical facts (which files were changed, the
last test result, side effects in external systems, errors) survive even when no summary is written or the summary
is incomplete. Nothing here is inferred: every line comes from a tool call and its result.
"""
from __future__ import annotations

import json
import re
from collections import OrderedDict, deque

WRITE_ACTIONS = {"write_file": "written", "edit_file": "edited", "regex_replace": "edited",
                 "append_file": "appended", "delete_path": "deleted", "sqlite_execute": None}
READ_ONLY_PREFIXES = ("get", "list", "search", "find", "read", "show", "describe", "query", "fetch")
SKIP = {"search_tools", "load_skill", "recall", "current_datetime", "environment_info", "calculator"}
REF_CHARS = 1500         # one fetched record kept verbatim up to this size
REF_TOTAL_CHARS = 9000   # all of them (~2-3k tokens); the oldest are dropped first


def _args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except (TypeError, ValueError):
        return {}


def _brief(args: dict, limit: int = 140) -> str:
    parts = []
    for k, v in args.items():
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        parts.append(f"{k}={s[:60] + '…' if len(s) > 60 else s}")
    text = ", ".join(parts)
    return text if len(text) <= limit else text[:limit] + "…"


def _first_line(text: str, limit: int = 120) -> str:
    line = next((l.strip() for l in (text or "").splitlines() if l.strip()), "")
    return line if len(line) <= limit else line[:limit] + "…"


def _test_line(text: str) -> str:
    lines = [l.strip(" =") for l in (text or "").splitlines() if l.strip()]
    for l in reversed(lines):
        if re.search(r"\b(passed|failed|error|errors|no tests ran)\b", l):
            return l[:160]
    return _first_line(text)


class AgentState:
    def __init__(self, max_items: int = 12):
        self.requests: list[str] = []                       # user messages after the first one (the task)
        self.files: OrderedDict[str, str] = OrderedDict()   # path -> last action, most recent last
        self.reads: OrderedDict[str, int] = OrderedDict()   # path -> times read
        self.tests: str = ""
        self.commands: deque[str] = deque(maxlen=max_items)
        self.actions: deque[str] = deque(maxlen=max_items * 2)  # side effects outside files: tracker, db, git
        self.errors: deque[str] = deque(maxlen=max_items // 2)
        # Task data read from external sources (issue tracker, MCP read tools): the requirements of the work.
        # Kept verbatim so a compaction does not make the agent fetch it all again (extra steps + cache misses).
        self.references: OrderedDict[str, str] = OrderedDict()

    def user(self, text: str, first: bool) -> None:
        if not first:
            self.requests.append(text if len(text) <= 1500 else text[:1500] + "…")

    def observe(self, step: int, name: str, raw_args, result: str, ok: bool) -> None:
        args = _args(raw_args)
        if name == "call_tool":  # catalog tools are called through call_tool: record the real tool
            name, args = str(args.get("name") or "call_tool"), _args(args.get("arguments"))
        if name in SKIP:
            return
        if not ok:
            self.errors.append(f"step {step}: {name}({_brief(args, 80)}) -> {_first_line(result, 160)}")
            return
        path = str(args.get("path") or args.get("file") or "")
        if name in WRITE_ACTIONS and WRITE_ACTIONS[name] and path:
            self.files.pop(path, None)
            self.files[path] = f"{WRITE_ACTIONS[name]} (step {step})"
        elif name == "move_path":
            src, dst = str(args.get("src") or args.get("source") or ""), str(args.get("dst") or args.get("destination") or "")
            self.files.pop(src, None)
            self.files[dst or "?"] = f"moved from {src} (step {step})"
        elif name == "read_file" and path:
            self.reads[path] = self.reads.pop(path, 0) + 1
        elif name == "run_tests":
            target = str(args.get("target") or "")
            self.tests = f"step {step}{' (' + target + ')' if target else ''}: {_test_line(result)}"
        elif name in ("bash", "run_python"):
            cmd = str(args.get("command") or args.get("code") or "").strip().replace("\n", "; ")
            code = re.match(r"exit_code: (-?\d+)", result or "")
            self.commands.append(f"step {step}: {cmd[:150] + '…' if len(cmd) > 150 else cmd} -> exit {code.group(1) if code else '?'}")
            if re.search(r"\bpytest\b", cmd):
                self.tests = f"step {step} (via {name}): {_test_line(result)}"
        elif name == "git_commit":
            self.actions.append(f"step {step}: git commit {str(args.get('message', ''))[:100]!r} -> {_first_line(result, 80)}")
        elif name in ("git_restore", "sqlite_execute"):
            self.actions.append(f"step {step}: {name}({_brief(args)}) -> {_first_line(result, 80)}")
        elif "__" in name and not name.split("__", 1)[1].startswith(READ_ONLY_PREFIXES):
            self.actions.append(f"step {step}: {name}({_brief(args)}) -> {_first_line(result, 80)}")
        elif "__" in name:  # read-only call to an external source: keep its latest result verbatim
            key = f"{name}({_brief(args, 100)})"
            text = (result or "").strip()
            self.references.pop(key, None)
            self.references[key] = f"[step {step}] " + (text if len(text) <= REF_CHARS else text[:REF_CHARS] + "…[cut]")
            while sum(len(v) for v in self.references.values()) > REF_TOTAL_CHARS and len(self.references) > 1:
                self.references.popitem(last=False)

    def render(self) -> str:
        out = []
        if self.requests:
            out.append("Later user messages (verbatim):\n" + "\n".join(f"- {r}" for r in self.requests))
        if self.files:
            out.append("Files changed (last action):\n" + "\n".join(f"- {p}: {a}" for p, a in list(self.files.items())[-30:]))
        if self.tests:
            out.append(f"Last test run: {self.tests}")
        if self.actions:
            out.append("Side effects (tracker, git, database):\n" + "\n".join(f"- {a}" for a in self.actions))
        if self.commands:
            out.append("Recent commands:\n" + "\n".join(f"- {c}" for c in self.commands))
        if self.errors:
            out.append("Recent tool errors:\n" + "\n".join(f"- {e}" for e in self.errors))
        if self.references:
            out.append("Data you fetched from external sources (latest result of each call, verbatim; re-fetch only "
                       "if it may have changed since):\n" + "\n\n".join(f"### {k}\n{v}" for k, v in self.references.items()))
        if self.reads:
            out.append("Files read: " + ", ".join(f"{p}×{n}" if n > 1 else p for p, n in list(self.reads.items())[-30:]))
        if not out:
            return ""
        return ("<agent_state>\nRecorded by the harness from your tool calls (exact, not a summary):\n\n"
                + "\n\n".join(out) + "\n</agent_state>")
