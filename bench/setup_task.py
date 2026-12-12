"""Prepares one benchmark workspace: fixture copy, SQLite data, tracker issues, git repo."""
from __future__ import annotations

import json
import random
import shutil
import sqlite3
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "fixture"

ISSUES = [
    ("ISSUE-1", "Discounted price is wrong",
     "apply_discount(200.0, 10) returns 20.0. A 10% discount on 200.00 must give 180.00."),
    ("ISSUE-2", "Totals are off by one cent",
     "Money must be rounded to cents half-up: 2.675 -> 2.68 and 1.005 -> 1.01, but we get 2.67 and 1.0. "
     "Beware of binary floating point (2.675 is stored as 2.67499999...)."),
    ("ISSUE-3", "Can reserve more items than available",
     "With on_hand=5 and nothing reserved we were able to reserve 6 units. A reservation must never exceed "
     "the available quantity (on_hand - reserved); OutOfStock must be raised instead."),
    ("ISSUE-4", "Order total ignores quantities",
     "An order with 3 x 10.00 and 2 x 5.50 is priced as if every line had quantity 1. "
     "Subtotal must be sum(unit_price * quantity)."),
    ("ISSUE-5", "Products from the database have price and quantity swapped",
     "storage.get_product() returns price=7, qty=12.5 for a row with price 12.5 and qty 7."),
    ("ISSUE-6", "Feature: low stock report",
     "Implement inventory.report.low_stock(db_path) -> list[dict]. Return one dict per product whose qty is "
     "strictly below its reorder_level, with keys: sku, name, qty, reorder_level, shortfall "
     "(shortfall = reorder_level - qty). Sort by shortfall descending, then by sku ascending. "
     "Products with qty == reorder_level are NOT low stock. Add a test for it in tests/test_report.py."),
    ("ISSUE-7", "Question from finance: inventory value of tools",
     "What is the total inventory value (sum of price * qty) of all products in category 'tools' in "
     "data/inventory.db? Round to 2 decimals and write it to ANSWERS.md as a line "
     "`tools_inventory_value: <number>` (for example `tools_inventory_value: 1234.56`)."),
    ("ISSUE-8", "Changelog",
     "Add one bullet per fixed issue (ISSUE-1 .. ISSUE-7, with the id in the text) under '## Unreleased' in CHANGELOG.md."),
]


def make_db(path: Path, seed: int = 7) -> None:
    rnd = random.Random(seed)
    words = ["Hammer", "Wrench", "Drill", "Saw", "Pliers", "Rake", "Hose", "Shovel", "Pot", "Pan", "Knife",
             "Kettle", "Ladder", "Tape", "Level", "Clamp", "Trowel", "Sprayer", "Grater", "Whisk"]
    cats = ["tools", "garden", "kitchen"]
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE products (sku TEXT PRIMARY KEY, name TEXT, category TEXT, price REAL, "
                "qty INTEGER, reorder_level INTEGER)")
    rows = []
    for i in range(1, 61):
        rows.append((f"SKU-{i:03d}", f"{rnd.choice(words)} {rnd.randint(1, 99)}", cats[i % 3],
                     round(rnd.uniform(2, 300), 2), rnd.randint(0, 60), rnd.randint(5, 40)))
    con.executemany("INSERT INTO products VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=bench", "-c", "user.email=bench@localhost", *args],
                          cwd=cwd, capture_output=True, text=True, check=True).stdout


def prepare(workdir: Path) -> Path:
    if workdir.exists():
        shutil.rmtree(workdir)
    shutil.copytree(FIXTURE, workdir, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    make_db(workdir / "data" / "inventory.db")
    tracker = workdir / ".tracker" / "issues.json"
    tracker.parent.mkdir(parents=True)
    tracker.write_text(json.dumps([{"id": i, "title": t, "body": b, "status": "open", "comments": []}
                                   for i, t, b in ISSUES], indent=2), encoding="utf-8")
    git(workdir, "init", "-q")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "Initial import")
    return workdir
