"""Queue gauges that the API reads at admission.

The API decides whether to accept an async request from these Redis keys, so
admission normally doesn't query Postgres. Each key has a short TTL: if the
publisher stops, the gauges disappear instead of going stale. The API then
reads the queue age from Postgres itself, and treats a missing count of a
caller's outstanding requests as zero.
"""

from typing import LiteralString

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from redis.asyncio import Redis

from callbacks.core.gauges import (
    GAUGE_TTL_S,
    OLDEST_QUEUED_AGE_KEY,
    OLDEST_QUEUED_AGE_SQL,
    outstanding_key,
)
from callbacks.core.telemetry import queue_depth, queue_oldest_age

# Only async requests are ever queued or running, so there's no mode filter.
# Each branch matches the predicate of one partial index.
_OUTSTANDING: LiteralString = """
select api_key_id, count(*) as outstanding, count(*) filter (where queued) as queued
from (
  select api_key_id, true as queued from requests where status = 'queued'
  union all
  select api_key_id, false from requests where status = 'running'
  union all
  select api_key_id, false from deliveries where status in ('pending', 'retry_scheduled')
  union all
  select api_key_id, false from deliveries where status = 'in_flight'
) open_work
group by api_key_id
"""


async def publish_gauges(pool: AsyncConnectionPool, redis: Redis) -> None:
    """Reads the queue state from Postgres and writes it to Redis.

    A caller with no outstanding work gets no key. The API treats a missing
    key as zero.
    """
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(OLDEST_QUEUED_AGE_SQL)
        age_row = await cur.fetchone()
        await cur.execute(_OUTSTANDING)
        outstanding_rows = await cur.fetchall()
    age_s = max(float(age_row["age_s"]) if age_row else 0.0, 0.0)
    queue_oldest_age.set(age_s)
    queue_depth.set(sum(int(row["queued"]) for row in outstanding_rows))

    async with redis.pipeline(transaction=False) as pipe:
        pipe.set(OLDEST_QUEUED_AGE_KEY, age_s, ex=GAUGE_TTL_S)
        for row in outstanding_rows:
            pipe.set(outstanding_key(row["api_key_id"]), int(row["outstanding"]), ex=GAUGE_TTL_S)
        await pipe.execute()
