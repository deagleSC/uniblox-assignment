from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import money, schemas
from app.api.deps import tx

router = APIRouter(prefix="/products", tags=["products"])


@router.get("", response_model=list[schemas.Product])
async def list_products(conn: Annotated[AsyncConnection, Depends(tx)]):
    rows = await conn.execute(text("SELECT id, name, price_cents, stock FROM products ORDER BY id"))
    return [
        schemas.Product(id=r.id, name=r.name, price_cents=r.price_cents,
                        price=money.fmt(r.price_cents), stock=r.stock)
        for r in rows
    ]
