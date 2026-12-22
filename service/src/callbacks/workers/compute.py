"""The compute worker: claims queued jobs, runs the work, and saves the results.

Run it with ``python -m callbacks.workers.compute``. Any number of copies can
run at the same time. A job is held under a lease, so a job whose worker dies
is claimed again by another worker once the lease expires.

The ``job_transport`` setting decides how the worker learns about jobs: it
polls Postgres (``pg``), or it consumes a Kafka topic (``cdc``, in
``compute_kafka``). Claiming, running, and saving a job is the same code in both.
"""

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Executor
from datetime import timedelta
from typing import Any
from uuid import UUID

from opentelemetry.trace import StatusCode
from psycopg.types.json import Jsonb
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacks.core import work
from callbacks.core.config import Settings, check_startup_settings, get_settings
from callbacks.core.db import DatabaseError, connect, create_engine
from callbacks.core.logging import configure_logging, get_logger
from callbacks.core.redis_client import create_redis
from callbacks.core.telemetry import configure_telemetry, job_duration, parent_context, tracer
from callbacks.queries import jobs
from callbacks.workers.gauges import publish_gauges
from callbacks.workers.runtime import (
    required,
    retry_write,
    sleep_until_stop,
    stop_on_signals,
    worker_owner,
)

IDLE_SLEEP_S = 0.1
ERROR_SLEEP_S = 1.0
OUTBOX_RETENTION = timedelta(hours=24)
OUTBOX_CLEANUP_INTERVAL_S = 600.0

log = get_logger("compute")

# A claimed job. Both claim queries return the same columns.
type Job = jobs.ClaimJobsRow | jobs.ClaimJobByIdRow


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
        self, engine: AsyncEngine, executor: Executor, settings: Settings, owner: str
    ) -> None:
        self._engine = engine
        self._lease = timedelta(seconds=settings.job_lease_s)
        self._executor = executor
        self._settings = settings
        self._owner = owner
        # One permit per executor slot. A claim takes its permits before it
        # asks Postgres, so claims that run at the same time can't start more
        # jobs than there are slots. A permit goes back when its job ends.
        self._slots = asyncio.Semaphore(work.worker_count())
        self._in_flight: set[asyncio.Task[None]] = set()

    @property
    def full(self) -> bool:
        """Whether every slot is taken, by a running job or by a claim in progress."""
        return self._slots.locked()

    async def step(self, min_queued_age_s: float = 0.0) -> int:
        """Claims one batch and starts it. Returns the number of jobs claimed.

        The worker claims only what the executor can start at once. A claimed
        job that waits in a local queue would burn its lease while it waits.

        Args:
            min_queued_age_s: Leaves a queued job alone until it has waited this
                long. Jobs whose lease expired are claimed either way.
        """
        wanted = 0
        while wanted < self._settings.job_batch and not self._slots.locked():
            await self._slots.acquire()  # Returns at once: a slot is free.
            wanted += 1
        if wanted == 0:
            return 0
        claimed: list[jobs.ClaimJobsRow] = []
        try:
            async with connect(self._engine) as conn:
                found = jobs.AsyncQuerier(conn).claim_jobs(
                    owner=self._owner,
                    max_jobs=wanted,
                    lease=self._lease,
                    min_queued_age=timedelta(seconds=min_queued_age_s),
                )
                claimed = [job async for job in found]
        finally:
            for _ in range(wanted - len(claimed)):
                self._slots.release()
        for job in claimed:
            self._start(job)
        return len(claimed)

    async def claim_by_id(self, request_id: UUID) -> asyncio.Task[None] | None:
        """Claims one job and starts it. Returns its task, or None if there's nothing to do.

        There's nothing to do when the job is finished or another worker holds
        a live lease on it. When every slot is busy, this waits for one first.
        """
        await self._slots.acquire()
        job: jobs.ClaimJobByIdRow | None = None
        try:
            async with connect(self._engine) as conn:
                job = await jobs.AsyncQuerier(conn).claim_job_by_id(
                    id=request_id, owner=self._owner, lease=self._lease
                )
        finally:
            if job is None:
                self._slots.release()
        return self._start(job) if job else None

    async def wait_for_slot(self, timeout_s: float | None = None) -> None:
        """Returns when a slot is free, or when the timeout passes."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(timeout_s):
                await self._slots.acquire()
                self._slots.release()

    def _start(self, job: Job) -> asyncio.Task[None]:
        """Starts a claimed job in the slot that its claim took."""
        task = asyncio.create_task(self._run_job(job))
        self._in_flight.add(task)
        task.add_done_callback(self._free_slot)
        return task

    def _free_slot(self, task: asyncio.Task[None]) -> None:
        self._in_flight.discard(task)
        self._slots.release()

    async def drain(self) -> None:
        """Waits for every job that has started."""
        if self._in_flight:
            await asyncio.gather(*self._in_flight, return_exceptions=True)

    async def run(self, stop: asyncio.Event) -> None:
        """Claims and runs jobs until ``stop`` is set, then finishes what started."""
        while not stop.is_set():
            if self.full:
                # Every slot is busy: wait for a job to finish, not for a timer.
                await self.wait_for_slot()
                continue
            try:
                claimed = await self.step()
            except DatabaseError as exc:
                log.warning("claim_failed", error=type(exc).__name__)
                await sleep_until_stop(stop, ERROR_SLEEP_S)
                continue
            if claimed == 0:
                await sleep_until_stop(stop, IDLE_SLEEP_S)
        await self.drain()

    async def _run_job(self, job: Job) -> None:
        """Runs one job and keeps any error away from the worker loop.

        A job that fails here stays ``running`` under its lease. Once the lease
        expires, a worker claims it again, which counts as another attempt.
        After ``job_max_attempts`` attempts the job is failed for good.
        """
        with tracer.start_as_current_span(
            "job.run",
            context=parent_context(job.traceparent),
            attributes={"request.id": str(job.id)},
        ) as span:
            try:
                await self._process(job)
            except Exception as exc:  # One bad job must not stop the worker.
                span.set_status(StatusCode.ERROR, type(exc).__name__)
                log.error("job_error", request_id=str(job.id), error=type(exc).__name__)

    async def _process(self, job: Job) -> None:
        request_id = job.id
        if job.attempts > self._settings.job_max_attempts:
            problem = Jsonb(attempts_exhausted_problem(job.attempts))
            changed = await self._finish(
                lambda querier: querier.fail_job(id=request_id, error=problem)
            )
            log.warning(
                "job_failed" if changed else "job_already_finished", request_id=str(request_id)
            )
            return
        loop = asyncio.get_running_loop()
        started = time.monotonic()
        digest_hex = await loop.run_in_executor(
            self._executor, work.derive, required(job.text, "text"), job.salt, job.iterations
        )
        job_duration.record(time.monotonic() - started, {"mode": "async"})
        changed = await self._finish(
            lambda querier: querier.complete_job(id=request_id, digest_hex=digest_hex)
        )
        # False means the job was no longer running: another worker finished it
        # after this lease expired, or an earlier try of this write went through.
        log.info("job_succeeded" if changed else "job_already_finished", request_id=str(request_id))

    async def _finish(self, save: Callable[[jobs.AsyncQuerier], Awaitable[bool | None]]) -> bool:
        """Saves the outcome of a job. Returns false if the job was no longer running."""

        async def write() -> bool:
            async with connect(self._engine) as conn:
                return bool(await save(jobs.AsyncQuerier(conn)))

        return await retry_write(write)


async def delete_old_outbox_rows(engine: AsyncEngine) -> None:
    """Deletes outbox rows that Debezium read long ago.

    A row has done its job once it's in the write-ahead log. The rows stay for
    a day so that Debezium can take a new snapshot after it loses its place.
    Debezium is configured to ignore deletes, so this publishes nothing.
    """
    async with connect(engine) as conn:
        await jobs.AsyncQuerier(conn).delete_old_outbox_rows(retention=OUTBOX_RETENTION)


async def publish_gauges_until(
    stop: asyncio.Event, engine: AsyncEngine, redis: Redis, interval_s: float
) -> None:
    """Publishes the queue gauges on an interval until ``stop`` is set.

    The same loop trims the outbox, far less often. With the ``pg`` transport
    the outbox is empty and the delete finds nothing.
    """
    next_cleanup = 0.0
    while not stop.is_set():
        try:
            await publish_gauges(engine, redis)
            if time.monotonic() >= next_cleanup:
                await delete_old_outbox_rows(engine)
                next_cleanup = time.monotonic() + OUTBOX_CLEANUP_INTERVAL_S
        except (*DatabaseError, RedisError, OSError) as exc:
            log.warning("gauges_failed", error=type(exc).__name__)
        await sleep_until_stop(stop, interval_s)


async def main() -> None:
    configure_logging()
    configure_telemetry("callbacks-compute", sample_root_spans=False)
    settings = get_settings()
    check_startup_settings(settings)
    owner = worker_owner()
    stop = stop_on_signals()
    engine = create_engine()
    redis = create_redis(settings)
    executor = work.create_executor()
    log.info(
        "worker_started", owner=owner, slots=work.worker_count(), transport=settings.job_transport
    )
    try:
        worker = ComputeWorker(engine, executor, settings, owner)
        if settings.job_transport == "cdc":
            # Imported here so that the default transport never loads the Kafka client.
            from callbacks.workers.compute_kafka import run_cdc

            run = run_cdc(worker, settings, stop)
        else:
            run = worker.run(stop)
        await asyncio.gather(
            run, publish_gauges_until(stop, engine, redis, settings.gauge_interval_s)
        )
    finally:
        executor.shutdown(wait=True)
        await redis.aclose()
        await engine.dispose()
        log.info("worker_stopped", owner=owner)


if __name__ == "__main__":
    asyncio.run(main())
