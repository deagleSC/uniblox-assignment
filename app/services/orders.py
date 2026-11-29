from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import errors, money, schemas


async def get_order(conn: AsyncConnection, order_id: UUID) -> schemas.Order:
    """Orders are rendered purely from their own snapshot rows, never from live product data."""
    o = (
        await conn.execute(text("SELECT * FROM orders WHERE id = :id"), {"id": order_id})
    ).one_or_none()
    if o is None:
        raise errors.OrderNotFound()
    rows = await conn.execute(
        text("SELECT * FROM order_items WHERE order_id = :id ORDER BY product_id"),
        {"id": order_id},
    )
    items = [
        schemas.OrderLine(
            product_id=r.product_id, name=r.product_name, quantity=r.quantity,
            unit_price_cents=r.unit_price_cents, unit_price=money.fmt(r.unit_price_cents),
            line_total_cents=r.line_total_cents, line_total=money.fmt(r.line_total_cents),
        )
        for r in rows
    ]
    return schemas.Order(
        id=o.id, cart_id=o.cart_id, status=o.status, currency=money.CURRENCY, items=items,
        subtotal_cents=o.subtotal_cents, subtotal=money.fmt(o.subtotal_cents),
        coupon_code=o.coupon_code, discount_percent=o.discount_percent,
        discount_cents=o.discount_cents, discount=money.fmt(o.discount_cents),
        total_cents=o.total_cents, total=money.fmt(o.total_cents), created_at=o.created_at,
    )
