"""Token buckets kept in Redis, so that every API process shares them.

There is one bucket per API key, and one per client address for signup.
"""

import ipaddress
import math
from typing import cast

from redis.exceptions import RedisError

from callbacks.api.auth import ApiKey
from callbacks.api.problems import ProblemError
from callbacks.api.resources import Resources
from callbacks.core.config import get_settings
from callbacks.core.logging import get_logger
from callbacks.core.telemetry import count_refusal

log = get_logger(__name__)

# No wait makes a zero rate pass, so the answer names a long one.
_ZERO_RATE_RETRY_AFTER_S = 3600

# KEYS[1]: the bucket. ARGV[1]: tokens added per second. ARGV[2]: bucket size.
# ARGV[3]: tokens to take. A cost above the bucket size is treated as the
# bucket size, so that a full bucket can always pay for one request.
# Returns {allowed (1 or 0), milliseconds until the tokens are available}.
# The script runs atomically and reads the clock of the Redis server, so
# API processes with different clocks agree.
TOKEN_BUCKET_LUA = """
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local cost = math.min(tonumber(ARGV[3]), burst)
local time = redis.call('TIME')
local now = tonumber(time[1]) + tonumber(time[2]) / 1000000

local bucket = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = tonumber(bucket[1]) or burst
local at = tonumber(bucket[2]) or now
tokens = math.min(burst, tokens + math.max(0, now - at) * rate)

local allowed = 0
local retry_ms = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_ms = math.ceil((cost - tokens) / rate * 1000)
end

redis.call('HSET', KEYS[1],
  'tokens', string.format('%.6f', tokens), 'at', string.format('%.6f', now))
redis.call('PEXPIRE', KEYS[1], math.ceil(burst / rate * 1000) + 1000)
return {allowed, retry_ms}
"""  # noqa: S105 (a script, not a secret)


def work_tokens(iterations: int) -> int:
    """Returns what a job costs in tokens: one per ``rate_cost_iterations``.

    The work time grows in step with the iteration count, so the cost is
    known before the work runs. Charging by it stops a caller from buying
    ten times the CPU with the same number of requests.
    """
    return max(1, math.ceil(iterations / get_settings().rate_cost_iterations))


async def enforce_rate_limit(res: Resources, key: ApiKey, tokens: int = 1) -> None:
    """Takes ``tokens`` from the caller's bucket, or raises a 429 problem.

    When Redis can't be reached the request is allowed. A Redis outage then
    costs protection against bursts, not availability.

    A caller whose rate is zero is always refused. The bucket script divides
    by the rate, so a zero never reaches it.
    """
    if key.rate_per_sec <= 0:
        raise _rate_limited(key, _ZERO_RATE_RETRY_AFTER_S)
    try:
        reply = await res.rate_limit_script(
            keys=[f"rl:{key.id}"], args=[key.rate_per_sec, key.burst, tokens]
        )
    except RedisError as exc:
        log.warning("rate_limit_unavailable", error=type(exc).__name__)
        return
    allowed, retry_ms = cast(tuple[int, int], reply)
    if not allowed:
        raise _rate_limited(key, max(1, math.ceil(retry_ms / 1000)))


def _signup_bucket(address: str | None) -> str:
    """Returns the bucket for a client address.

    One IPv6 customer usually holds a whole /64 network, so all of its
    addresses share a bucket. A connection without a peer address, such as
    one over a Unix socket, shares one bucket with all others like it.
    """
    try:
        ip = ipaddress.ip_address(address or "")
    except ValueError:
        return "rl:signup:unknown"
    if isinstance(ip, ipaddress.IPv6Address):
        return f"rl:signup:{ipaddress.ip_network((ip, 64), strict=False).network_address}"
    return f"rl:signup:{ip}"


async def enforce_signup_limit(res: Resources, address: str | None) -> None:
    """Takes one signup token from the address's bucket, or raises a problem.

    Unlike the limit per API key, this one fails closed: when Redis can't be
    reached, the answer is a 503 problem. Signup needs no API key, so this
    bucket is the only bound on how fast strangers can create callers.
    """
    settings = get_settings()
    try:
        reply = await res.rate_limit_script(
            keys=[_signup_bucket(address)],
            args=[1 / settings.signup_refill_s, settings.signup_burst, 1],
        )
    except RedisError as exc:
        log.warning("signup_limit_unavailable", error=type(exc).__name__)
        raise ProblemError(
            503,
            "signup-unavailable",
            "Signup is unavailable right now",
            "The service can't check the signup limit. Retry later.",
            headers={"Retry-After": "5"},
        ) from None
    allowed, retry_ms = cast(tuple[int, int], reply)
    if not allowed:
        count_refusal("signup_rate_limited")
        raise ProblemError(
            429,
            "signup-rate-limited",
            "Too many signups",
            f"One client address can create {settings.signup_burst} callers at once, and "
            f"one more every {settings.signup_refill_s:g} seconds.",
            headers={"Retry-After": str(max(1, math.ceil(retry_ms / 1000)))},
        )


def _rate_limited(key: ApiKey, retry_after_s: int) -> ProblemError:
    count_refusal("rate_limited")
    return ProblemError(
        429,
        "rate-limited",
        "Too many requests",
        f"This API key allows {key.rate_per_sec} tokens per second, with bursts of up "
        f"to {key.burst}. A request costs one token, and a job costs one token per "
        f"{get_settings().rate_cost_iterations} iterations.",
        headers={"Retry-After": str(retry_after_s)},
    )
