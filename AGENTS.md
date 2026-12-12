# AGENTS.md

Guidance for coding agents (and humans) working in this repository.

## What this is
An agent harness for OpenAI-compatible LLM servers, built on top of the original single-file loop `main.py`, with:
- **dynamic tool/skill loading**: a tool catalog (builtin, MCP servers, SKILL.md folders) searched with BM25
  (+ optional embeddings); the model sees a small, frozen native tool set plus `search_tools` / `call_tool` / `load_skill`;
- **prompt-cache-aware context compaction**: rare, large compactions at a threshold; the summary request reuses the cached prefix;
- a **benchmark** (`bench/`) that runs one long multi-step task under several configurations and scores it objectively.

## Hard rules
- **Do not modify `main.py`.** It is the "before" baseline; `bench/run.py` runs it unmodified (only its endpoint
  constants and its `requests` module are swapped for metrics).
- **Never edit a message that was already sent to the LLM**, and never change the native `tools` list between
  compactions. Both invalidate the server's prefix (KV) cache. New information is appended at the end of the context
  (`Agent._append_notice`, prefetch blocks, `search_tools` results). `tests/test_agent.py::assert_append_only` guards this.
- Errors the model can fix are raised as `ToolError` (short, actionable message, returned to the model).
  Transient/infrastructure errors are handled in the harness (`harness/llm.py`, `Toolbox.execute`), never shown to the model.
- Tool-call/tool-result pairs must never be split (compaction cuts only on turn boundaries; `check_pairing` in tests).

## Layout
```
harness/
  config.py        Settings (defaults < .env < HARNESS_* env vars < CLI)
  llm.py           OpenAI-compatible client: retries/backoff, typed ContextOverflowError, usage incl. cached_tokens
  agent.py         main loop (frozen tools, notices appended at the tail, overflow -> emergency compaction)
  toolbox.py       exposure (native set, prefetch, search/call/load_skill) + execution (arg repair, schema
                   validation, rerouting, truncation, loop guard) + eviction at compaction
  compaction.py    staged: observation masking (no LLM) -> drop old turns + AgentState (+ LLM summary in hybrid);
                   target-based budget, prefix-reusing summary, transcript/mechanical fallbacks
  state.py         AgentState: deterministic record of files/tests/side effects/errors from tool calls
  metrics.py       per-call usage, PrefixTracker, events; every event is appended live to <run_dir>/trace.jsonl
  memory.py        archive of compacted-away messages + BM25 search behind the `recall` tool
  sandbox.py       DockerSandbox: per-session container that runs bash/python/pytest/git (image: docker/)
  ui/server.py     stdlib HTTP server: chat sessions, benchmark subprocesses, SSE stream of trace.jsonl
  ui/static/index.html  single-page UI (vanilla JS): timeline, compaction/memory cards, context chart
  tokens.py        cheap token estimates (exact numbers come from `usage`)
  tools/
    base.py        ToolSpec, ToolError, Provider protocol, StaticProvider
    registry.py    merges providers, namespacing, change detection
    index.py       BM25 + optional /embeddings, reciprocal-rank fusion
    builtin.py     ~35 workspace-confined tools (fs, code nav, bash, pytest, git, sqlite, csv, json, http...)
    skills.py      SKILL.md provider (hot reload)
    mcp_provider.py MCP stdio client in a background event loop; tools/list_changed support
skills/            demo skills (SKILL.md with frontmatter: name, description, tools, tags)
mcp_servers/       demo MCP server (issue tracker)
bench/             benchmark: fixture project, setup, hidden checks, runner
tests/             pytest suite with a FakeLLM that also simulates prefix caching
docs/              session log, design notes
```

## Commands
```powershell
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pytest -q                       # full suite, no LLM needed (~20 s)
.venv\Scripts\python.exe -m harness --workdir some\dir "task"   # needs LLM_* / HARNESS_* settings (.env)
.venv\Scripts\python.exe -m bench.run --fake --repeats 1     # validate the benchmark pipeline without an LLM
.venv\Scripts\python.exe -m harness.ui --open                # UI: chat sessions, benchmarks, live traces
.\start.cmd                                                   # one-shot launcher: venv + deps + .env + UI server
.venv\Scripts\python.exe -m bench.run --modes legacy,static,dynamic,dynamic+compact --repeats 3
```

## Conventions
- Python 3.12+, type hints, no new heavy dependencies (runtime deps: requests, jsonschema, mcp).
- New builtin tools: add to `builtin_tools()` with `params(...)` schema and search `tags`; raise `ToolError` for user errors.
- New tool source: implement `Provider` (`name`, `list_tools`, `poll_changed`, `close`) and `Agent.connect()` it.
- Every behavioural change to the loop/compaction needs a FakeLLM test that checks prefix stability and pairing.
- Observability: anything worth seeing goes through `metrics.event(kind, **data)` (it lands in trace.jsonl and the UI).
  A new event kind needs a renderer in `renderEvent()` of `harness/ui/static/index.html` (unknown kinds are ignored).
- `bench/info.py` describes the benchmark for the UI (checks and modes must match `run_checks` / `MODES`, a test enforces it).
- UI text is Russian; the agent's prompts stay English (it works in English and replies to the user in their language).
- The native `recall` tool exists only when compaction is on (it is part of the frozen tool set from step 1).
- Compaction must leave real room: after it the context is at `compact_target` of the space between the fixed part
  (tools + system + task) and the threshold. A compaction that cannot get there defers the next one to the hard
  limit (`compaction_deferred`) instead of repeating every step. Masking edits sent messages, so it runs only
  inside a compaction (one prefix rebuild); never mask `search_tools`/`load_skill` outputs.
- Anything that executes workspace content (shell, python, pytest, git, benchmark checks) goes through
  `Workspace.run` / `DockerSandbox.exec`, never a direct host `subprocess`. Settings default to `sandbox="docker"`;
  tests use `sandbox="none"` except `tests/test_sandbox.py` (skipped without Docker). Changing
  `docker/sandbox.Dockerfile` rebuilds the image automatically (its hash is an image label).
