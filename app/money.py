"""Money rules. All amounts are integer minor units (cents); floats never touch money.

Rounding rule: a percentage discount is floored to the cent (never over-discounts) and
capped at the subtotal, so an order total can never be negative.
"""

from decimal import Decimal

CURRENCY = "USD"


def line_total(unit_price_cents: int, quantity: int) -> int:
    return unit_price_cents * quantity


def percent_discount(subtotal_cents: int, percent_off: int) -> int:
    if subtotal_cents < 0:
        raise ValueError("subtotal must be non-negative")
    if not 0 <= percent_off <= 100:
        raise ValueError("percent_off must be within 0..100")
    return min(subtotal_cents, subtotal_cents * percent_off // 100)


def fmt(cents: int) -> str:
    """Display string for an amount, e.g. 1999 -> '19.99'. Exact: Decimal, not float."""
    return str((Decimal(cents) / Decimal(100)).quantize(Decimal("0.01")))
