from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Header
from fastapi.responses import Response

from app import errors, schemas
from app.api.deps import Engine
from app.services import checkout as checkout_service
from app.services.orders import get_order

router = APIRouter(tags=["checkout & orders"])


@router.post(
    "/carts/{cart_id}/checkout",
    status_code=201,
    response_model=schemas.Order,
    summary="Check out a cart (idempotent via Idempotency-Key)",
    responses={201: {"description": "Order placed, or the stored response replayed "
                     "(header `Idempotent-Replayed: true`)."}},
)
async def checkout(
    cart_id: UUID,
    engine: Engine,
    body: Annotated[schemas.CheckoutRequest | None, Body()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    if not idempotency_key or not idempotency_key.strip():
        raise errors.IdempotencyKeyMissing(
            "Send a unique Idempotency-Key header and reuse it when retrying."
        )
    if len(idempotency_key) > 255:
        raise errors.ValidationFailed("Idempotency-Key must be at most 255 characters.")
    result = await checkout_service.checkout(
        engine, cart_id, idempotency_key, body or schemas.CheckoutRequest()
    )
    return Response(
        result.body,
        status_code=result.status,
        media_type="application/json",
        headers={
            "Location": f"/api/v1/orders/{result.order_id}",
            "Idempotent-Replayed": "true" if result.replayed else "false",
        },
    )


@router.get("/orders/{order_id}", response_model=schemas.Order)
async def read_order(order_id: UUID, engine: Engine):
    async with engine.connect() as conn:
        return await get_order(conn, order_id)
