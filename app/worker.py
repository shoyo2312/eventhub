"""Background jobs, run as their own process: `uv run python -m app.worker`.

Every job uses conditional UPDATEs or SKIP LOCKED, so running several workers at once is safe.
"""

import asyncio
import logging
import time

from app.booking.router import EXPIRE_BATCH, expire_holds
from app.db import SessionLocal
from app.payments.router import reconcile_payments
from app.ticketing.router import process_outbox

TICK_SECONDS = 2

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


# (job, seconds between runs)
JOBS = [
    (process_outbox, TICK_SECONDS),  # US-24: tickets a few seconds after payment
    (release_expired_holds, 10),  # US-13: seats back within 60 seconds of expiry
    (reconcile_payments, 60),  # US-23: every minute
]


async def main() -> None:
    next_run = [0.0] * len(JOBS)
    while True:
        for i, (job, every) in enumerate(JOBS):
            if time.monotonic() < next_run[i]:
                continue
            next_run[i] = time.monotonic() + every
            try:
                if n := await job():
                    log.info("%s: %d", job.__name__, n)
            except Exception:
                # A database or SePay blip must not kill the loop; the next run retries.
                log.exception("%s failed", job.__name__)
        await asyncio.sleep(TICK_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(main())
