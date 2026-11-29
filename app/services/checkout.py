"""Checkout: the one place where inventory, coupons, orders and idempotency meet.

Everything happens in ONE transaction at READ COMMITTED with explicit row locks, so a
checkout either applies all of its effects or none of them (I5). Locks are always taken
in the same global order — cart → products (sorted by id) → coupon — so two checkouts
can block each other but never deadlock.

Idempotency: the response is stored in `idempotency_keys` inside the same transaction
as the order. A committed checkout therefore always has a replayable response, and a
failed one leaves nothing behind (the client may retry it with the same key).
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app import errors, money, schemas
from app.services import coupons
from app.services.carts import lock_cart
from app.services.orders import get_order


@dataclass(frozen=True)
class CheckoutResult:
    status: int
    order_id: UUID
    body: str  # exact serialized JSON; replays return these same bytes
    replayed: bool


def request_fingerprint(cart_id: UUID, body: schemas.CheckoutRequest) -> str:
    """Identity of a checkout request: same cart + same semantic body => same fingerprint.

    Coupon codes are case-insensitive, so they are normalized before hashing; otherwise a
    retry that only changed the code's case would be misreported as key reuse.
    """
    fields = body.model_dump()
    if fields["coupon_code"] is not None:
        fields["coupon_code"] = coupons.normalize_code(fields["coupon_code"])
    canonical = json.dumps({"cart_id": str(cart_id), "body": fields}, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def _replay(conn: AsyncConnection, key: str, fingerprint: str) -> CheckoutResult | None:
    row = (
        await conn.execute(
            text("SELECT request_hash, response_status, response_body, order_id "
                 "FROM idempotency_keys WHERE key = :k"),
            {"k": key},
        )
    ).one_or_none()
    if row is None:
        return None
    if row.request_hash != fingerprint:
        raise errors.IdempotencyKeyReused(
            "This Idempotency-Key was used for a different cart or request body."
        )
    return CheckoutResult(row.response_status, row.order_id, row.response_body, replayed=True)


def _is_idempotency_key_conflict(exc: IntegrityError) -> bool:
    cause = getattr(exc.orig, "__cause__", None)
    return getattr(cause, "constraint_name", None) == "idempotency_keys_pkey"


async def checkout(
    engine: AsyncEngine, cart_id: UUID, key: str, body: schemas.CheckoutRequest
) -> CheckoutResult:
    fingerprint = request_fingerprint(cart_id, body)
    try:
        async with engine.begin() as conn:
            return await _checkout_tx(conn, cart_id, key, fingerprint, body)
    except IntegrityError as exc:
        # Same key raced on a *different* cart and the other request committed first.
        # Our transaction is rolled back; report what the key is now bound to.
        if not _is_idempotency_key_conflict(exc):
            raise
        async with engine.connect() as conn:
            result = await _replay(conn, key, fingerprint)
        if result is None:  # pragma: no cover - the conflicting row must exist
            raise
        return result


async def _checkout_tx(
    conn: AsyncConnection, cart_id: UUID, key: str, fingerprint: str,
    body: schemas.CheckoutRequest,
) -> CheckoutResult:
    # 1. Fast path: this key already produced a committed response.
    if replay := await _replay(conn, key, fingerprint):
        return replay

    # 2. Lock the cart. Concurrent checkouts of the same cart queue here.
    if await lock_cart(conn, cart_id) == "CHECKED_OUT":
        # A same-key request may have committed while we waited for the lock.
        if replay := await _replay(conn, key, fingerprint):
            return replay
        order_id = (
            await conn.execute(text("SELECT id FROM orders WHERE cart_id = :c"), {"c": cart_id})
        ).scalar()
        raise errors.CartAlreadyCheckedOut(
            "This cart already has an order. Retries must reuse the original Idempotency-Key.",
            extra={"order_id": str(order_id)},
        )

    # 3. Cart lines (stable under the cart lock: mutations take the same lock).
    lines = (
        await conn.execute(
            text("SELECT product_id, quantity FROM cart_items WHERE cart_id = :c "
                 "ORDER BY product_id"),
            {"c": cart_id},
        )
    ).all()
    if not lines:
        raise errors.CartEmpty("Add at least one item before checking out.")

    # 4. Lock every product row in id order (deadlock-free), then read stock and price.
    products = {
        p.id: p
        for p in await conn.execute(
            text("SELECT id, name, price_cents, stock FROM products "
                 "WHERE id = ANY(:ids) ORDER BY id FOR UPDATE"),
            {"ids": [line.product_id for line in lines]},
        )
    }

    # 5. Authoritative stock check; report every short line, not just the first.
    shortfalls = [
        {"product_id": line.product_id, "requested": line.quantity,
         "available": products[line.product_id].stock}
        for line in lines
        if line.quantity > products[line.product_id].stock
    ]
    if shortfalls:
        raise errors.InsufficientInventory(
            "One or more items cannot be fulfilled.", errors=shortfalls
        )

    # 6. Price at checkout time (live prices) — snapshotted into the order below.
    subtotal = sum(
        money.line_total(products[line.product_id].price_cents, line.quantity) for line in lines
    )

    # 7. Coupon: claimed inside this transaction, so any later failure releases it.
    coupon_id, coupon_code, percent_off = None, None, None
    discount = 0
    if body.coupon_code is not None:
        coupon_id, coupon_code, percent_off = await coupons.redeem(conn, body.coupon_code)
        discount = money.percent_discount(subtotal, percent_off)
    total = subtotal - discount

    # 8. Optional client guard against paying a different amount than they saw.
    if body.expected_total_cents is not None and body.expected_total_cents != total:
        raise errors.PriceChanged(
            "The cart total changed since it was last viewed.",
            extra={"expected_total_cents": body.expected_total_cents, "total_cents": total},
        )

    # 9. Apply effects. Rows are already locked; the CHECK (stock >= 0) is a backstop.
    order_id = uuid.uuid4()
    await conn.execute(
        text("UPDATE products SET stock = stock - :q, updated_at = now() WHERE id = :p"),
        [{"p": line.product_id, "q": line.quantity} for line in lines],
    )
    await conn.execute(
        text("INSERT INTO orders (id, cart_id, subtotal_cents, discount_cents, total_cents, "
             "coupon_id, coupon_code, discount_percent) "
             "VALUES (:id, :cart, :sub, :disc, :total, :cid, :code, :pct)"),
        {"id": order_id, "cart": cart_id, "sub": subtotal, "disc": discount, "total": total,
         "cid": coupon_id, "code": coupon_code, "pct": percent_off},
    )
    await conn.execute(
        text("INSERT INTO order_items (order_id, product_id, product_name, unit_price_cents, "
             "quantity, line_total_cents) VALUES (:o, :p, :n, :price, :q, :lt)"),
        [
            {"o": order_id, "p": line.product_id, "n": products[line.product_id].name,
             "price": products[line.product_id].price_cents, "q": line.quantity,
             "lt": money.line_total(products[line.product_id].price_cents, line.quantity)}
            for line in lines
        ],
    )
    await conn.execute(
        text("UPDATE carts SET status = 'CHECKED_OUT', updated_at = now() WHERE id = :c"),
        {"c": cart_id},
    )

    # 10. Store the exact response for replays, atomically with the order.
    response = (await get_order(conn, order_id)).model_dump_json()
    await conn.execute(
        text("INSERT INTO idempotency_keys (key, request_hash, response_status, response_body, "
             "order_id) VALUES (:k, :h, 201, :body, :o)"),
        {"k": key, "h": fingerprint, "body": response, "o": order_id},
    )
    return CheckoutResult(201, order_id, response, replayed=False)
