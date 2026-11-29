"""Milestone coupons.

Milestone k is reached once `k * n` orders have been placed. Each generation request issues
the coupon for the LOWEST reached-but-unrewarded milestone, so skipped milestones are caught
up one call at a time and every coupon is traceable to the milestone that earned it (I6).
"""

import secrets
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import errors, schemas
from app.config import Settings

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I ambiguity

COUPON_SELECT = (
    "SELECT c.code, c.milestone, c.percent_off, c.status, c.created_at, c.redeemed_at, "
    "o.id AS redeemed_order_id FROM coupons c LEFT JOIN orders o ON o.coupon_id = c.id"
)


def _new_code(percent_off: int) -> str:
    return f"SAVE{percent_off}-" + "".join(secrets.choice(_ALPHABET) for _ in range(8))


def normalize_code(code: str) -> str:
    return code.strip().upper()


def _to_schema(row, settings: Settings) -> schemas.Coupon:
    return schemas.Coupon(
        code=row.code, milestone=row.milestone,
        earned_at_order_count=row.milestone * settings.coupon_every_n,
        percent_off=row.percent_off, status=row.status,
        redeemed_order_id=row.redeemed_order_id,
        created_at=row.created_at, redeemed_at=row.redeemed_at,
    )


async def generate(conn: AsyncConnection, settings: Settings) -> schemas.Coupon:
    n = settings.coupon_every_n
    # Serialize generators. Transaction-scoped, so it is released at commit/rollback and is
    # safe behind a transaction-mode pooler. `milestone UNIQUE` is the backstop.
    await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('coupon-generation'))"))
    order_count = (await conn.execute(text("SELECT count(*) FROM orders"))).scalar_one()
    rewarded = (
        await conn.execute(text("SELECT coalesce(max(milestone), 0) FROM coupons"))
    ).scalar_one()
    reached = order_count // n
    if rewarded >= reached:
        raise errors.NoEligibleMilestone(
            f"{order_count} orders placed; the next coupon unlocks at order "
            f"{(rewarded + 1) * n}.",
            extra={"orders_placed": order_count, "next_milestone_at": (rewarded + 1) * n},
        )
    coupon_id = uuid.uuid4()
    await conn.execute(
        text("INSERT INTO coupons (id, code, milestone, percent_off) VALUES (:id, :code, :m, :p)"),
        {"id": coupon_id, "code": _new_code(settings.coupon_percent_off), "m": rewarded + 1,
         "p": settings.coupon_percent_off},
    )
    row = (await conn.execute(text(f"{COUPON_SELECT} WHERE c.id = :id"), {"id": coupon_id})).one()
    return _to_schema(row, settings)


async def list_coupons(conn: AsyncConnection, settings: Settings) -> list[schemas.Coupon]:
    rows = await conn.execute(text(f"{COUPON_SELECT} ORDER BY c.milestone"))
    return [_to_schema(r, settings) for r in rows]


async def redeem(conn: AsyncConnection, code: str) -> tuple[uuid.UUID, str, int]:
    """Atomically claim a coupon inside the caller's (checkout) transaction.

    The conditional UPDATE row-locks the coupon. A concurrent redeemer blocks on that lock;
    when the winner commits, Postgres re-evaluates `status = 'AVAILABLE'` for the waiter,
    which then matches nothing. If the winner rolls back, the waiter claims it instead —
    a coupon is never lost to a failed checkout (I4, I5).
    """
    code = normalize_code(code)
    row = (
        await conn.execute(
            text("UPDATE coupons SET status = 'REDEEMED', redeemed_at = now() "
                 "WHERE code = :code AND status = 'AVAILABLE' RETURNING id, code, percent_off"),
            {"code": code},
        )
    ).one_or_none()
    if row is not None:
        return row.id, row.code, row.percent_off
    exists = (
        await conn.execute(text("SELECT 1 FROM coupons WHERE code = :code"), {"code": code})
    ).scalar()
    if exists:
        raise errors.CouponAlreadyRedeemed(f"Coupon '{code}' has already been used.")
    raise errors.CouponNotFound(f"Coupon '{code}' does not exist.")
