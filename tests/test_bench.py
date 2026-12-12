"""The benchmark is solvable: a reference solution passes every check; the untouched fixture fails them."""
import json
import os
import subprocess
import sys

import pytest

from harness.config import Settings
from harness.sandbox import docker_available

from bench.checks import expected_tools_value, run_checks
from bench.setup_task import git, prepare

REPORT = '''from .storage import load_products


def low_stock(db_path: str) -> list[dict]:
    rows = [{"sku": p.sku, "name": p.name, "qty": p.qty, "reorder_level": p.reorder_level,
             "shortfall": p.reorder_level - p.qty} for p in load_products(db_path) if p.qty < p.reorder_level]
    return sorted(rows, key=lambda r: (-r["shortfall"], r["sku"]))
'''


def fix(path, old, new):
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new), encoding="utf-8")


DOCKER = pytest.mark.skipif(not docker_available(), reason="Docker is not available")


@pytest.mark.parametrize("sandbox", ["none", pytest.param("docker", marks=DOCKER)])
def test_reference_solution_passes_all_checks(tmp_path, monkeypatch, sandbox):
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
    s = Settings(sandbox=sandbox)
    w = prepare(tmp_path / "work")
    untouched = run_checks(w, s)
    assert sum(untouched.values()) <= 1

    inv = w / "inventory"
    fix(inv / "pricing.py", "return price * percent / 100", "return price * (1 - percent / 100)")
    fix(inv / "pricing.py", "return int(value * 100) / 100",
        'return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))')
    fix(inv / "stock.py", "item.available + 1", "item.available")
    fix(inv / "orders.py", "line.unit_price for", "line.unit_price * line.quantity for")
    fix(inv / "storage.py", "Product(sku, name, category, qty, price, reorder)", "Product(sku, name, category, price, qty, reorder)")
    (inv / "report.py").write_text(REPORT, encoding="utf-8")
    (w / "tests" / "test_report.py").write_text("def test_placeholder():\n    assert True\n", encoding="utf-8")
    (w / "ANSWERS.md").write_text(f"tools_inventory_value: {expected_tools_value(w / 'data' / 'inventory.db'):.2f}\n")
    fix(w / "CHANGELOG.md", "## Unreleased\n", "## Unreleased\n" + "".join(f"- Fixed ISSUE-{i}\n" for i in range(1, 8)))
    issues_file = w / ".tracker" / "issues.json"
    issues = json.loads(issues_file.read_text())
    for i in issues:
        i["status"] = "resolved"
        i["comments"].append({"at": "now", "text": "root cause fixed, see commit"})
    issues_file.write_text(json.dumps(issues))
    subprocess.run(["git", "add", "-A"], cwd=w, check=True)
    git(w, "commit", "-q", "-m", "Resolve all issues")

    checks = run_checks(w, s)
    assert all(checks.values()), {k: v for k, v in checks.items() if not v}
    from bench.info import CHECK_INFO, MODE_INFO
    from bench.run import MODES
    assert set(CHECK_INFO) == set(checks) and set(MODE_INFO) == set(MODES)  # UI descriptions stay complete
