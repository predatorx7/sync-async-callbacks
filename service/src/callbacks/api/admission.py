"""Admission control for ``POST /async``.

The compute worker publishes gauges to Redis. The API reads them and turns
work away early, with a retry time, when taking it would only make the
queue slower for everyone. The check touches Postgres only when the queue
age gauge is missing.
"""

import math
from typing import cast

import psycopg
from psycopg_pool import PoolTimeout
from redis.exceptions import RedisError

from callbacks.api.auth import ApiKey
from callbacks.api.problems import ProblemError
from callbacks.api.resources import Resources, fetch_one
from callbacks.core.config import get_settings
from callbacks.core.gauges import OLDEST_QUEUED_AGE_KEY, OLDEST_QUEUED_AGE_SQL, outstanding_key
from callbacks.core.logging import get_logger
from callbacks.core.telemetry import count_refusal

log = get_logger(__name__)

_MAX_RETRY_AFTER_S = 60
# The worker refreshes the gauges about once a second, so a caller at its
# cap learns little by asking again sooner than this.
_OUTSTANDING_RETRY_AFTER_S = 5


def _number(raw: str | None) -> float | None:
    try:
        return float(raw) if raw is not None else None
    except ValueError:
        return None


async def _read_gauges(res: Resources, key: ApiKey) -> tuple[float | None, float | None]:
    """Returns the queue age and the caller's outstanding count, each None if unknown."""
    try:
        gauges = await res.redis.mget(OLDEST_QUEUED_AGE_KEY, outstanding_key(key.id))
    except RedisError as exc:
        log.warning("admission_gauges_unavailable", error=type(exc).__name__)
        return None, None
    raw_age, raw_outstanding = cast(list[str | None], gauges)
    return _number(raw_age), _number(raw_outstanding)


async def _queue_age_from_postgres(res: Resources) -> float | None:
    """Returns the age of the oldest queued request, or None if Postgres can't say.

    The gauge is missing exactly when the compute workers are down or Redis
    is, which is when the queue grows fastest. One indexed query keeps the
    check working then.
    """
    try:
        row = await fetch_one(res.pool, OLDEST_QUEUED_AGE_SQL, {})
    except (psycopg.Error, PoolTimeout) as exc:
        log.warning("admission_unavailable", error=type(exc).__name__)
        return None
    return float(row["age_s"]) if row else None


async def admit(res: Resources, key: ApiKey) -> None:
    """Raises a 429 problem when the queue is too slow or the caller is at its cap.

    The gauges expire after a few seconds, so a stopped worker can't block
    the API with a stale value. When the queue age gauge is missing, Postgres
    answers instead. The request is admitted only when neither can answer.
    A missing count of the caller's outstanding requests means zero.
    """
    target = get_settings().queue_delay_target_s
    age, outstanding = await _read_gauges(res, key)
    if age is None:
        age = await _queue_age_from_postgres(res)

    if age is not None and age > target:
        count_refusal("queue_delay")
        retry_after = min(_MAX_RETRY_AFTER_S, max(1, math.ceil(age - target)))
        raise ProblemError(
            429,
            "queue-delay-exceeded",
            "The queue is too slow to take more work",
            f"The oldest queued request has waited {age:.0f} seconds. The target is "
            f"{target:.0f} seconds. Retry later, or use POST /sync for small inputs.",
            headers={"Retry-After": str(retry_after)},
        )

    if outstanding is not None and outstanding >= key.max_outstanding:
        count_refusal("caller_quota")
        raise ProblemError(
            429,
            "too-many-outstanding",
            "Too many unfinished requests",
            f"This API key has {outstanding:.0f} requests that are not finished and "
            f"delivered. The limit is {key.max_outstanding}. Retry when some of them finish.",
            headers={"Retry-After": str(_OUTSTANDING_RETRY_AFTER_S)},
        )
