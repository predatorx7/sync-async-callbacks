"""Queue gauges that the API reads at admission.

The API decides whether to accept an async request from these Redis keys, so
admission normally doesn't query Postgres. Each key has a short TTL: if the
publisher stops, the gauges disappear instead of going stale. The API then
reads the queue age from Postgres itself, and treats a missing count of a
caller's outstanding requests as zero.
"""

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacks.core.db import connect
from callbacks.core.gauges import GAUGE_TTL_S, OLDEST_QUEUED_AGE_KEY, outstanding_key
from callbacks.core.telemetry import queue_depth, queue_oldest_age
from callbacks.queries import gauges


async def publish_gauges(engine: AsyncEngine, redis: Redis) -> None:
    """Reads the queue state from Postgres and writes it to Redis.

    A caller with no outstanding work gets no key. The API treats a missing
    key as zero.
    """
    async with connect(engine) as conn:
        querier = gauges.AsyncQuerier(conn)
        age_s = max(await querier.get_oldest_queued_age() or 0.0, 0.0)
        outstanding = [row async for row in querier.count_outstanding()]
    queue_oldest_age.set(age_s)
    queue_depth.set(sum(row.queued for row in outstanding))

    async with redis.pipeline(transaction=False) as pipe:
        pipe.set(OLDEST_QUEUED_AGE_KEY, age_s, ex=GAUGE_TTL_S)
        for row in outstanding:
            pipe.set(outstanding_key(row.api_key_id), row.outstanding, ex=GAUGE_TTL_S)
        await pipe.execute()
