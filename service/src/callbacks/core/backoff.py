"""When to retry a callback, and when to give up. Pure functions, no I/O."""

import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Literal

from callbacks.core.config import Settings


@dataclass(frozen=True, slots=True)
class RetryDecision:
    """What happens to a delivery after an attempt that can be retried."""

    outcome: Literal["retry", "dead"]
    error_kind: str
    next_attempt_at: datetime | None


def retry_delay_s(
    attempt: int,
    retry_after_s: float | None,
    settings: Settings,
    uniform: Callable[[float, float], float] = random.uniform,
) -> float:
    """Returns how long to wait before the next attempt, in seconds.

    The delay is random between zero and an exponentially growing ceiling
    (full jitter), so receivers that fail together aren't retried together.
    A ``Retry-After`` from the receiver can only lengthen the delay, and never
    past ``retry_cap_s``: a receiver can't park a delivery for days.

    Args:
        attempt: The number of attempts made so far in the current retry
            window, starting at 1.
        retry_after_s: The receiver's ``Retry-After``, in seconds, if it sent one.
        settings: The retry limits.
        uniform: The random source. Tests replace it.
    """
    # The exponent is capped so that a large attempt number can't overflow.
    ceiling = min(settings.retry_cap_s, settings.retry_base_s * 2 ** min(attempt, 62))
    delay = uniform(0, ceiling)
    if retry_after_s is not None:
        delay = max(delay, min(retry_after_s, settings.retry_cap_s))
    return delay


def decide_retry(
    error_kind: str,
    attempt: int,
    first_attempt_at: datetime,
    now: datetime,
    retry_after_s: float | None,
    settings: Settings,
    uniform: Callable[[float, float], float] = random.uniform,
) -> RetryDecision:
    """Schedules the next attempt, or ends the delivery when a limit is reached.

    A delivery ends when it has used ``retry_max_attempts``, or when the next
    attempt would start after the deadline that counts from the first attempt.
    Both limits apply to the current retry window: ``attempt`` and
    ``first_attempt_at`` start over when a caller queues a dead callback again.
    """
    if attempt >= settings.retry_max_attempts:
        return RetryDecision("dead", error_kind, None)
    delay = retry_delay_s(attempt, retry_after_s, settings, uniform)
    next_attempt_at = now + timedelta(seconds=delay)
    if next_attempt_at > first_attempt_at + timedelta(seconds=settings.retry_deadline_s):
        return RetryDecision("dead", "deadline_exceeded", None)
    return RetryDecision("retry", error_kind, next_attempt_at)


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Returns a ``Retry-After`` header as seconds from now, or None if unusable.

    The header holds either a number of seconds or an HTTP date (RFC 9110).
    """
    if value is None:
        return None
    value = value.strip()
    # str.isdigit also accepts digits such as "²", which float() rejects.
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    return max(0.0, (when - now).total_seconds())
