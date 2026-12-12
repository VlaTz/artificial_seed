"""SQLite persistence."""
import sqlite3

from .models import Product


def load_products(db_path: str) -> list[Product]:
    con = sqlite3.connect(db_path)
    try:
        rows = con.execute(
            "SELECT sku, name, category, price, qty, reorder_level FROM products ORDER BY sku"
        ).fetchall()
    finally:
        con.close()
    return [Product(sku, name, category, qty, price, reorder) for sku, name, category, price, qty, reorder in rows]


def get_product(db_path: str, sku: str) -> Product | None:
    for p in load_products(db_path):
        if p.sku == sku:
            return p
    return None
