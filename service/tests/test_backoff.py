"""Retry delays and the decision to stop retrying."""

from datetime import UTC, datetime, timedelta

import pytest

from callbacks.core.backoff import decide_retry, parse_retry_after, retry_delay_s
from callbacks.core.config import Settings

SETTINGS = Settings(
    retry_base_s=5, retry_cap_s=3600, retry_deadline_s=24 * 3600, retry_max_attempts=30
)
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def highest(_low: float, high: float) -> float:
    return high


def lowest(low: float, _high: float) -> float:
    return low


@pytest.mark.parametrize("attempt", [1, 2, 5, 9, 10, 30, 5000])
def test_delay_stays_under_the_exponential_ceiling(attempt: int) -> None:
    ceiling = min(3600, 5 * 2**attempt)
    assert retry_delay_s(attempt, None, SETTINGS, highest) == ceiling
    assert retry_delay_s(attempt, None, SETTINGS, lowest) == 0
    for _ in range(200):
        assert 0 <= retry_delay_s(attempt, None, SETTINGS) <= ceiling


def test_retry_after_raises_the_delay_but_is_clamped() -> None:
    assert retry_delay_s(1, 120, SETTINGS, lowest) == 120
    assert retry_delay_s(1, 10**9, SETTINGS, lowest) == 3600
    # A Retry-After shorter than the drawn delay doesn't shorten it.
    assert retry_delay_s(3, 1, SETTINGS, highest) == 40


def test_retry_is_scheduled_inside_the_limits() -> None:
    decision = decide_retry("http_5xx", 1, NOW, NOW, None, SETTINGS, highest)
    assert decision.outcome == "retry"
    assert decision.error_kind == "http_5xx"
    assert decision.next_attempt_at == NOW + timedelta(seconds=10)


def test_max_attempts_ends_the_delivery() -> None:
    assert decide_retry("http_5xx", 29, NOW, NOW, None, SETTINGS, lowest).outcome == "retry"
    decision = decide_retry("http_5xx", 30, NOW, NOW, None, SETTINGS, lowest)
    assert (decision.outcome, decision.error_kind, decision.next_attempt_at) == (
        "dead",
        "http_5xx",
        None,
    )


def test_deadline_ends_the_delivery() -> None:
    first_attempt_at = NOW - timedelta(hours=23, minutes=30)
    # The next attempt would start 20 minutes from now: inside the deadline.
    assert decide_retry("timeout", 9, first_attempt_at, NOW, 1200, SETTINGS, lowest).outcome == (
        "retry"
    )
    # An hour from now is past the deadline, so there's no point in waiting.
    decision = decide_retry("timeout", 9, first_attempt_at, NOW, None, SETTINGS, highest)
    assert (decision.outcome, decision.error_kind, decision.next_attempt_at) == (
        "dead",
        "deadline_exceeded",
        None,
    )


def test_retry_after_header_forms() -> None:
    assert parse_retry_after("120", NOW) == 120
    assert parse_retry_after("Tue, 22 Dec 2026 12:01:00 GMT", NOW) == 60
    assert parse_retry_after("Tue, 22 Dec 2026 11:00:00 GMT", NOW) == 0
    assert parse_retry_after("soon", NOW) is None
    assert parse_retry_after("²", NOW) is None  # a digit to str.isdigit, not to float
    assert parse_retry_after(None, NOW) is None
