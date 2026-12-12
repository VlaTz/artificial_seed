"""CLI: python -m harness "task" [--workdir DIR] [--tool-mode dynamic|static] [--no-compaction] ..."""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from pathlib import Path

from .agent import Agent
from .config import Settings
from .metrics import Metrics


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except AttributeError:
            pass
    ap = argparse.ArgumentParser(prog="harness", description=__doc__)
    ap.add_argument("task", nargs="*", help="task for the agent (or --task-file)")
    ap.add_argument("--task-file")
    ap.add_argument("--workdir")
    ap.add_argument("--tool-mode", choices=["dynamic", "static"])
    ap.add_argument("--no-compaction", action="store_true")
    ap.add_argument("--context-window", type=int)
    ap.add_argument("--max-steps", type=int)
    ap.add_argument("--mcp-config")
    ap.add_argument("--run-dir", help="where to save metrics/transcript (default runs/<timestamp>)")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)

    task = Path(a.task_file).read_text(encoding="utf-8") if a.task_file else " ".join(a.task)
    if not task.strip():
        ap.error("no task given")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    s = Settings.from_env(workdir=a.workdir, tool_mode=a.tool_mode, context_window=a.context_window,
                          max_steps=a.max_steps, mcp_config=a.mcp_config,
                          compaction=False if a.no_compaction else None, verbose=False if a.quiet else None)
    run_dir = a.run_dir or Path(s.log_dir) / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        agent = Agent(s, metrics=Metrics(run_dir))
    except RuntimeError as e:  # SandboxError: no Docker, image build failed...
        print(f"error: {e}", file=sys.stderr)
        return 2
    try:
        result = agent.run(task)
    finally:
        agent.close()
    print(f"\nstatus={result.status} steps={result.steps} run_dir={run_dir}")
    return 0 if result.status == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
