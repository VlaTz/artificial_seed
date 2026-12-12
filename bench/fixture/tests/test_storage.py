import sqlite3

from inventory.storage import get_product


def test_load_product(tmp_path):
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE products (sku TEXT, name TEXT, category TEXT, price REAL, qty INTEGER, reorder_level INTEGER)")
    con.execute("INSERT INTO products VALUES ('X1', 'Hammer', 'tools', 12.5, 7, 3)")
    con.commit()
    con.close()
    p = get_product(str(db), "X1")
    assert (p.price, p.qty) == (12.5, 7)
