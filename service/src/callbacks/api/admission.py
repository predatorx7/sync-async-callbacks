"""Admission control for ``POST /async``.

The compute worker publishes gauges to Redis. The API reads them and turns
work away early, with a retry time, when taking it would only make the
queue slower for everyone. The check never touches Postgres.
"""

import math
from typing import cast

from redis.exceptions import RedisError

from callbacks.api.auth import ApiKey
from callbacks.api.problems import ProblemError
from callbacks.api.resources import Resources
from callbacks.core.config import get_settings
from callbacks.core.logging import get_logger

log = get_logger(__name__)

_QUEUE_AGE_GAUGE = "gauge:oldest_queued_age_s"
_MAX_RETRY_AFTER_S = 60
# The worker refreshes the gauges about once a second, so a caller at its
# cap learns little by asking again sooner than this.
_OUTSTANDING_RETRY_AFTER_S = 5


def _number(raw: str | None) -> float | None:
    try:
        return float(raw) if raw is not None else None
    except ValueError:
        return None


async def admit(res: Resources, key: ApiKey) -> None:
    """Raises a 429 problem when the queue is too slow or the caller is at its cap.

    A missing gauge or a Redis error admits the request. The gauges expire
    after a few seconds, so a stopped worker can't block the API with a stale value.
    """
    target = get_settings().queue_delay_target_s
    try:
        gauges = await res.redis.mget(_QUEUE_AGE_GAUGE, f"gauge:outstanding:{key.id}")
    except RedisError as exc:
        log.warning("admission_unavailable", error=type(exc).__name__)
        return
    raw_age, raw_outstanding = cast(list[str | None], gauges)

    age = _number(raw_age)
    if age is not None and age > target:
        retry_after = min(_MAX_RETRY_AFTER_S, max(1, math.ceil(age - target)))
        raise ProblemError(
            429,
            "queue-delay-exceeded",
            "The queue is too slow to take more work",
            f"The oldest queued request has waited {age:.0f} seconds. The target is "
            f"{target:.0f} seconds. Retry later, or use POST /sync for small inputs.",
            headers={"Retry-After": str(retry_after)},
        )

    outstanding = _number(raw_outstanding)
    if outstanding is not None and outstanding >= key.max_outstanding:
        raise ProblemError(
            429,
            "too-many-outstanding",
            "Too many unfinished requests",
            f"This API key has {outstanding:.0f} requests that are not finished and "
            f"delivered. The limit is {key.max_outstanding}. Retry when some of them finish.",
            headers={"Retry-After": str(_OUTSTANDING_RETRY_AFTER_S)},
        )
