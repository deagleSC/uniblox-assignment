from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings


def get_engine(request: Request) -> AsyncEngine:
    return request.app.state.engine


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


# Endpoints open their transaction explicitly (`async with engine.begin()`), so the commit
# has finished before the response is built. A yield-dependency transaction would not
# make that ordering obvious.
Engine = Annotated[AsyncEngine, Depends(get_engine)]
AppSettings = Annotated[Settings, Depends(get_settings)]
