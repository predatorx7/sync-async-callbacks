"""The queue gauges in Redis: their names and the query behind the queue age.

The compute worker writes the gauges and the API reads them, so both take
the names from here.
"""

from typing import LiteralString
from uuid import UUID

GAUGE_TTL_S = 5
OLDEST_QUEUED_AGE_KEY = "gauge:oldest_queued_age_s"

# Request ids are time-ordered, so the queued request with the smallest id is
# the oldest one, and the partial index on queued requests finds it directly.
OLDEST_QUEUED_AGE_SQL: LiteralString = """
select coalesce(
  (select extract(epoch from now() - created_at)::float8
   from requests where status = 'queued' order by id limit 1),
  0) as age_s
"""


def outstanding_key(api_key_id: UUID) -> str:
    """Returns the key of the gauge that counts one caller's unfinished async requests."""
    return f"gauge:outstanding:{api_key_id}"
