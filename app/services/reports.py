"""Admin summary.

Runs in one REPEATABLE READ, READ ONLY transaction: every aggregate is computed from the same
snapshot, so the figures reconcile with each other even while checkouts commit concurrently,
and Postgres itself rejects any write (I10). Figures come from the same rows the order and
coupon endpoints return, so the report reconciles with them too.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app import money, schemas
from app.config import Settings


async def summary(engine: AsyncEngine, settings: Settings) -> schemas.Report:
    async with engine.connect() as conn:
        conn = await conn.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
        async with conn.begin():
            totals = (
                await conn.execute(
                    text("SELECT count(*) AS orders, "
                         "coalesce(sum(subtotal_cents), 0) AS gross, "
                         "coalesce(sum(discount_cents), 0) AS discounts, "
                         "coalesce(sum(total_cents), 0) AS net FROM orders")
                )
            ).one()
            sales = (
                await conn.execute(
                    text("SELECT p.id, p.name, coalesce(sum(oi.quantity), 0) AS quantity "
                         "FROM products p LEFT JOIN order_items oi ON oi.product_id = p.id "
                         "GROUP BY p.id, p.name ORDER BY p.id")
                )
            ).all()
            coupons = (
                await conn.execute(
                    text("SELECT count(*) AS generated, "
                         "count(*) FILTER (WHERE status = 'AVAILABLE') AS available, "
                         "count(*) FILTER (WHERE status = 'REDEEMED') AS redeemed, "
                         "coalesce(max(milestone), 0) AS rewarded FROM coupons")
                )
            ).one()

    n = settings.coupon_every_n
    return schemas.Report(
        currency=money.CURRENCY,
        orders_placed=totals.orders,
        items_by_product=[
            schemas.ProductSales(product_id=s.id, name=s.name, quantity=s.quantity) for s in sales
        ],
        gross_revenue_cents=totals.gross, gross_revenue=money.fmt(totals.gross),
        discounts_cents=totals.discounts, discounts=money.fmt(totals.discounts),
        net_revenue_cents=totals.net, net_revenue=money.fmt(totals.net),
        coupons=schemas.CouponCounts(
            generated=coupons.generated, available=coupons.available, redeemed=coupons.redeemed
        ),
        milestones=schemas.MilestoneStatus(
            every_n=n, percent_off=settings.coupon_percent_off,
            reached=totals.orders // n, rewarded=coupons.rewarded,
            next_milestone_at_order=(totals.orders // n + 1) * n,
        ),
    )
