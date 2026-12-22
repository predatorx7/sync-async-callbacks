"""``POST /sync``: run the work and answer with the result."""

import asyncio
import time
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends

from callbacks.api.deps import Caller, json_body
from callbacks.api.openapi import json_request_body
from callbacks.api.problems import ProblemError, problem_responses
from callbacks.api.resources import Res, Resources
from callbacks.api.schemas import SyncRequest, SyncResult
from callbacks.core import work
from callbacks.core.config import get_settings
from callbacks.core.db import connect
from callbacks.core.telemetry import count_refusal, job_duration
from callbacks.queries import requests

router = APIRouter(tags=["Work"])


async def _derive_in_slot(res: Resources, body: SyncRequest) -> str:
    """Runs the work in the executor, or raises a 503 problem when it's full.

    Waiting briefly for a slot smooths short bursts. Past that, a fast 503
    is better for the caller than a request that queues without a bound.
    The work runs in a thread that can't be interrupted, so it keeps its
    slot until it ends, even if the request is cancelled first. That's why
    the work's own completion releases the slot, not the request handler:
    the number of taken slots always equals the number of running threads.
    """
    try:
        async with asyncio.timeout(get_settings().sync_slot_wait_s):
            await res.sync_slots.acquire()
    except TimeoutError:
        count_refusal("sync_busy")
        raise ProblemError(
            503,
            "sync-capacity-exceeded",
            "No capacity for sync work right now",
            "Every worker slot is busy. Retry shortly, or use POST /async.",
            headers={"Retry-After": "1"},
        ) from None
    future = asyncio.get_running_loop().run_in_executor(
        res.executor, work.derive, body.text, body.salt, body.iterations
    )
    future.add_done_callback(lambda _: res.sync_slots.release())
    started = time.monotonic()
    digest_hex = await future
    job_duration.record(time.monotonic() - started, {"mode": "sync"})
    return digest_hex


@router.post(
    "/sync",
    summary="Run the work and wait for the result",
    response_model=SyncResult,
    responses=problem_responses(401, 413, 422, 429, 503),
    openapi_extra=json_request_body("SyncRequest"),
)
async def run_sync(
    res: Res, caller: Caller, body: Annotated[SyncRequest, Depends(json_body(SyncRequest))]
) -> SyncResult:
    """Derives a key from `text` with PBKDF2-HMAC-SHA256 and returns it in the response.

    Use this endpoint when the work is short and you can hold the connection
    open. When every worker slot stays busy, the endpoint answers `503`
    instead of queueing. For longer work, use `POST /async`.
    """
    received = time.monotonic()
    digest_hex = await _derive_in_slot(res, body)
    input_hmac = work.input_hmac(body.text, body.salt, body.iterations, None)
    async with connect(res.engine) as conn:
        row = await requests.AsyncQuerier(conn).insert_sync_result(
            api_key_id=caller.id,
            input_hmac=memoryview(input_hmac),
            salt=body.salt,
            iterations=body.iterations,
            digest_hex=digest_hex,
            # The row's created_at is the time the request arrived, on the database clock.
            elapsed=timedelta(seconds=time.monotonic() - received),
        )
    return SyncResult.model_validate(row, from_attributes=True)
