"""Benchmark: the same long multi-step task under different harness configurations.

    python -m bench.run --modes legacy,static,dynamic+compact --repeats 3 --context-window 16384
    python -m bench.run --report-only --out runs/bench

Modes:
  legacy            original main.py (untouched; only endpoint constants and HTTP are wrapped for metrics)
  static            new harness, all ~40 tools native in `tools`, no compaction  (the "before" for both features)
  static+compact    all tools native + compaction
  dynamic           catalog + search_tools/call_tool, no compaction
  dynamic+compact   both features (the "after")

The context window is EMULATED for every mode (`--context-window`): a request whose reported prompt exceeds it
fails like a real overflow. This makes overflow behaviour comparable on any server.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import json
import os
import statistics
import sys
import subprocess
import time
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bench.checks import run_checks  # noqa: E402
from bench.setup_task import prepare  # noqa: E402
from harness.agent import Agent  # noqa: E402
from harness.config import Settings  # noqa: E402
from harness.tools.builtin import repair_mojibake  # noqa: E402
from harness.llm import ContextOverflowError, LLMClient, LLMResponse, Usage  # noqa: E402
from harness.metrics import Metrics  # noqa: E402

MODES = {
    "legacy": None,
    "static": dict(tool_mode="static", compaction=False),
    "static+compact": dict(tool_mode="static", compaction=True),
    "dynamic": dict(tool_mode="dynamic", compaction=False),
    "dynamic+compact": dict(tool_mode="dynamic", compaction=True),               # hybrid: masking first, LLM if needed
    "dynamic+mask": dict(tool_mode="dynamic", compaction=True, compaction_strategy="masking"),   # never calls the LLM
    "dynamic+summary": dict(tool_mode="dynamic", compaction=True, compaction_strategy="summary"),  # LLM every time
}
TASK = (ROOT / "bench" / "task.md").read_text(encoding="utf-8")
LEGACY_NOTE = (ROOT / "bench" / "task_legacy_note.md").read_text(encoding="utf-8")


class WindowGuard(LLMClient):
    """Emulates a smaller context window on top of any server."""

    def chat(self, messages, tools=None, **kw) -> LLMResponse:
        r = super().chat(messages, tools, **kw)
        if r.usage.prompt_tokens > self.s.context_window:
            raise ContextOverflowError(f"emulated window: prompt {r.usage.prompt_tokens} > {self.s.context_window}")
        return r


class FakeLLM:
    """--fake: finishes immediately. Only for checking the benchmark pipeline itself."""

    def __init__(self, settings):
        self.s = settings

    def chat(self, messages, tools=None, **kw):
        return LLMResponse("(fake run: no work done)", [], Usage(100, 5, 0, cost=0.0), "stop")


# --------------------------------------------------------------------------- legacy main.py
class _LegacyHTTP:
    """Stands in for the `requests` module inside main.py: records usage, prefix stability, emulated window."""

    def __init__(self, s: Settings, metrics: Metrics, fake: bool):
        import requests
        self._requests, self.s, self.metrics, self.fake = requests, s, metrics, fake
        self.step, self.last_messages, self.overflow = 0, [], False

    def _trace_new_tool_results(self, msgs: list[dict]) -> None:
        """main.py does not expose tool execution; reconstruct it from what it sends next."""
        calls = {tc["id"]: tc for m in msgs if m.get("tool_calls") for tc in m["tool_calls"]}
        for m in msgs[len(self.last_messages):]:
            if m["role"] == "tool":
                tc = calls.get(m.get("tool_call_id"), {}).get("function", {})
                try:
                    args = __import__("json").loads(tc.get("arguments") or "{}")
                except ValueError:
                    args = tc.get("arguments")
                text = str(m["content"])[:20000]
                # main.py decodes cmd.exe's OEM output as ANSI: the model saw mojibake; keep that, add a readable copy
                fixed = repair_mojibake(text)
                self.metrics.event("tool_call", step=self.step, call_id=m.get("tool_call_id"), tool=tc.get("name"),
                                   requested=tc.get("name"), via="native", args=args,
                                   ok=not text.startswith("Error"), text=text,
                                   **({"display_text": fixed} if fixed else {}))

    def post(self, url, json=None, headers=None, **kw):  # noqa: A002 - mirrors requests.post
        self.step += 1
        msgs = copy.deepcopy(json["messages"])
        if self.step == 1:
            self.metrics.event("run_start", task=msgs[-1]["content"], settings={"mode": "legacy", "model": self.s.model, "sandbox": self.s.sandbox,
                                         "sandbox_network": self.s.sandbox_network},
                               system_prompt=msgs[0]["content"], native_tools=[t["function"]["name"] for t in json["tools"]],
                               catalog=[], threshold=0, window=self.s.context_window)
            self.metrics.event("user_message", step=0, text=msgs[-1]["content"], prefetch="")
        self._trace_new_tool_results(msgs)
        self.last_messages = msgs
        self.metrics.event("llm_request", step=self.step, n_messages=len(msgs), tokens_est=0, prefix_stable=True)
        stable, reusable = self.metrics.prefix.check(msgs, json.get("tools"))
        if self.fake:
            return _FakeHTTPResponse(200, {"choices": [{"message": {"content": "(fake)"}}],
                                           "usage": {"prompt_tokens": 100, "completion_tokens": 5, "cost": 0.0}})
        t0 = time.monotonic()
        json = {**json, **self.s.extra}  # same provider options as the harness, for a fair comparison
        r = self._requests.post(url, json=json, headers=headers, timeout=self.s.request_timeout)
        if r.status_code == 200:
            usage = Usage.parse(r.json().get("usage"))
            self.metrics.record_call(self.step, usage, time.monotonic() - t0, prefix_stable=stable,
                                     reusable_prefix_est=reusable, n_messages=len(msgs))
            msg = r.json()["choices"][0]["message"]
            self.metrics.event("assistant", step=self.step, content=msg.get("content") or "",
                               tool_calls=msg.get("tool_calls") or [], finish_reason="")
            if usage.prompt_tokens > self.s.context_window:
                self.overflow = True
                return _FakeHTTPResponse(400, {"error": "emulated window: maximum context length exceeded"})
        return r


class _FakeHTTPResponse:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code}: {self.text}")


class _SandboxSubprocess:
    """Stands in for `subprocess` inside main.py when the run is sandboxed: its shell commands go to the container
    (bash, as main.py's tool description promises) instead of the host's cmd.exe."""
    TimeoutExpired = subprocess.TimeoutExpired

    def __init__(self, box):
        self.box = box

    def run(self, command, shell=True, capture_output=True, text=True, timeout=120, **kw):  # noqa: ARG002
        code, out, err, timed_out = self.box.exec(["bash", "-c", command], timeout)
        if timed_out:
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, code, out, err)


def run_legacy(s: Settings, work: Path, task: str, metrics: Metrics, fake: bool, log_file: Path) -> tuple[str, int, list]:
    import main as legacy  # the original, unmodified file
    http = _LegacyHTTP(s, metrics, fake)
    legacy.requests = http
    box = None
    if s.sandbox == "docker":
        from harness.sandbox import DockerSandbox
        box = DockerSandbox(work, image=s.sandbox_image, network=s.sandbox_network, memory=s.sandbox_memory,
                            cpus=s.sandbox_cpus)
        box.start()
        legacy.subprocess = _SandboxSubprocess(box)
    else:
        legacy.subprocess = subprocess
    legacy.LLM_BASE_URL, legacy.LLM_API_KEY, legacy.LLM_MODEL = s.base_url, s.api_key, s.model
    legacy.LLM_HEADERS = {"Content-Type": "application/json", "Authorization": f"Bearer {s.api_key}"}
    legacy.MAX_TURNS = s.max_steps
    cwd = os.getcwd()
    status = "done"
    with log_file.open("w", encoding="utf-8") as f, contextlib.redirect_stdout(f):
        os.chdir(work)  # main.py runs commands in the current directory
        try:
            legacy.agent_loop(task)
            if http.step >= s.max_steps:
                status = "max_steps"
        except Exception as e:  # noqa: BLE001 - legacy has no error handling: any error ends the run
            status = "context_overflow" if http.overflow else f"crash: {type(e).__name__}"
            print(f"\n[bench] legacy crashed: {e!r}")
        finally:
            os.chdir(cwd)
            if box is not None:
                box.close()
    metrics.event("turn_end", step=http.step, status=status, final="", steps=http.step, metrics=metrics.summary())
    return status, http.step, http.last_messages


# --------------------------------------------------------------------------- runner
def run_one(mode: str, i: int, base: Settings, out: Path, fake: bool) -> dict:
    run_dir = out / mode / f"run{i}"
    work = prepare(run_dir / "work")
    metrics = Metrics(run_dir)
    t0 = time.monotonic()
    if mode == "legacy":
        status, steps, msgs = run_legacy(base, work, TASK + LEGACY_NOTE, metrics, fake, run_dir / "legacy_stdout.txt")
        metrics.save(msgs)
    else:
        cfg = run_dir / "mcp.json"
        cfg.write_text(json.dumps({"servers": {"tracker": {
            "command": "python", "args": [str(ROOT / "mcp_servers" / "tracker.py"), str(work / ".tracker" / "issues.json")]}}}))
        s = replace(base, workdir=str(work), mcp_config=str(cfg), **MODES[mode])
        llm = FakeLLM(s) if fake else WindowGuard(s)
        agent = Agent(s, llm=llm, metrics=metrics)
        try:
            res = agent.run(TASK)
        finally:
            agent.close()
        status, steps = res.status, res.steps
    checks = run_checks(work, base)
    metrics.event("checks", checks=checks, score=round(sum(checks.values()) / len(checks), 3),
                  success=all(checks.values()))
    result = {"mode": mode, "run": i, "status": status, "steps": steps,
              "score": round(sum(checks.values()) / len(checks), 3), "success": all(checks.values()),
              "checks": checks, **metrics.summary(), "wall_time_s": round(time.monotonic() - t0, 1)}
    (run_dir / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def _money(values: list) -> str:
    known = [v for v in values if v is not None]
    return f"{statistics.fmean(known):.4f}" if known else "n/a"


def aggregate(results: list[dict]) -> str:
    mean = lambda xs: statistics.fmean(xs) if xs else 0.0  # noqa: E731
    cols = ["runs", "success", "score", "steps", "cost_usd", "prompt_tok", "completion_tok", "cached_tok(server)",
            "reusable_prefix(est)", "prefix_breaks", "compactions", "compactions_llm", "peak_prompt", "tool_errors", "wall_s", "statuses"]
    lines = ["| mode | " + " | ".join(cols) + " |", "|" + "---|" * (len(cols) + 1)]
    for mode in MODES:
        rs = [r for r in results if r["mode"] == mode]
        if not rs:
            continue
        statuses = {}
        for r in rs:
            statuses[r["status"]] = statuses.get(r["status"], 0) + 1
        row = [len(rs), f"{sum(r['success'] for r in rs)}/{len(rs)}", f"{mean([r['score'] for r in rs]):.2f}",
               f"{mean([r['steps'] for r in rs]):.0f}", _money([r.get("cost_usd") for r in rs]),
               f"{mean([r['prompt_tokens'] for r in rs]):,.0f}",
               f"{mean([r['completion_tokens'] for r in rs]):,.0f}", f"{mean([r['cached_tokens_reported'] for r in rs]):,.0f}",
               f"{mean([r['reusable_prefix_tokens_est'] for r in rs]):,.0f}", f"{mean([r['prefix_breaks'] for r in rs]):.1f}",
               f"{mean([r['compactions'] for r in rs]):.1f}", f"{mean([r.get('compactions_llm', 0) for r in rs]):.1f}",
               f"{mean([r['peak_prompt_tokens'] for r in rs]):,.0f}",
               f"{mean([r['tool_errors'] for r in rs]):.1f}", f"{mean([r['wall_time_s'] for r in rs]):.0f}",
               ", ".join(f"{k}:{v}" for k, v in statuses.items())]
        lines.append(f"| {mode} | " + " | ".join(map(str, row)) + " |")
    costs = [r.get("cost_usd") for r in results if r.get("cost_usd") is not None]
    if costs:
        lines += ["", f"Total cost: ${sum(costs):.4f} ({len(costs)} of {len(results)} runs report cost; cost_usd column = mean per run)"]
    checks = sorted({c for r in results for c in r["checks"]})
    lines += ["", "Per-check pass rate:", "", "| check | " + " | ".join(m for m in MODES if any(r["mode"] == m for r in results)) + " |",
              "|---|" + "---|" * len({r["mode"] for r in results})]
    for c in checks:
        cells = []
        for m in MODES:
            rs = [r for r in results if r["mode"] == m]
            if rs:
                cells.append(f"{sum(r['checks'].get(c, False) for r in rs)}/{len(rs)}")
        lines.append(f"| {c} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def load_results(out: Path) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out.glob("*/run*/result.json"))]


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--modes", default=",".join(MODES))
    ap.add_argument("--repeats", type=int, default=3)
    # 16k: the task peaks at ~15-19k tokens, so modes without compaction hit the limit and +compact modes compact
    ap.add_argument("--context-window", type=int, default=16384)
    ap.add_argument("--max-steps", type=int, default=100)
    ap.add_argument("--out", default=str(ROOT / "runs" / "bench"))
    ap.add_argument("--fake", action="store_true", help="no LLM: validate the pipeline only")
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)
    out = Path(a.out).resolve()  # legacy mode chdirs into the workspace: relative paths would break
    # tools and legacy shell must find the same python (with pytest) as the harness
    os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")

    if not a.report_only:
        base = Settings.from_env(ROOT / ".env", context_window=a.context_window, max_steps=a.max_steps,
                                 verbose=not a.quiet)
        modes = [m.strip() for m in a.modes.split(",") if m.strip()]
        unknown = set(modes) - set(MODES)
        if unknown:
            ap.error(f"unknown modes: {unknown}")
        for i in range(1, a.repeats + 1):        # interleave modes so server load drifts affect all equally
            for mode in modes:
                print(f"\n##### {mode} run {i}/{a.repeats}", flush=True)
                r = run_one(mode, i, base, out, a.fake)
                print(f"##### {mode} run {i}: status={r['status']} score={r['score']} "
                      f"prompt_tokens={r['prompt_tokens']:,} steps={r['steps']}", flush=True)
    results = load_results(out)
    table = aggregate(results)
    (out / "results.md").write_text(table + "\n", encoding="utf-8")
    (out / "results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    print("\n" + table)
    return 0


if __name__ == "__main__":
    sys.exit(main())
