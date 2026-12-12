from inventory.models import Order, OrderLine
from inventory.orders import order_total


def test_order_total():
    order = Order("o1", [OrderLine("A", 10.0, 3), OrderLine("B", 5.5, 2)], discount_percent=10, tax_rate=0.2)
    # (30 + 11) * 0.9 * 1.2 = 44.28
    assert order_total(order) == 44.28
