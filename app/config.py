from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://checkout:checkout@localhost:5433/checkout"
    # Every `coupon_every_n`th placed order earns one coupon worth `coupon_percent_off`%.
    coupon_every_n: int = Field(default=5, ge=1)
    coupon_percent_off: int = Field(default=10, ge=1, le=100)
    db_pool_size: int = Field(default=20, ge=1)
    # Bound how long a request can wait on a row lock; timeouts surface as 503 TRY_AGAIN.
    lock_timeout_ms: int = 5000
    statement_timeout_ms: int = 10000


@lru_cache
def get_settings() -> Settings:
    return Settings()
