"""The queue gauges in Redis: their names.

The compute worker writes the gauges and the API reads them, so both take
the names from here.
"""

from uuid import UUID

GAUGE_TTL_S = 5
OLDEST_QUEUED_AGE_KEY = "gauge:oldest_queued_age_s"


def outstanding_key(api_key_id: UUID) -> str:
    """Returns the key of the gauge that counts one caller's unfinished async requests."""
    return f"gauge:outstanding:{api_key_id}"
