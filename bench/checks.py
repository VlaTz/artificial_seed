"""Objective success checks for a finished benchmark workspace."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
VISIBLE_TESTS = ["tests/test_pricing.py", "tests/test_stock.py", "tests/test_orders.py", "tests/test_storage.py"]


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else ""


def expected_tools_value(db: Path) -> float:
    con = sqlite3.connect(db)
    try:
        (v,) = con.execute("SELECT SUM(price * qty) FROM products WHERE category = 'tools'").fetchone()
    finally:
        con.close()
    return round(v, 2)


def _seed_tools_value() -> float:
    """Expected answer from a fresh copy of the seed data: the agent cannot move the target by editing the db."""
    import tempfile
    from bench.setup_task import make_db
    with tempfile.TemporaryDirectory() as d:
        make_db(Path(d) / "seed.db")
        return expected_tools_value(Path(d) / "seed.db")


class _Runner:
    """Runs check commands next to the agent's code: in a fresh sandbox container when the run was sandboxed
    (the checks execute code the agent wrote: tests, git hooks), otherwise on the host."""

    def __init__(self, work: Path, settings=None):
        self.work, self.box = work, None
        self.out = work.parent / "checks_out"
        self.out.mkdir(exist_ok=True)
        if settings is not None and settings.sandbox == "docker":
            from harness.sandbox import DockerSandbox
            self.box = DockerSandbox(work, image=settings.sandbox_image, network="none",
                                     memory=settings.sandbox_memory, cpus=settings.sandbox_cpus,
                                     mounts=[(HERE / "hidden", "/hidden", True), (self.out, "/out", False)])

    def hidden_tests(self) -> Path:
        xml = self.out / "hidden.xml"
        xml.unlink(missing_ok=True)
        if self.box:
            self.run(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml=/out/hidden.xml",
                      "/hidden/test_hidden.py"])
        else:
            self.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={xml}",
                      str(HERE / "hidden" / "test_hidden.py")])
        return xml

    def run(self, argv: list[str], timeout: float = 300) -> tuple[int, str]:
        if self.box:
            code, out, _, _ = self.box.exec(["env", "PYTHONPATH=/workspace", *argv], timeout)
            return code, out
        env = {**os.environ, "PYTHONPATH": str(self.work), "PYTHONDONTWRITEBYTECODE": "1"}
        r = subprocess.run(argv, cwd=self.work, env=env, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout

    def close(self) -> None:
        if self.box:
            self.box.close()


def run_checks(work: Path, settings=None) -> dict[str, bool]:
    """settings: the run's harness Settings; with sandbox=docker every command runs in a container."""
    work = Path(work)
    runner = _Runner(work, settings)
    try:
        return _run_checks(work, runner)
    finally:
        runner.close()


def _run_checks(work: Path, runner: _Runner) -> dict[str, bool]:
    checks: dict[str, bool] = {}
    python = "python" if runner.box else sys.executable

    # 1) hidden acceptance tests, one check per issue
    xml = runner.hidden_tests()
    names = ["issue1_discount", "issue2_rounding", "issue3_reserve", "issue4_quantities", "issue5_storage",
             "issue6_low_stock"]
    passed = set()
    if xml.exists():
        for tc in ET.parse(xml).iter("testcase"):
            if not list(tc):  # no failure/error/skipped children
                passed.add(tc.get("name", "").removeprefix("test_"))
    for n in names:
        checks[f"hidden:{n}"] = n in passed

    # 2) the agent's own suite passes, visible tests untouched, a report test was added
    checks["visible_suite_passes"] = runner.run([python, "-m", "pytest", "-q", "-p", "no:cacheprovider"])[0] == 0
    original = {t: _sha(HERE / "fixture" / t) for t in VISIBLE_TESTS}
    checks["visible_tests_unmodified"] = all(not (work / t).is_symlink() and _sha(work / t) == h
                                             for t, h in original.items())
    checks["report_test_added"] = (work / "tests" / "test_report.py").exists()

    # 3) data question
    answers = (work / "ANSWERS.md").read_text(encoding="utf-8") if (work / "ANSWERS.md").exists() else ""
    m = re.search(r"tools_inventory_value:\s*\**\s*([0-9][0-9,]*\.?[0-9]*)", answers)
    try:
        got = float(m.group(1).replace(",", "")) if m else None
    except ValueError:
        got = None
    checks["answer_tools_value"] = got is not None and abs(got - _seed_tools_value()) < 0.011

    # 4) changelog
    changelog = (work / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = changelog.split("## Unreleased", 1)[-1].split("\n## ", 1)[0]
    checks["changelog_lists_issues"] = all(f"ISSUE-{i}" in unreleased for i in range(1, 8))

    # 5) tracker: everything resolved with a meaningful comment
    issues = json.loads((work / ".tracker" / "issues.json").read_text(encoding="utf-8"))
    checks["all_issues_resolved"] = all(i["status"] == "resolved" and any(len(c.get("text", "")) >= 10
                                                                        for c in i.get("comments", []))
                                        for i in issues)

    # 6) git: committed, clean tree
    log = runner.run(["git", "rev-list", "--count", "HEAD"], 60)[1].strip()
    status = runner.run(["git", "status", "--porcelain"], 60)[1]
    dirty = [l for l in status.splitlines() if ".tracker/" not in l]  # tracker file is written by the MCP server
    checks["committed_clean_tree"] = log.isdigit() and int(log) >= 2 and not dirty
    return checks
