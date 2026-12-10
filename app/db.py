import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import redis.asyncio as redis
from fastapi import Response
from fastapi.encoders import jsonable_encoder
from redis.exceptions import RedisError
from sqlalchemy import MetaData
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings
from app.errors import AppError

engine = create_async_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
redis_client = redis.from_url(settings.redis_url)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session


log = logging.getLogger("eventhub")


# Caching and rate limits fail open: if Redis is down, pages come from PostgreSQL and requests
# are not counted. Seat holds are always decided by PostgreSQL, so nothing can be double-sold.


async def cache_get(key: str) -> Response | None:
    if settings.cache_ttl_seconds <= 0:
        return None
    try:
        raw = await redis_client.get(f"cache:{key}")
    except RedisError:
        log.warning("cache read failed", exc_info=True)
        return None
    return None if raw is None else Response(raw, media_type="application/json")


async def cache_put(key: str, data: Any) -> Response:
    """Stores data for CACHE_TTL_SECONDS and returns it as the response."""
    raw = json.dumps(jsonable_encoder(data))
    if settings.cache_ttl_seconds > 0:
        try:
            await redis_client.set(f"cache:{key}", raw, ex=settings.cache_ttl_seconds)
        except RedisError:
            log.warning("cache write failed", exc_info=True)
    return Response(raw, media_type="application/json")


async def rate_limit(key: str, limit: int, window_seconds: int) -> None:
    """Allows `limit` calls per window, or raises 429 RATE_LIMITED with Retry-After."""
    # ponytail: fixed window, so up to 2x limit across a window boundary; sliding window
    # (sorted set) if that burst matters.
    now = int(time.time())
    bucket = f"rl:{key}:{now // window_seconds}"
    try:
        async with redis_client.pipeline(transaction=True) as pipe:
            count, _ = await pipe.incr(bucket).expire(bucket, window_seconds).execute()
    except RedisError:
        log.warning("rate limit check failed", exc_info=True)
        return
    if count > limit:
        retry_after = window_seconds - now % window_seconds
        raise AppError(
            429,
            "RATE_LIMITED",
            f"Too many requests. Try again in {retry_after} seconds.",
            headers={"Retry-After": str(retry_after)},
        )
