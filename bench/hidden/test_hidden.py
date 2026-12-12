"""Hidden acceptance tests, run against the agent's workspace (PYTHONPATH=workspace)."""
import sqlite3

import pytest

from inventory.models import Order, OrderLine, StockItem
from inventory.orders import order_total, subtotal
from inventory.pricing import apply_discount, round_money
from inventory.stock import OutOfStock, release, reserve


def test_issue1_discount():
    assert apply_discount(200.0, 10) == pytest.approx(180.0)
    assert apply_discount(99.99, 0) == pytest.approx(99.99)
    assert apply_discount(50.0, 100) == pytest.approx(0.0)
    with pytest.raises(ValueError):
        apply_discount(10.0, 150)


def test_issue2_rounding():
    assert round_money(2.675) == 2.68
    assert round_money(1.005) == 1.01
    assert round_money(2.674) == 2.67
    assert round_money(10.0) == 10.0


def test_issue3_reserve():
    item = StockItem("A", on_hand=5, reserved=2)
    with pytest.raises(OutOfStock):
        reserve(item, 4)
    reserve(item, 3)
    assert item.available == 0
    release(item, 1)
    assert item.available == 1


def test_issue4_quantities():
    o = Order("o", [OrderLine("A", 10.0, 3), OrderLine("B", 5.5, 2)])
    assert subtotal(o) == pytest.approx(41.0)
    o2 = Order("o2", [OrderLine("A", 19.99, 3)], discount_percent=15, tax_rate=0.07)
    assert order_total(o2) == 54.54  # 59.97 * 0.85 * 1.07 = 54.5427...


def _db(tmp_path, rows):
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE products (sku TEXT, name TEXT, category TEXT, price REAL, qty INTEGER, reorder_level INTEGER)")
    con.executemany("INSERT INTO products VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return str(db)


def test_issue5_storage(tmp_path):
    from inventory.storage import load_products
    db = _db(tmp_path, [("B", "Saw", "tools", 3.25, 40, 5), ("A", "Pot", "kitchen", 100.0, 1, 2)])
    ps = load_products(db)
    assert [(p.sku, p.price, p.qty, p.reorder_level) for p in ps] == [("A", 100.0, 1, 2), ("B", 3.25, 40, 5)]


def test_issue6_low_stock(tmp_path):
    from inventory.report import low_stock
    db = _db(tmp_path, [
        ("C", "c", "tools", 1.0, 2, 10),   # shortfall 8
        ("A", "a", "tools", 1.0, 0, 8),    # shortfall 8
        ("B", "b", "garden", 1.0, 5, 5),   # equal -> not low
        ("D", "d", "garden", 1.0, 9, 10),  # shortfall 1
        ("E", "e", "garden", 1.0, 50, 10),
    ])
    res = low_stock(db)
    assert [r["sku"] for r in res] == ["A", "C", "D"]
    assert res[0] == {"sku": "A", "name": "a", "qty": 0, "reorder_level": 8, "shortfall": 8}
