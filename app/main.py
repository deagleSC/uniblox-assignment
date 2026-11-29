from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from app.api import admin, carts, orders, products
from app.config import Settings, get_settings
from app.db import make_engine
from app.errors import install_error_handlers

API_PREFIX = "/api/v1"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.engine = make_engine(settings)
        yield
        await app.state.engine.dispose()

    app = FastAPI(
        title="Checkout & Rewards Service",
        version="1.0.0",
        description="Carts, idempotent checkout, milestone coupons. "
        "Endpoints tagged **admin** are administrative (no auth implemented).",
        lifespan=lifespan,
    )
    app.state.settings = settings
    install_error_handlers(app)
    app.include_router(products.router, prefix=API_PREFIX)
    app.include_router(carts.router, prefix=API_PREFIX)
    app.include_router(orders.router, prefix=API_PREFIX)
    app.include_router(admin.router, prefix=API_PREFIX)

    @app.get("/health", tags=["ops"])
    async def health() -> dict[str, str]:
        async with app.state.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return {"status": "ok"}

    return app


app = create_app()
