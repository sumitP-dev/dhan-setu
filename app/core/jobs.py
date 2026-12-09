"""Periodic background jobs that run inside the API process (no extra library).

Each job runs every `interval_seconds`. With several API processes (workers or servers),
a Redis lock lets only one of them run a job each interval. Jobs must still be safe to
run twice at once, because a lock can expire while a slow run is still going.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

# Wait a little after startup, so a restart doesn't hit the database straight away.
DEFAULT_FIRST_RUN_DELAY_SECONDS = 5.0


async def run_periodically(
    name: str,
    job: Callable[[], Awaitable[None]],
    *,
    interval_seconds: float,
    redis: Redis,
    first_run_delay_seconds: float = DEFAULT_FIRST_RUN_DELAY_SECONDS,
) -> None:
    """Run job forever, until the task is cancelled. An error in one run is logged and
    the next run goes ahead as usual."""
    await asyncio.sleep(first_run_delay_seconds)
    while True:
        try:
            if await _claim(redis, name, interval_seconds):
                await job()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background job %s failed", name)
        await asyncio.sleep(interval_seconds)


async def _claim(redis: Redis, name: str, interval_seconds: float) -> bool:
    """True if this process may run the job now. Without Redis the run is skipped:
    better late than run by every process at once."""
    # Expires a little before the next run, so the same process can claim it again.
    ttl = max(1, int(interval_seconds) - 1)
    try:
        claimed = await redis.set(f"jobs:{name}:lock", "1", ex=ttl, nx=True)
    except RedisError:
        logger.warning("Background job %s skipped: Redis is unavailable", name)
        return False
    return bool(claimed)
