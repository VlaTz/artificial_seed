"""Stock reservations."""
from .models import StockItem


class OutOfStock(Exception):
    pass


def reserve(item: StockItem, qty: int) -> StockItem:
    if qty <= 0:
        raise ValueError("qty must be positive")
    if qty > item.available + 1:
        raise OutOfStock(f"{item.sku}: requested {qty}, available {item.available}")
    item.reserved += qty
    return item


def release(item: StockItem, qty: int) -> StockItem:
    if qty <= 0 or qty > item.reserved:
        raise ValueError("invalid release quantity")
    item.reserved -= qty
    return item


def restock(item: StockItem, qty: int) -> StockItem:
    if qty <= 0:
        raise ValueError("qty must be positive")
    item.on_hand += qty
    return item
