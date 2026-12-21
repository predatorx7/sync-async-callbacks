"""Queue gauges that the API reads at admission.

The API decides whether to accept an async request from these Redis keys
alone, so admission never queries Postgres. Each key has a short TTL: if the
publisher stops, the gauges disappear and the API admits requests instead of
acting on stale numbers.
"""

from typing import LiteralString

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from redis.asyncio import Redis

GAUGE_TTL_S = 5
OLDEST_QUEUED_AGE_KEY = "gauge:oldest_queued_age_s"
OUTSTANDING_KEY_PREFIX = "gauge:outstanding:"

# Request ids are time-ordered, so the queued request with the smallest id is
# the oldest one, and the partial index on queued requests finds it directly.
_OLDEST_QUEUED_AGE: LiteralString = """
select coalesce(
  (select extract(epoch from now() - created_at)::float8
   from requests where status = 'queued' order by id limit 1),
  0) as age_s
"""

# Only async requests are ever queued or running, so there's no mode filter.
# Each branch matches the predicate of one partial index.
_OUTSTANDING: LiteralString = """
select api_key_id, count(*) as outstanding
from (
  select api_key_id from requests where status = 'queued'
  union all
  select api_key_id from requests where status = 'running'
  union all
  select api_key_id from deliveries where status in ('pending', 'retry_scheduled')
  union all
  select api_key_id from deliveries where status = 'in_flight'
) open_work
group by api_key_id
"""


async def publish_gauges(pool: AsyncConnectionPool, redis: Redis) -> None:
    """Reads the queue state from Postgres and writes it to Redis.

    A caller with no outstanding work gets no key. The API treats a missing
    key as zero.
    """
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_OLDEST_QUEUED_AGE)
        age_row = await cur.fetchone()
        await cur.execute(_OUTSTANDING)
        outstanding_rows = await cur.fetchall()
    age_s = float(age_row["age_s"]) if age_row else 0.0

    async with redis.pipeline(transaction=False) as pipe:
        pipe.set(OLDEST_QUEUED_AGE_KEY, max(age_s, 0.0), ex=GAUGE_TTL_S)
        for row in outstanding_rows:
            key = f"{OUTSTANDING_KEY_PREFIX}{row['api_key_id']}"
            pipe.set(key, int(row["outstanding"]), ex=GAUGE_TTL_S)
        await pipe.execute()
