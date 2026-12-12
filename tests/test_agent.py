import json
import sys

from harness.agent import Agent
from harness.compaction import SUMMARY_INSTRUCTIONS
from harness.llm import ContextOverflowError, LLMResponse, Usage
from harness.metrics import Metrics
from harness.tools.base import StaticProvider, ToolSpec, params
from harness.tools.mcp_provider import MCPProvider

from conftest import ROOT, FakeLLM, call, check_pairing, raw_call


def last(messages):
    return messages[-1]["content"] or ""


def assert_append_only(requests):
    """Each agent request extends the previous one: same tools, previous messages untouched."""
    for prev, cur in zip(requests, requests[1:]):
        assert cur["tools"] == prev["tools"]
        assert cur["messages"][: len(prev["messages"])] == prev["messages"]


def test_dynamic_flow_keeps_prefix_stable(settings):
    def policy(msgs, tools, n):
        if n == 1:
            assert "<available_tools>" in msgs[1]["content"]  # prefetch appended to the user message
            return [call("search_tools", query="count rows in sqlite database")]
        if n == 2:
            assert "sqlite_query" in last(msgs)  # either a fresh schema or "already loaded" (prefetched)
            return [call("call_tool", name="sqlite_query",
                         arguments={"db_path": "data/shop.db", "sql": "SELECT COUNT(*) AS n FROM products"})]
        if n == 3:
            assert "3" in last(msgs)
            return "There are 3 products."
    llm = FakeLLM(policy)
    agent = Agent(settings, llm=llm)
    r = agent.run("How many products are in data/shop.db?")
    assert r.status == "done" and r.final == "There are 3 products."
    assert_append_only(llm.requests)
    assert r.metrics["prefix_breaks"] == 0
    # 7 native tools instead of ~40
    assert len(llm.requests[0]["tools"]) == 8  # 4 pinned + search_tools, call_tool, load_skill, recall
    check_pairing(agent.messages)


def test_static_mode_exposes_everything(settings):
    settings.tool_mode = "static"
    llm = FakeLLM(lambda m, t, n: "done")
    Agent(settings, llm=llm).run("noop")
    assert len(llm.requests[0]["tools"]) >= 30
    assert "Fix ONE failure" in llm.requests[0]["messages"][0]["content"]  # skills inlined


def test_tool_errors_go_back_to_model(settings):
    def policy(msgs, tools, n):
        if n == 1:
            return [raw_call("read_file", '{"path": "notes.txt", "limit": ', "c1")]  # broken JSON
        if n == 2:
            assert "not valid JSON" in last(msgs)
            return [call("call_tool", name="sqlite_query", arguments={"db_path": "data/shop.db"})]
        if n == 3:
            assert "'sql' is a required property" in last(msgs)
            return [call("no_such_tool")]
        if n == 4:
            assert "Unknown tool" in last(msgs) and "search_tools" in last(msgs)
            return "giving up gracefully"
    r = Agent(settings, llm=FakeLLM(policy)).run("x")
    assert r.status == "done" and r.metrics["tool_errors"] == 3


def test_parallel_tool_calls_single_assistant_message(settings):
    def policy(msgs, tools, n):
        if n == 1:
            return [call("read_file", "a", path="notes.txt"), call("bash", "b", command="echo hi")]
        return "ok"
    agent = Agent(settings, llm=FakeLLM(policy))
    agent.run("x")
    roles = [m["role"] for m in agent.messages]
    assert roles == ["system", "user", "assistant", "tool", "tool", "assistant"]
    check_pairing(agent.messages)


def test_empty_reply_is_nudged(settings):
    replies = iter([LLMResponse("", [], Usage(10, 0, 0)), "final"])
    llm = FakeLLM(lambda m, t, n: next(replies))
    agent = Agent(settings, llm=llm)
    r = agent.run("x")
    assert r.status == "done"
    assert "reply was empty" in llm.requests[1]["messages"][-1]["content"]


def weather_provider():
    return StaticProvider("weather", [ToolSpec("weather__forecast", "Weather forecast for a city",
                                               params(["city"], city=("string", "City")),
                                               lambda city: f"{city}: sunny", source="weather")])


def test_runtime_tool_source_does_not_break_prefix(settings):
    holder = {}

    def policy(msgs, tools, n):
        if n == 1:
            holder["agent"].connect(weather_provider())  # a new source appears mid-run
            return [call("bash", command="echo step1")]
        if n == 2:
            assert "Tool catalog changed" in last(msgs) and "weather__forecast" in last(msgs)
            return [call("search_tools", query="weather forecast")]
        if n == 3:
            assert "## weather__forecast" in last(msgs)
            return [call("call_tool", name="weather__forecast", arguments={"city": "Paris"})]
        return "Paris: sunny"
    llm = FakeLLM(policy)
    agent = holder["agent"] = Agent(settings, llm=llm)
    r = agent.run("What's the weather in Paris?")
    assert r.status == "done" and r.metrics["prefix_breaks"] == 0
    assert_append_only(llm.requests)


def test_runtime_tool_source_static_mode_breaks_prefix(settings):
    settings.tool_mode = "static"
    holder = {}

    def policy(msgs, tools, n):
        if n == 1:
            holder["agent"].connect(weather_provider())
            return [call("bash", command="echo step1")]
        return "done"
    agent = holder["agent"] = Agent(settings, llm=FakeLLM(policy))
    r = agent.run("x")
    assert r.metrics["prefix_breaks"] == 1  # tools list rewritten -> whole prefix re-prefilled


def compaction_policy(steps: int):
    def policy(msgs, tools, n):
        if SUMMARY_INSTRUCTIONS in (msgs[-1].get("content") or ""):
            return "## Task & requirements\nread chunks\n## Done so far\nread several chunks\n## Next steps\ncontinue"
        done = sum(1 for m in msgs if m["role"] == "tool")
        if n > steps:
            return "finished"
        return [call("bash", f"c{n}", command=f"python -c \"print('x' * 3000)\" && echo {n}")]
    return policy


def test_compaction_keeps_task_pairs_and_window(settings):
    settings.context_window, settings.max_tokens, settings.tool_output_max_tokens = 8000, 500, 1000
    settings.compaction_strategy = "summary"
    llm = FakeLLM(compaction_policy(25))
    agent = Agent(settings, llm=llm, metrics=Metrics())
    r = agent.run("ORIGINAL-TASK: produce output many times")
    assert r.status == "done"
    comp = [e for e in agent.metrics.events if e["kind"] == "compaction"]
    assert len(comp) >= 2 and all(e["method"] == "prefix" for e in comp)
    assert agent.messages[1]["content"].startswith("ORIGINAL-TASK")
    assert "<progress_summary>" in agent.messages[1]["content"]
    check_pairing(agent.messages)
    agent_calls = [c for c in agent.metrics.calls if c["purpose"] == "agent"]
    assert max(c["prompt_tokens"] for c in agent_calls) < settings.context_window
    # prefix is rebuilt only at compactions; all other steps are append-only
    assert r.metrics["prefix_breaks"] == len(comp)
    # the summary request reuses the cached prefix of the conversation
    summary_reqs = [q for q in llm.requests if SUMMARY_INSTRUCTIONS in (q["messages"][-1].get("content") or "")]
    assert summary_reqs and all(q["tools"] == llm.requests[0]["tools"] for q in summary_reqs)


def test_no_compaction_overflows(settings):
    settings.context_window, settings.max_tokens, settings.compaction = 8000, 500, False

    def policy(msgs, tools, n):
        if sum(len(json.dumps(m)) for m in msgs) / 4 > settings.context_window:
            return ContextOverflowError("maximum context length exceeded")
        return compaction_policy(25)(msgs, tools, n)
    r = Agent(settings, llm=FakeLLM(policy)).run("x")
    assert r.status == "context_overflow"


def test_overflow_error_triggers_emergency_compaction(settings):
    state = {"raised": False}

    def policy(msgs, tools, n):
        if n == 3 and not state["raised"]:
            state["raised"] = True
            return ContextOverflowError("This model's maximum context length is 8192 tokens")
        return compaction_policy(5)(msgs, tools, n)
    agent = Agent(settings, llm=FakeLLM(policy))
    r = agent.run("x")
    assert r.status == "done"
    assert [e["reason"] for e in agent.metrics.events if e["kind"] == "compaction"] == ["overflow"]


def test_loaded_tools_survive_compaction_and_get_evicted(settings):
    settings.context_window, settings.max_tokens, settings.keep_tools_steps = 8000, 500, 3
    settings.tool_output_max_tokens, settings.compaction_strategy = 1000, "summary"

    def policy(msgs, tools, n):
        if SUMMARY_INSTRUCTIONS in (msgs[-1].get("content") or ""):
            return "summary"
        if n == 1:
            return [call("call_tool", name="calculator", arguments={"expression": "2*2"})]
        if n == 2:
            return [call("call_tool", name="sqlite_schema", arguments={"db_path": "data/shop.db"})]
        if n < 14:
            if n % 3 == 0:
                return [call("call_tool", f"q{n}", name="sqlite_schema", arguments={"db_path": "data/shop.db"})]
            return [call("bash", f"c{n}", command=f"python -c \"print('y' * 3000)\" && echo {n}")]
        return "end"
    agent = Agent(settings, llm=FakeLLM(policy))
    agent.run("x")
    head = agent.messages[1]["content"]
    assert "## sqlite_schema" in head          # used recently -> re-injected after compaction
    assert "## calculator" not in head         # not used for > keep_tools_steps -> evicted
    assert any(e["kind"] == "tools_evicted" for e in agent.metrics.events)


def test_mcp_source_end_to_end(settings, workspace, tmp_path):
    db = workspace / "issues.json"
    db.write_text(json.dumps([{"id": "ISSUE-1", "title": "Broken add", "body": "add() subtracts",
                               "status": "open", "comments": []}]))

    def policy(msgs, tools, n):
        if n == 1:
            return [call("search_tools", query="list open issues in tracker")]
        if n == 2:
            assert "tracker__list_issues" in last(msgs)
            return [call("call_tool", name="tracker__resolve_issue", arguments={"issue_id": "ISSUE-1", "comment": "short"})]
        if n == 3:
            assert "comment is required" in last(msgs)  # MCP-side ToolError reaches the model
            return [call("call_tool", name="tracker__resolve_issue",
                         arguments={"issue_id": "ISSUE-1", "comment": "Fixed operator in src/app.py add()"})]
        return "resolved"
    agent = Agent(settings, llm=FakeLLM(policy))
    assert agent.connect(MCPProvider("tracker", sys.executable, [str(ROOT / "mcp_servers" / "tracker.py"), str(db)]))
    try:
        r = agent.run("Resolve ISSUE-1")
    finally:
        agent.close()
    assert r.status == "done"
    assert json.loads(db.read_text())[0]["status"] == "resolved"


# ---------------------------------------------------------------- staged compaction (masking / state / summary)
def compactions(agent):
    return [e for e in agent.metrics.events if e["kind"] == "compaction"]


def summary_requests(llm):
    return [q for q in llm.requests if SUMMARY_INSTRUCTIONS in (q["messages"][-1].get("content") or "")]


def test_masking_strategy_never_calls_the_llm(settings, tmp_path):
    settings.context_window, settings.max_tokens, settings.tool_output_max_tokens = 8000, 500, 1000
    settings.compaction_strategy, settings.max_steps = "masking", 60
    llm = FakeLLM(compaction_policy(40))
    agent = Agent(settings, llm=llm, metrics=Metrics(tmp_path / "run"))
    r = agent.run("ORIGINAL-TASK: produce output many times")
    assert r.status == "done"
    comp = compactions(agent)
    assert comp and not summary_requests(llm) and not any(e["llm_used"] for e in comp)
    assert comp[0]["stages"] == ["masking"] and comp[0]["dropped_messages"] == 0   # cheapest stage first
    assert any("state" in e["stages"] for e in comp)                            # later: turns dropped, state kept
    assert all(e["fits"] and e["tokens_after"] <= e["target"] + 300 for e in comp)
    head = agent.messages[1]["content"]
    assert head.startswith("ORIGINAL-TASK") and "<agent_state>" in head and "Recent commands" in head
    check_pairing(agent.messages)
    assert r.metrics["prefix_breaks"] == len(comp)       # append-only between compactions
    # masked outputs are placeholders; the originals are searchable with recall
    assert any((m.get("content") or "").startswith("[output elided by compaction") for m in agent.messages)
    assert any(it["role"] == "tool" and "x" * 500 in it["text"] for it in agent.archive.items)


def test_hybrid_masks_first_and_summarizes_only_when_needed(settings):
    settings.context_window, settings.max_tokens, settings.tool_output_max_tokens = 8000, 500, 1000
    settings.max_steps = 60
    llm = FakeLLM(compaction_policy(40))
    agent = Agent(settings, llm=llm, metrics=Metrics())
    assert settings.compaction_strategy == "hybrid"
    r = agent.run("ORIGINAL-TASK: produce output many times")
    assert r.status == "done"
    comp = compactions(agent)
    assert comp[0]["stages"] == ["masking"] and not comp[0]["llm_used"]
    with_summary = [e for e in comp if "summary" in e["stages"]]
    assert with_summary and len(summary_requests(llm)) == len(with_summary) < len(comp)
    assert all(q["tools"] == llm.requests[0]["tools"] for q in summary_requests(llm))   # cached prefix reused
    steps = [e["step"] for e in comp]
    assert all(b - a >= 3 for a, b in zip(steps, steps[1:])), steps                     # rare, not every step
    check_pairing(agent.messages)
    assert r.metrics["prefix_breaks"] == len(comp)


def test_large_fixed_part_does_not_compact_every_step(settings):
    """Regression: system + task + tool schemas near the threshold made every compaction end above it."""
    settings.context_window, settings.max_tokens, settings.tool_output_max_tokens = 8000, 1000, 1000
    big_task = "ORIGINAL-TASK " + "requirement detail " * 600   # ~2.9k tokens that no compaction can remove
    llm = FakeLLM(compaction_policy(30))
    agent = Agent(settings, llm=llm, metrics=Metrics())
    agent.run(big_task)
    comp = compactions(agent)
    steps = [e["step"] for e in comp]
    assert steps and all(b - a >= 2 for a, b in zip(steps, steps[1:])), steps
    assert any(e["kind"] == "compaction_deferred" for e in agent.metrics.events)   # reported, not hidden
    agent_calls = [c for c in agent.metrics.calls if c["purpose"] == "agent"]
    assert max(c["prompt_tokens"] for c in agent_calls) + settings.max_tokens <= settings.context_window


def test_search_results_are_never_masked(settings):
    settings.context_window, settings.max_tokens, settings.tool_output_max_tokens = 8000, 500, 1000

    def policy(msgs, tools, n):
        if n == 1:
            return [call("search_tools", query="sqlite database schema query rows")]
        return compaction_policy(20)(msgs, tools, n)
    agent = Agent(settings, llm=FakeLLM(policy), metrics=Metrics())
    agent.run("x")
    assert compactions(agent)
    search_result = next((m for m in agent.messages if m["role"] == "tool" and "sqlite" in (m.get("content") or "")), None)
    assert search_result is None or not search_result["content"].startswith("[output elided")
    head = agent.messages[1]["content"]
    assert "sqlite" in head or search_result is not None   # schemas survive: verbatim or re-injected


def test_truncated_summary_is_flagged(settings):
    settings.context_window, settings.max_tokens, settings.tool_output_max_tokens = 8000, 500, 1000
    settings.compaction_strategy = "summary"

    def policy(msgs, tools, n):
        if SUMMARY_INSTRUCTIONS in (msgs[-1].get("content") or ""):
            assert "Hard limit: at most" in msgs[-1]["content"]
            return LLMResponse("## Task & requirements\nrequirements... ## Next steps\n1. Resolve ISSU", [],
                               Usage(0, 0, 0), "length")
        return compaction_policy(25)(msgs, tools, n)
    agent = Agent(settings, llm=FakeLLM(policy), metrics=Metrics())
    agent.run("x")
    comp = compactions(agent)
    assert comp and all(e["summary_truncated"] for e in comp)
    assert "summary was cut off" in agent.messages[1]["content"]


def test_agent_state_records_facts_without_llm():
    from harness.state import AgentState
    st = AgentState()
    st.user("task", first=True)
    st.user("also update the README", first=False)
    st.observe(1, "write_file", {"path": "src/a.py", "content": "x"}, "Wrote 1 line", True)
    st.observe(2, "edit_file", json.dumps({"path": "src/a.py", "old_text": "x", "new_text": "y"}), "ok", True)
    st.observe(3, "run_tests", {}, "exit_code: 1\n....F\n=== 1 failed, 4 passed in 0.2s ===", True)
    st.observe(4, "call_tool", {"name": "tracker__resolve_issue", "arguments": {"issue_id": "ISSUE-1", "comment": "fixed"}},
               "ISSUE-1 resolved", True)
    st.observe(5, "call_tool", {"name": "tracker__list_issues", "arguments": {}}, "[...]", True)   # read-only: skipped
    st.observe(6, "bash", {"command": "git status"}, "exit_code: 0\nclean", True)
    st.observe(7, "read_file", {"path": "nope.py"}, "File not found: nope.py", False)
    text = st.render()
    assert "also update the README" in text and "task" not in text.split("Later user messages")[0]
    assert "src/a.py: edited (step 2)" in text
    assert "1 failed, 4 passed" in text
    side_effects = text.split("Side effects")[1].split("\n\n")[0]
    assert "tracker__resolve_issue" in side_effects and "tracker__list_issues" not in side_effects
    assert "### tracker__list_issues()" in text   # read-only fetch: kept as task data, not as a side effect
    assert "git status -> exit 0" in text and "File not found" in text


def test_agent_state_keeps_fetched_task_data_verbatim():
    from harness.state import AgentState
    st = AgentState()
    for i in range(1, 9):
        st.observe(i, "call_tool", {"name": "tracker__get_issue", "arguments": {"issue_id": f"ISSUE-{i}"}},
                   f"ISSUE-{i} [open] Title {i}\n\nRequirement number {i}: must do X{i}.", True)
    st.observe(9, "call_tool", {"name": "tracker__get_issue", "arguments": {"issue_id": "ISSUE-1"}},
               "ISSUE-1 [resolved] Title 1\n\nRequirement number 1: must do X1.", True)
    text = st.render()
    assert all(f"must do X{i}." in text for i in range(1, 9))
    assert "ISSUE-1 [resolved]" in text and "ISSUE-1 [open]" not in text   # one entry per call, latest wins
    st.observe(10, "call_tool", {"name": "docs__read_page", "arguments": {"page": "big"}}, "y" * 20000, True)
    assert len(st.render()) < 14000 and "…[cut]" in st.render()           # bounded


def test_dropped_tracker_data_survives_compaction(settings, tmp_path):
    """Regression: after compaction the agent re-read all tracker issues because their texts were dropped."""
    settings.context_window, settings.max_tokens, settings.tool_output_max_tokens = 8000, 500, 1000
    settings.compaction_strategy, settings.max_steps = "masking", 60
    tracker = StaticProvider("tracker", [ToolSpec("tracker__get_issue", "Get an issue", params(["issue_id"], issue_id=("string", "id")),
                                                  handler=lambda issue_id: f"{issue_id} [open]\n\nSECRET-REQUIREMENT-{issue_id}")])

    def policy(msgs, tools, n):
        if n <= 3:
            return [call("call_tool", f"g{n}", name="tracker__get_issue", arguments={"issue_id": f"ISSUE-{n}"})]
        return compaction_policy(30)(msgs, tools, n)
    agent = Agent(settings, llm=FakeLLM(policy), metrics=Metrics(tmp_path / "run"))
    agent.connect(tracker)
    agent.run("x")
    comp = compactions(agent)
    assert any(e["dropped_messages"] > 0 for e in comp)
    live = json.dumps(agent.messages)
    assert all(f"SECRET-REQUIREMENT-ISSUE-{i}" in live for i in (1, 2, 3))
