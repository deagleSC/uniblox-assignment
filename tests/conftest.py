"""Test harness: a real Postgres (the docker compose service, `checkout_test` DB).

Concurrency tests depend on genuinely overlapping transactions, so nothing is mocked:
every request gets its own pooled connection and Postgres does the locking.
"""

import os
import subprocess
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.db import make_engine
from app.main import API_PREFIX, create_app
from app.seed import seed

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://checkout:checkout@localhost:5433/checkout_test"
)
COUPON_EVERY_N = 3
COUPON_PERCENT_OFF = 10


@pytest.fixture(scope="session")
def settings() -> Settings:
    return Settings(
        database_url=TEST_DATABASE_URL,
        coupon_every_n=COUPON_EVERY_N,
        coupon_percent_off=COUPON_PERCENT_OFF,
        db_pool_size=30,
    )


@pytest.fixture(scope="session")
def migrated() -> None:
    subprocess.run(
        ["alembic", "upgrade", "head"],
        check=True,
        env={**os.environ, "DATABASE_URL": TEST_DATABASE_URL},
        capture_output=True,
    )


@pytest.fixture(scope="session")
async def engine(settings: Settings, migrated: None) -> AsyncIterator[AsyncEngine]:
    eng = make_engine(settings)
    yield eng
    await eng.dispose()


@pytest.fixture(autouse=True)
async def clean_db(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("TRUNCATE idempotency_keys, order_items, orders, coupons, cart_items, carts, "
                 "products RESTART IDENTITY CASCADE")
        )
        await seed(conn)


@pytest.fixture
async def client(settings: Settings, engine: AsyncEngine) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    app.state.engine = engine  # ASGITransport does not run lifespan; share the session engine
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=f"http://test{API_PREFIX}") as c:
        yield c


# ---------------------------------------------------------------- helpers


class Db:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def scalar(self, sql: str, **params: Any) -> Any:
        async with self.engine.connect() as conn:
            return (await conn.execute(text(sql), params)).scalar()

    async def execute(self, sql: str, **params: Any) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(text(sql), params)

    async def stock(self, product_id: str) -> int:
        return await self.scalar("SELECT stock FROM products WHERE id = :p", p=product_id)

    async def count(self, table: str) -> int:
        return await self.scalar(f"SELECT count(*) FROM {table}")  # test-only, fixed names


@pytest.fixture
def db(engine: AsyncEngine) -> Db:
    return Db(engine)


async def make_cart(client: httpx.AsyncClient, items: dict[str, int] | None = None) -> str:
    r = await client.post("/carts")
    assert r.status_code == 201, r.text
    cart_id = r.json()["id"]
    for product_id, qty in (items or {}).items():
        r = await client.post(f"/carts/{cart_id}/items",
                              json={"product_id": product_id, "quantity": qty})
        assert r.status_code == 200, r.text
    return cart_id


async def checkout(
    client: httpx.AsyncClient, cart_id: str, key: str | None = None, **body: Any
) -> httpx.Response:
    return await client.post(
        f"/carts/{cart_id}/checkout",
        json=body,
        headers={"Idempotency-Key": key or str(uuid.uuid4())},
    )


async def place_orders(client: httpx.AsyncClient, count: int, product: str = "sku-tshirt") -> list:
    orders = []
    for _ in range(count):
        cart_id = await make_cart(client, {product: 1})
        r = await checkout(client, cart_id)
        assert r.status_code == 201, r.text
        orders.append(r.json())
    return orders
