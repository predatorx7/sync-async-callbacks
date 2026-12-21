"""The shared clients that request handlers use, built once at startup."""

import asyncio
from concurrent.futures import Executor
from dataclasses import dataclass
from typing import Annotated, Any, LiteralString, cast

from fastapi import Depends, Request
from psycopg_pool import AsyncConnectionPool
from redis.asyncio import Redis
from redis.commands.core import AsyncScript


@dataclass(frozen=True, slots=True)
class Resources:
    pool: AsyncConnectionPool
    redis: Redis
    rate_limit_script: AsyncScript
    executor: Executor
    # Guards the executor of this process only, so it's safe to keep in memory.
    sync_slots: asyncio.Semaphore


def get_resources(request: Request) -> Resources:
    return cast(Resources, request.app.state.resources)


Res = Annotated[Resources, Depends(get_resources)]

type Row = dict[str, Any]


async def fetch_all(pool: AsyncConnectionPool, query: LiteralString, params: Row) -> list[Row]:
    """Runs one statement and returns its rows.

    The pool hands out connections that return rows as dictionaries, which
    the pool's type doesn't say. This function is the one place that states it.
    """
    async with pool.connection() as conn:
        cursor = await conn.execute(query, params)
        return cast(list[Row], await cursor.fetchall())


async def fetch_one(pool: AsyncConnectionPool, query: LiteralString, params: Row) -> Row | None:
    rows = await fetch_all(pool, query, params)
    return rows[0] if rows else None
