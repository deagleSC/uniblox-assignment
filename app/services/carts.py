"""Cart operations.

Every mutation first takes `SELECT … FOR UPDATE` on the cart row and requires status OPEN.
Checkout takes the same lock, so a mutation and a checkout on one cart are serialized:
an item is either in the order or the mutation is rejected with CART_NOT_OPEN (I11).

Stock checks here are advisory (no product lock, no reservation). Checkout is authoritative.
"""

import uuid
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import errors, money, schemas
from app.schemas import MAX_LINE_QUANTITY


async def create_cart(conn: AsyncConnection) -> UUID:
    cart_id = uuid.uuid4()
    await conn.execute(text("INSERT INTO carts (id) VALUES (:id)"), {"id": cart_id})
    return cart_id


async def lock_cart(conn: AsyncConnection, cart_id: UUID) -> str:
    """Lock the cart row for the rest of the transaction and return its status."""
    status = (
        await conn.execute(
            text("SELECT status FROM carts WHERE id = :id FOR UPDATE"), {"id": cart_id}
        )
    ).scalar()
    if status is None:
        raise errors.CartNotFound()
    return status


async def _lock_open_cart(conn: AsyncConnection, cart_id: UUID) -> None:
    if await lock_cart(conn, cart_id) != "OPEN":
        raise errors.CartNotOpen("Checked-out carts cannot be modified.")


async def _product_stock(conn: AsyncConnection, product_id: str) -> int:
    stock = (
        await conn.execute(text("SELECT stock FROM products WHERE id = :id"), {"id": product_id})
    ).scalar()
    if stock is None:
        raise errors.ProductNotFound(f"Product '{product_id}' does not exist.")
    return stock


def _check_quantity(product_id: str, quantity: int, stock: int) -> None:
    if quantity > MAX_LINE_QUANTITY:
        raise errors.ValidationFailed(
            f"A cart line may hold at most {MAX_LINE_QUANTITY} units.",
            errors=[{"product_id": product_id, "requested": quantity, "max": MAX_LINE_QUANTITY}],
        )
    if quantity > stock:
        raise errors.InsufficientInventory(
            "Requested quantity exceeds available stock.",
            errors=[{"product_id": product_id, "requested": quantity, "available": stock}],
        )


async def add_item(conn: AsyncConnection, cart_id: UUID, product_id: str, quantity: int) -> None:
    """Add `quantity` units; an existing line is incremented.

    Read-then-write is safe here because the cart row lock serializes all mutations of
    this cart's lines.
    """
    await _lock_open_cart(conn, cart_id)
    stock = await _product_stock(conn, product_id)
    current = (
        await conn.execute(
            text("SELECT quantity FROM cart_items WHERE cart_id = :c AND product_id = :p"),
            {"c": cart_id, "p": product_id},
        )
    ).scalar() or 0
    new_quantity = current + quantity
    _check_quantity(product_id, new_quantity, stock)
    await conn.execute(
        text(
            "INSERT INTO cart_items (cart_id, product_id, quantity) VALUES (:c, :p, :q) "
            "ON CONFLICT (cart_id, product_id) DO UPDATE SET quantity = EXCLUDED.quantity"
        ),
        {"c": cart_id, "p": product_id, "q": new_quantity},
    )


async def set_quantity(
    conn: AsyncConnection, cart_id: UUID, product_id: str, quantity: int
) -> None:
    await _lock_open_cart(conn, cart_id)
    exists = (
        await conn.execute(
            text("SELECT 1 FROM cart_items WHERE cart_id = :c AND product_id = :p"),
            {"c": cart_id, "p": product_id},
        )
    ).scalar()
    if not exists:
        raise errors.CartItemNotFound(f"Product '{product_id}' is not in this cart.")
    _check_quantity(product_id, quantity, await _product_stock(conn, product_id))
    await conn.execute(
        text("UPDATE cart_items SET quantity = :q WHERE cart_id = :c AND product_id = :p"),
        {"c": cart_id, "p": product_id, "q": quantity},
    )


async def remove_item(conn: AsyncConnection, cart_id: UUID, product_id: str) -> None:
    await _lock_open_cart(conn, cart_id)
    deleted = (
        await conn.execute(
            text("DELETE FROM cart_items WHERE cart_id = :c AND product_id = :p RETURNING 1"),
            {"c": cart_id, "p": product_id},
        )
    ).scalar()
    if not deleted:
        raise errors.CartItemNotFound(f"Product '{product_id}' is not in this cart.")


async def get_cart(conn: AsyncConnection, cart_id: UUID) -> schemas.Cart:
    """Cart view with *live* prices and stock (prices are not locked at add time)."""
    cart = (
        await conn.execute(
            text(
                "SELECT c.id, c.status, c.created_at, o.id AS order_id "
                "FROM carts c LEFT JOIN orders o ON o.cart_id = c.id WHERE c.id = :id"
            ),
            {"id": cart_id},
        )
    ).one_or_none()
    if cart is None:
        raise errors.CartNotFound()
    rows = await conn.execute(
        text(
            "SELECT ci.product_id, p.name, ci.quantity, p.price_cents, p.stock "
            "FROM cart_items ci JOIN products p ON p.id = ci.product_id "
            "WHERE ci.cart_id = :id ORDER BY ci.added_at, ci.product_id"
        ),
        {"id": cart_id},
    )
    lines = []
    for r in rows:
        total = money.line_total(r.price_cents, r.quantity)
        lines.append(
            schemas.CartLine(
                product_id=r.product_id, name=r.name, quantity=r.quantity,
                unit_price_cents=r.price_cents, unit_price=money.fmt(r.price_cents),
                line_total_cents=total, line_total=money.fmt(total),
                available=r.stock, insufficient_stock=r.quantity > r.stock,
            )
        )
    subtotal = sum(line.line_total_cents for line in lines)
    return schemas.Cart(
        id=cart.id, status=cart.status, order_id=cart.order_id, currency=money.CURRENCY,
        items=lines, item_count=sum(line.quantity for line in lines),
        subtotal_cents=subtotal, subtotal=money.fmt(subtotal), created_at=cart.created_at,
    )
