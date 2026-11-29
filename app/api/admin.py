"""Administrative operations. No authentication is implemented; in production this router
would sit behind an admin auth dependency or a gateway rule on the /admin prefix."""

from fastapi import APIRouter, status

from app import schemas
from app.api.deps import AppSettings, Engine
from app.services import coupons, reports

router = APIRouter(prefix="/admin", tags=["admin"])


@router.post("/coupons", status_code=status.HTTP_201_CREATED, response_model=schemas.Coupon,
             summary="Generate the coupon for the lowest reached, unrewarded milestone")
async def generate_coupon(engine: Engine, settings: AppSettings):
    async with engine.begin() as conn:
        return await coupons.generate(conn, settings)


@router.get("/coupons", response_model=list[schemas.Coupon])
async def list_coupons(engine: Engine, settings: AppSettings):
    async with engine.connect() as conn:
        return await coupons.list_coupons(conn, settings)


@router.get("/report", response_model=schemas.Report,
            summary="Sales, discount and coupon summary (read-only)")
async def report(engine: Engine, settings: AppSettings):
    return await reports.summary(engine, settings)
