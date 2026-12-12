"""Trace, compacted memory (recall), multi-turn chat and stopping."""
import json
import threading

from harness.agent import Agent
from harness.compaction import SUMMARY_INSTRUCTIONS
from harness.metrics import Metrics

from conftest import FakeLLM, call


def read_trace(run_dir):
    return [json.loads(l) for l in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()]


def big_step_policy(steps, then=None):
    """Produces large outputs for `steps` agent calls (forcing compactions), then delegates to `then`."""
    def policy(msgs, tools, n):
        if SUMMARY_INSTRUCTIONS in (msgs[-1].get("content") or ""):
            return "## Done so far\nprinted secrets"
        agent_calls = policy.calls = getattr(policy, "calls", 0) + 1
        if agent_calls <= steps:
            return [call("bash", f"c{n}", command=f"echo MARKER-{agent_calls} && python -c \"print('x' * 3000)\"")]
        return then(msgs, tools, n) if then else "finished"
    return policy


def test_trace_is_written_live_and_complete(settings, tmp_path):
    run_dir = tmp_path / "run"
    agent = Agent(settings, llm=FakeLLM(lambda m, t, n: [call("bash", command="echo hi")] if n == 1 else "ok"),
                  metrics=Metrics(run_dir))
    agent.run("say hi")
    kinds = [e["kind"] for e in read_trace(run_dir)]
    for k in ["run_start", "user_message", "llm_request", "llm_call", "assistant", "tool_call", "turn_end"]:
        assert k in kinds, k
    tc = next(e for e in read_trace(run_dir) if e["kind"] == "tool_call")
    assert tc["tool"] == "bash" and tc["args"] == {"command": "echo hi"} and "hi" in tc["text"] and tc["call_id"]
    calls = [e for e in read_trace(run_dir) if e["kind"] == "llm_call"]
    s = agent.metrics.summary()
    assert all(c["cost"] > 0 for c in calls) and s["cost_complete"]
    assert abs(s["cost_usd"] - sum(c["cost"] for c in calls)) < 1e-6


def test_compaction_is_traced_and_recall_reads_archive(settings, tmp_path):
    settings.context_window, settings.max_tokens, settings.tool_output_max_tokens = 8000, 500, 1000
    settings.compaction_strategy = "summary"   # the LLM-summary path; masking is covered in test_agent
    run_dir = tmp_path / "run"
    state = {}

    def after(msgs, tools, n):
        if "recalled" not in state:
            state["recalled"] = True
            return [call("recall", query="MARKER-1")]
        state["recall_result"] = msgs[-1]["content"]
        return "done"
    agent = Agent(settings, llm=FakeLLM(big_step_policy(12, after)), metrics=Metrics(run_dir))
    agent.run("ORIGINAL TASK")
    trace = read_trace(run_dir)
    comp = [e for e in trace if e["kind"] == "compaction"]
    assert comp and comp[0]["summary"].startswith("## Done so far") and comp[0]["archive"]
    assert comp[0]["tokens_after"] < comp[0]["tokens_before"]
    assert set(comp[0]["composition"]) == {"tools", "system", "task", "summary", "state", "tools_block", "tail"}
    assert [e["kind"] for e in trace].index("compaction_start") < [e["kind"] for e in trace].index("compaction")
    archived = json.loads((run_dir / comp[0]["archive"]).read_text(encoding="utf-8"))
    assert any("MARKER-1" in json.dumps(m) for m in archived)
    # MARKER-1 is gone from the live context but recall finds it in the archive
    assert "MARKER-1" in state["recall_result"] and "archived by compaction #1" in state["recall_result"]
    mem = [e for e in trace if e["kind"] == "memory_access"]
    assert mem and mem[0]["source"] == "recall" and mem[0]["hits"]


def test_reading_saved_output_is_a_memory_access(settings, tmp_path):
    settings.tool_output_max_tokens = 100
    run_dir = tmp_path / "run"

    def policy(msgs, tools, n):
        if n == 1:
            return [call("bash", command="python -c \"print('y' * 5000)\"")]
        if n == 2:
            path = msgs[-1]["content"].split("Full output saved to ")[1].split(" ")[0]
            return [call("read_file", path=path, limit=1)]
        return "ok"
    Agent(settings, llm=FakeLLM(policy), metrics=Metrics(run_dir)).run("x")
    mem = [e for e in read_trace(run_dir) if e["kind"] == "memory_access"]
    assert mem and mem[0]["source"] == "saved_output" and mem[0]["tool"] == "read_file"


def test_multi_turn_chat_keeps_conversation(settings):
    replies = iter(["first answer", "second answer"])
    llm = FakeLLM(lambda m, t, n: next(replies))
    agent = Agent(settings, llm=llm)
    assert agent.send("hello").final == "first answer"
    assert agent.send("and again?").final == "second answer"
    roles = [m["role"] for m in llm.requests[1]["messages"]]
    assert roles == ["system", "user", "assistant", "user"]
    assert llm.requests[1]["messages"][:3] == llm.requests[0]["messages"] + [{"role": "assistant", "content": "first answer"}]


def test_stop_ends_turn(settings):
    gate = threading.Event()

    def policy(msgs, tools, n):
        gate.set()
        return [call("bash", f"c{n}", command="echo loop")]
    agent = Agent(settings, llm=FakeLLM(policy))
    result = {}
    th = threading.Thread(target=lambda: result.setdefault("r", agent.send("loop forever")))
    th.start()
    gate.wait(5)
    agent.stop()
    th.join(10)
    assert result["r"].status == "stopped" and not agent.busy
