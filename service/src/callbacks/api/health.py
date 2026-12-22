"""Liveness and readiness probes. They need no API key."""

from fastapi import APIRouter
from redis.exceptions import RedisError

from callbacks.api.problems import ProblemError, problem_responses
from callbacks.api.resources import Res
from callbacks.api.schemas import Health
from callbacks.core.db import connect
from callbacks.queries import health

router = APIRouter(tags=["Health"])


@router.get("/healthz", summary="Check that the process is up", response_model=Health)
async def healthz() -> Health:
    """Always answers `200`. It doesn't check any dependency."""
    return Health(status="ok")


@router.get(
    "/readyz",
    summary="Check that the service can take requests",
    response_model=Health,
    responses=problem_responses(503),
)
async def readyz(res: Res) -> Health:
    """Answers `200` when both Postgres and Redis respond, and `503` otherwise."""
    async with connect(res.engine) as conn:
        await health.AsyncQuerier(conn).ping()  # A failure becomes a 503 problem.
    try:
        await res.redis.ping()  # pyright: ignore[reportUnknownMemberType]
    except RedisError:
        raise ProblemError(
            503,
            "redis-unavailable",
            "Redis is unreachable",
            "The service can't reach Redis. Retry later.",
            headers={"Retry-After": "1"},
        ) from None
    return Health(status="ok")
