from uuid import UUID

from fastapi import APIRouter, Response, status

from app import schemas
from app.api.deps import Engine
from app.services import carts

router = APIRouter(prefix="/carts", tags=["carts"])


@router.post("", status_code=status.HTTP_201_CREATED, response_model=schemas.Cart)
async def create_cart(engine: Engine, response: Response):
    async with engine.begin() as conn:
        cart_id = await carts.create_cart(conn)
        cart = await carts.get_cart(conn, cart_id)
    response.headers["Location"] = f"/api/v1/carts/{cart_id}"
    return cart


@router.get("/{cart_id}", response_model=schemas.Cart)
async def get_cart(cart_id: UUID, engine: Engine):
    async with engine.connect() as conn:
        return await carts.get_cart(conn, cart_id)


@router.post("/{cart_id}/items", response_model=schemas.Cart)
async def add_item(cart_id: UUID, body: schemas.AddItemRequest, engine: Engine):
    async with engine.begin() as conn:
        await carts.add_item(conn, cart_id, body.product_id, body.quantity)
        return await carts.get_cart(conn, cart_id)


@router.put("/{cart_id}/items/{product_id}", response_model=schemas.Cart)
async def set_quantity(cart_id: UUID, product_id: str, body: schemas.SetQuantityRequest,
                       engine: Engine):
    async with engine.begin() as conn:
        await carts.set_quantity(conn, cart_id, product_id, body.quantity)
        return await carts.get_cart(conn, cart_id)


@router.delete("/{cart_id}/items/{product_id}", response_model=schemas.Cart)
async def remove_item(cart_id: UUID, product_id: str, engine: Engine):
    async with engine.begin() as conn:
        await carts.remove_item(conn, cart_id, product_id)
        return await carts.get_cart(conn, cart_id)
