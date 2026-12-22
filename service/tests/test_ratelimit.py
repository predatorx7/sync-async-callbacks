"""The rate limit charges a job by its size, not only by the request."""

import redis.asyncio as redis

from callbacks.api.ratelimit import TOKEN_BUCKET_LUA, work_tokens
from callbacks.core.config import get_settings

# One token every 1,000 seconds: nothing refills while a test runs.
SLOW_RATE = 0.001
BURST = 10


def test_a_job_costs_one_token_per_100000_iterations() -> None:
    assert work_tokens(1) == 1
    assert work_tokens(100_000) == 1
    assert work_tokens(100_001) == 2
    assert work_tokens(1_000_000) == 10


async def test_a_large_job_empties_the_bucket_that_ten_small_ones_would() -> None:
    client = redis.Redis.from_url(get_settings().redis_url)
    take = client.register_script(TOKEN_BUCKET_LUA)
    try:
        await client.delete("rl:test-cost", "rl:test-cap")

        large = await take(keys=["rl:test-cost"], args=[SLOW_RATE, BURST, 10])
        small = await take(keys=["rl:test-cost"], args=[SLOW_RATE, BURST, 1])
        # A cost above the bucket size must still pass on a full bucket.
        oversized = await take(keys=["rl:test-cap"], args=[SLOW_RATE, BURST, 25])

        assert large[0] == 1
        assert small[0] == 0
        assert small[1] > 0
        assert oversized[0] == 1
    finally:
        await client.delete("rl:test-cost", "rl:test-cap")
        await client.aclose()
