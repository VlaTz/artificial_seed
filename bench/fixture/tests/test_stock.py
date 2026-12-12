import pytest

from inventory.models import StockItem
from inventory.stock import OutOfStock, reserve


def test_reserve_all_available():
    item = reserve(StockItem("A", on_hand=5), 5)
    assert item.available == 0


def test_cannot_over_reserve():
    with pytest.raises(OutOfStock):
        reserve(StockItem("A", on_hand=5), 6)
