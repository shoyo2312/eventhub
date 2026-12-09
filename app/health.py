import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.db import engine, redis_client

router = APIRouter(tags=["health"])


@router.get("/health/live")
async def live() -> dict:
    return {"status": "ok"}


async def _database() -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def _check(probe) -> str:
    try:
        async with asyncio.timeout(1):
            await probe()
        return "ok"
    except Exception:
        return "error"


@router.get("/health/ready")
async def ready() -> JSONResponse:
    db, cache = await asyncio.gather(_check(_database), _check(redis_client.ping))
    checks = {"database": db, "redis": cache}
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse(
        {"status": "ok" if ok else "error", "checks": checks}, status_code=200 if ok else 503
    )
