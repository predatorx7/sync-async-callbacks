"""The shared clients that request handlers use, built once at startup."""

import asyncio
from concurrent.futures import Executor
from dataclasses import dataclass
from typing import Annotated, cast

from fastapi import Depends, Request
from redis.asyncio import Redis
from redis.commands.core import AsyncScript
from sqlalchemy.ext.asyncio import AsyncEngine


@dataclass(frozen=True, slots=True)
class Resources:
    engine: AsyncEngine
    redis: Redis
    rate_limit_script: AsyncScript
    executor: Executor
    # Guards the executor of this process only, so it's safe to keep in memory.
    sync_slots: asyncio.Semaphore


def get_resources(request: Request) -> Resources:
    return cast(Resources, request.app.state.resources)


Res = Annotated[Resources, Depends(get_resources)]
