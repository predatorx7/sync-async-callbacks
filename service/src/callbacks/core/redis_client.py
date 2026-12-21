"""The Redis client, built the same way in the API and in the compute worker."""

from redis.asyncio import BlockingConnectionPool, Redis

from callbacks.core.config import Settings


def create_redis(settings: Settings) -> Redis:
    """Returns a client whose commands wait briefly for a connection.

    The default pool of redis-py raises an error at once when every connection
    is busy. The rate limit and admission fail open on a Redis error, so a
    burst of requests would switch both off. This pool makes a command wait
    for a free connection instead, and gives up only after ``redis_timeout_s``.
    The same timeout bounds every connect and read, so an unreachable Redis
    costs a short wait and never a hang.
    """
    pool = BlockingConnectionPool.from_url(  # pyright: ignore[reportUnknownMemberType]
        settings.redis_url,
        max_connections=settings.redis_pool_max,
        timeout=settings.redis_timeout_s,
        socket_timeout=settings.redis_timeout_s,
        socket_connect_timeout=settings.redis_timeout_s,
        decode_responses=True,
    )
    return Redis.from_pool(pool)
