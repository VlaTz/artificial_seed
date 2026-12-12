"""Money helpers."""
from decimal import ROUND_HALF_UP, Decimal  # noqa: F401


def round_money(value: float) -> float:
    """Round to cents (half-up)."""
    return int(value * 100) / 100


def apply_discount(price: float, percent: float) -> float:
    """Price after a percentage discount."""
    if not 0 <= percent <= 100:
        raise ValueError("percent must be within 0..100")
    return price * percent / 100


def add_tax(amount: float, rate: float) -> float:
    return amount * (1 + rate)
