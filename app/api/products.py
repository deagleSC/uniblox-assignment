from fastapi import APIRouter
from sqlalchemy import text

from app import money, schemas
from app.api.deps import Engine

router = APIRouter(prefix="/products", tags=["products"])


@router.get("", response_model=list[schemas.Product])
async def list_products(engine: Engine):
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT id, name, price_cents, stock FROM products ORDER BY id")
        )
    return [
        schemas.Product(id=r.id, name=r.name, price_cents=r.price_cents,
                        price=money.fmt(r.price_cents), stock=r.stock)
        for r in rows
    ]
