"""Background jobs, run as their own process: `uv run python -m app.worker`.

Every job is a conditional UPDATE, so running several workers at once is safe.
"""

import asyncio
import logging

from app.booking.router import EXPIRE_BATCH, expire_holds
from app.db import SessionLocal

INTERVAL_SECONDS = 10  # US-13: seats return within 60 seconds of expiry

log = logging.getLogger("eventhub.worker")


async def release_expired_holds() -> int:
    total = 0
    while True:
        async with SessionLocal() as session:
            n = await expire_holds(session)
            await session.commit()
        total += n
        if n < EXPIRE_BATCH:
            return total


async def main() -> None:
    while True:
        try:
            if n := await release_expired_holds():
                log.info("expired %d holds", n)
        except Exception:
            # A database blip must not kill the loop; the next tick retries.
            log.exception("releasing expired holds failed")
        await asyncio.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(main())
