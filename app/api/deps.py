from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncConnection

from app.config import Settings


async def tx(request: Request) -> AsyncIterator[AsyncConnection]:
    """One database transaction per request: commit on success, roll back on any error."""
    async with request.app.state.engine.begin() as conn:
        yield conn


def settings(request: Request) -> Settings:
    return request.app.state.settings
