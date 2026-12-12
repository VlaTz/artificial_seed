"""Order totals: subtotal -> discount -> tax -> rounding."""
from .models import Order
from .pricing import add_tax, apply_discount, round_money


def subtotal(order: Order) -> float:
    return sum(line.unit_price for line in order.lines)


def order_total(order: Order) -> float:
    amount = apply_discount(subtotal(order), order.discount_percent)
    return round_money(add_tax(amount, order.tax_rate))
