"""Idempotent seed data. `python -m app.seed` is safe to run repeatedly."""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.config import get_settings

# (id, name, price_cents, stock)
PRODUCTS: list[tuple[str, str, int, int]] = [
    ("sku-tshirt", "T-Shirt", 1999, 100),
    ("sku-mug", "Coffee Mug", 1250, 50),
    ("sku-hoodie", "Hoodie", 4900, 30),
    ("sku-sticker", "Sticker Pack", 333, 500),  # odd price: exercises rounding
    ("sku-limited", "Limited Edition Print", 9999, 3),  # limited inventory
    ("sku-soldout", "Sold-out Cap", 2500, 0),
]


async def seed(conn: AsyncConnection) -> None:
    await conn.execute(
        text(
            "INSERT INTO products (id, name, price_cents, stock) "
            "VALUES (:id, :name, :price_cents, :stock) ON CONFLICT (id) DO NOTHING"
        ),
        [dict(id=i, name=n, price_cents=p, stock=s) for i, n, p, s in PRODUCTS],
    )


async def main() -> None:
    engine = create_async_engine(get_settings().database_url)
    async with engine.begin() as conn:
        await seed(conn)
    await engine.dispose()
    print(f"Seeded {len(PRODUCTS)} products (existing rows left untouched).")


if __name__ == "__main__":
    asyncio.run(main())
