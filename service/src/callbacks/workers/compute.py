"""The compute worker: claims queued jobs, runs the work, and saves the results.

Run it with ``python -m callbacks.workers.compute``. Any number of copies can
run at the same time. A job is held under a lease, so a job whose worker dies
is claimed again by another worker once the lease expires.
"""

import asyncio
import time
from concurrent.futures import Executor
from typing import Any, LiteralString

import psycopg
from opentelemetry.trace import StatusCode
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from redis.asyncio import Redis
from redis.exceptions import RedisError

from callbacks.core import work
from callbacks.core.config import Settings, check_startup_settings, get_settings
from callbacks.core.db import create_pool
from callbacks.core.logging import configure_logging, get_logger
from callbacks.core.redis_client import create_redis
from callbacks.core.telemetry import configure_telemetry, job_duration, parent_context, tracer
from callbacks.workers.gauges import publish_gauges
from callbacks.workers.runtime import (
    retry_write,
    sleep_until_stop,
    stop_on_signals,
    worker_owner,
)

IDLE_SLEEP_S = 0.1
ERROR_SLEEP_S = 1.0

log = get_logger("compute")


def attempts_exhausted_problem(attempts: int) -> dict[str, Any]:
    """Returns the problem object (RFC 9457) stored on a job that's given up."""
    return {
        "type": "/problems/job-attempts-exhausted",
        "title": "The job could not be completed",
        "status": 500,
        "detail": f"The job was started {attempts - 1} times and never finished.",
    }


class ComputeWorker:
    """Claims jobs up to the number of free executor slots and runs them."""

    def __init__(
        self, pool: AsyncConnectionPool, executor: Executor, settings: Settings, owner: str
    ) -> None:
        self._pool = pool
        self._executor = executor
        self._settings = settings
        self._owner = owner
        self._slots = work.worker_count()
        self._in_flight: set[asyncio.Task[None]] = set()

    async def step(self) -> int:
        """Claims one batch and starts it. Returns the number of jobs claimed.

        The worker claims only what the executor can start at once. A claimed
        job that waits in a local queue would burn its lease while it waits.
        """
        free = self._slots - len(self._in_flight)
        if free <= 0:
            return 0
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "select id, text, salt, iterations, attempts, traceparent"
                " from claim_jobs(%s, %s, make_interval(secs => %s))",
                (self._owner, min(free, self._settings.job_batch), self._settings.job_lease_s),
            )
            jobs = await cur.fetchall()
        for job in jobs:
            task = asyncio.create_task(self._run_job(job))
            self._in_flight.add(task)
            task.add_done_callback(self._in_flight.discard)
        return len(jobs)

    async def drain(self) -> None:
        """Waits for every job that has started."""
        if self._in_flight:
            await asyncio.gather(*self._in_flight, return_exceptions=True)

    async def run(self, stop: asyncio.Event) -> None:
        """Claims and runs jobs until ``stop`` is set, then finishes what started."""
        while not stop.is_set():
            if len(self._in_flight) >= self._slots:
                # Every slot is busy: wait for a job to finish, not for a timer.
                await asyncio.wait(self._in_flight, return_when=asyncio.FIRST_COMPLETED)
                continue
            try:
                claimed = await self.step()
            except (psycopg.Error, PoolTimeout) as exc:
                log.warning("claim_failed", error=type(exc).__name__)
                await sleep_until_stop(stop, ERROR_SLEEP_S)
                continue
            if claimed == 0:
                await sleep_until_stop(stop, IDLE_SLEEP_S)
        await self.drain()

    async def _run_job(self, job: dict[str, Any]) -> None:
        """Runs one job and keeps any error away from the worker loop.

        A job that fails here stays ``running`` under its lease. Once the lease
        expires, a worker claims it again, which counts as another attempt.
        After ``job_max_attempts`` attempts the job is failed for good.
        """
        with tracer.start_as_current_span(
            "job.run",
            context=parent_context(job["traceparent"]),
            attributes={"request.id": str(job["id"])},
        ) as span:
            try:
                await self._process(job)
            except Exception as exc:  # One bad job must not stop the worker.
                span.set_status(StatusCode.ERROR, type(exc).__name__)
                log.error("job_error", request_id=str(job["id"]), error=type(exc).__name__)

    async def _process(self, job: dict[str, Any]) -> None:
        request_id = job["id"]
        if job["attempts"] > self._settings.job_max_attempts:
            problem = attempts_exhausted_problem(job["attempts"])
            changed = await self._finish(
                "select fail_job(%s, %s) as changed", request_id, Jsonb(problem)
            )
            log.warning(
                "job_failed" if changed else "job_already_finished", request_id=str(request_id)
            )
            return
        loop = asyncio.get_running_loop()
        started = time.monotonic()
        digest_hex = await loop.run_in_executor(
            self._executor, work.derive, job["text"], job["salt"], job["iterations"]
        )
        job_duration.record(time.monotonic() - started, {"mode": "async"})
        changed = await self._finish(
            "select complete_job(%s, %s) as changed", request_id, digest_hex
        )
        # False means the job was no longer running: another worker finished it
        # after this lease expired, or an earlier try of this write went through.
        log.info("job_succeeded" if changed else "job_already_finished", request_id=str(request_id))

    async def _finish(self, query: LiteralString, request_id: Any, value: Any) -> bool:
        """Saves the outcome of a job. Returns false if the job was no longer running."""

        async def write() -> bool:
            async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(query, (request_id, value))
                row = await cur.fetchone()
            return bool(row and row["changed"])

        return await retry_write(write)


async def publish_gauges_until(
    stop: asyncio.Event, pool: AsyncConnectionPool, redis: Redis, interval_s: float
) -> None:
    """Publishes the queue gauges on an interval until ``stop`` is set."""
    while not stop.is_set():
        try:
            await publish_gauges(pool, redis)
        except (psycopg.Error, PoolTimeout, RedisError, OSError) as exc:
            log.warning("gauges_failed", error=type(exc).__name__)
        await sleep_until_stop(stop, interval_s)


async def main() -> None:
    configure_logging()
    configure_telemetry("callbacks-compute", sample_root_spans=False)
    settings = get_settings()
    check_startup_settings(settings)
    owner = worker_owner()
    stop = stop_on_signals()
    pool = create_pool()
    await pool.open()
    redis = create_redis(settings)
    executor = work.create_executor()
    log.info("worker_started", owner=owner, slots=work.worker_count())
    try:
        worker = ComputeWorker(pool, executor, settings, owner)
        await asyncio.gather(
            worker.run(stop),
            publish_gauges_until(stop, pool, redis, settings.gauge_interval_s),
        )
    finally:
        executor.shutdown(wait=True)
        await redis.aclose()
        await pool.close()
        log.info("worker_stopped", owner=owner)


if __name__ == "__main__":
    asyncio.run(main())
