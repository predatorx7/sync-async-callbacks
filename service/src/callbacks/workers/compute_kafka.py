"""The ``cdc`` job transport of the compute worker: jobs arrive through Kafka.

The API writes an outbox row with each request, Debezium publishes the row to
the ``jobs`` topic, and this module consumes the topic. A message only names
a job. The worker still claims the job in Postgres, under the same lease as
the ``pg`` transport, so a message that arrives twice, late, or at two
workers starts the job once.

Kafka decides how fast jobs arrive, never whether they run. A slow timer
also claims straight from Postgres the jobs that waited too long and the jobs
whose lease expired, so a stalled Debezium or Kafka delays work but doesn't
strand it.
"""

import asyncio
import json
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from uuid import UUID

import psycopg
from confluent_kafka import Consumer, KafkaException, Message, TopicPartition
from psycopg_pool import PoolTimeout

from callbacks.core.config import Settings
from callbacks.core.logging import get_logger
from callbacks.workers.runtime import sleep_until_stop

if TYPE_CHECKING:
    from callbacks.workers.compute import ComputeWorker

TOPIC = "jobs"
GROUP_ID = "compute"
POLL_TIMEOUT_S = 0.5
PAUSE_AFTER_S = 1.0
SESSION_TIMEOUT_MS = 10_000
COMMIT_INTERVAL_S = 1.0
FALLBACK_INTERVAL_S = 5.0
ERROR_SLEEP_S = 1.0

log = get_logger("compute")

type Partition = tuple[str, int]


class OffsetTracker:
    """Knows how far each partition can be committed while jobs finish out of order.

    Kafka stores one position per partition: every message before it counts
    as done. So the position can only move up to the oldest message whose job
    is still running, however many later ones have finished.
    """

    def __init__(self) -> None:
        self._unfinished: dict[Partition, set[int]] = {}
        self._next: dict[Partition, int] = {}
        self._committed: dict[Partition, int] = {}

    def received(self, partition: Partition, offset: int) -> None:
        self._unfinished.setdefault(partition, set()).add(offset)
        self._next[partition] = offset + 1

    def finished(self, partition: Partition, offset: int) -> None:
        """Marks a message as done. A message of a dropped partition is ignored."""
        self._unfinished.get(partition, set()).discard(offset)

    def to_commit(self) -> dict[Partition, int]:
        """Returns the position of each partition that can move since the last commit."""
        positions: dict[Partition, int] = {}
        for partition, next_offset in self._next.items():
            position = min(self._unfinished[partition], default=next_offset)
            if position != self._committed.get(partition):
                positions[partition] = position
        return positions

    def committed(self, positions: dict[Partition, int]) -> None:
        self._committed.update(positions)

    def drop(self, partitions: Iterable[Partition]) -> None:
        """Forgets partitions that now belong to another worker."""
        for partition in partitions:
            self._unfinished.pop(partition, None)
            self._next.pop(partition, None)
            self._committed.pop(partition, None)


def request_id_of(value: bytes | None) -> UUID | None:
    """Returns the request id in a Debezium change event, or None if there isn't one.

    The event is Debezium's envelope as JSON without a schema. Its ``after``
    member is the new outbox row.
    """
    try:
        return UUID(json.loads(value or b"")["after"]["request_id"])
    except (ValueError, KeyError, TypeError):
        return None


class JobConsumer:
    """Reads job messages and hands each job to the compute worker.

    The Kafka client blocks, so one dedicated thread makes every call to it.
    The client runs the rebalance callbacks on that thread too. They only
    schedule work on the event loop, so all state stays on the loop.
    """

    def __init__(self, worker: "ComputeWorker", settings: Settings) -> None:
        self._worker = worker
        self._batch = settings.job_batch
        self._offsets = OffsetTracker()
        # None means unknown: a new assignment doesn't keep the old pause state.
        self._paused: bool | None = None
        self._loop = asyncio.get_running_loop()
        self._thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kafka")
        self._consumer = Consumer(
            {
                "bootstrap.servers": settings.kafka_bootstrap_servers,
                "group.id": GROUP_ID,
                # Offsets are committed by hand, and only for finished jobs.
                "enable.auto.commit": False,
                # A new group starts at the oldest message, so nothing is skipped.
                "auto.offset.reset": "earliest",
                # A worker that died keeps its partitions until this runs out, and
                # the default of 45 s is longer than the Postgres fallback waits.
                "session.timeout.ms": SESSION_TIMEOUT_MS,
            }
        )
        self._consumer.subscribe([TOPIC], on_assign=self._on_assign, on_revoke=self._on_revoke)

    async def run(self, stop: asyncio.Event) -> None:
        """Consumes until ``stop`` is set. Jobs that started keep running."""
        next_commit = time.monotonic() + COMMIT_INTERVAL_S
        while not stop.is_set():
            messages = await self._next_messages()
            # Each call notes its message before it first waits, so the tracker
            # sees the offsets of a partition in order.
            await asyncio.gather(*(self._handle(message, stop) for message in messages))
            if time.monotonic() >= next_commit:
                await self.commit()
                next_commit = time.monotonic() + COMMIT_INTERVAL_S

    async def commit(self) -> None:
        """Commits every position that moved. A failed commit is tried again later."""
        positions = self._offsets.to_commit()
        if not positions:
            return
        offsets = [
            TopicPartition(topic, number, offset) for (topic, number), offset in positions.items()
        ]
        try:
            await self._call(lambda: self._consumer.commit(offsets=offsets, asynchronous=False))
        except KafkaException as exc:
            log.warning("commit_failed", error=str(exc))
            return
        self._offsets.committed(positions)

    async def close(self) -> None:
        """Commits what's finished and leaves the consumer group."""
        await self.commit()
        await self._call(self._consumer.close)
        self._thread.shutdown()

    async def _next_messages(self) -> list[Message]:
        """Waits for a message, and returns it with the others that already arrived.

        Backpressure is by pull: while every slot is busy, the worker takes
        nothing, and the messages stay in Kafka. When the slots stay busy for
        longer than ``PAUSE_AFTER_S``, the worker pauses its partitions and
        goes on calling ``poll``, because that's how the client serves
        rebalances and shows the group that this member is alive. It doesn't
        pause sooner: a pause makes the client drop the messages it fetched
        ahead and fetch them again, which costs more than a short wait.
        """
        if self._worker.full:
            await self._worker.wait_for_slot(PAUSE_AFTER_S)
        full = self._worker.full
        await self._set_paused(full)

        def fetch() -> list[Message]:
            first = self._consumer.poll(0 if full else POLL_TIMEOUT_S)
            if first is None:
                return []
            return [first, *self._consumer.consume(self._batch - 1, 0)]

        return await self._call(fetch)

    async def _set_paused(self, paused: bool) -> None:
        if paused is self._paused:
            return

        def apply() -> None:
            partitions = self._consumer.assignment()
            if paused:
                self._consumer.pause(partitions)
            else:
                self._consumer.resume(partitions)

        await self._call(apply)
        if self._paused is not None or paused:
            log.info("consumer_paused" if paused else "consumer_resumed")
        self._paused = paused

    async def _handle(self, message: Message, stop: asyncio.Event) -> None:
        """Claims the job that a message names, and tracks the message until the job ends."""
        topic, number, offset = message.topic(), message.partition(), message.offset()
        if message.error() is not None or topic is None or number is None or offset is None:
            log.warning("kafka_error", error=str(message.error()))
            return
        partition = (topic, number)
        self._offsets.received(partition, offset)
        request_id = request_id_of(message.value())
        if request_id is None:
            log.warning("message_ignored", partition=number, offset=offset)
            self._offsets.finished(partition, offset)
            return
        while True:
            try:
                task = await self._worker.claim_by_id(request_id)
                break
            except (psycopg.Error, PoolTimeout) as exc:
                log.warning("claim_failed", request_id=str(request_id), error=type(exc).__name__)
                await sleep_until_stop(stop, ERROR_SLEEP_S)
                if stop.is_set():
                    return  # The message stays uncommitted, so Kafka sends it again.
        if task is None:
            # The job is finished, or another worker holds it under a live lease.
            log.info("job_skipped", request_id=str(request_id), partition=number, offset=offset)
            self._offsets.finished(partition, offset)
            return
        log.info(
            "job_claimed",
            request_id=str(request_id),
            source="kafka",
            partition=number,
            offset=offset,
        )
        task.add_done_callback(lambda _: self._offsets.finished(partition, offset))

    def _on_assign(self, _consumer: Consumer, partitions: list[TopicPartition]) -> None:
        self._loop.call_soon_threadsafe(self._assigned, len(partitions))

    def _on_revoke(self, _consumer: Consumer, partitions: list[TopicPartition]) -> None:
        revoked = [(partition.topic, partition.partition) for partition in partitions]
        self._loop.call_soon_threadsafe(self._revoked, revoked)

    def _assigned(self, count: int) -> None:
        self._paused = None
        log.info("partitions_assigned", count=count)

    def _revoked(self, partitions: list[Partition]) -> None:
        """Drops the state of partitions that another worker now reads.

        Their finished offsets aren't committed first. The next owner gets
        those messages again, finds the jobs finished or leased, and skips them.
        """
        self._offsets.drop(partitions)
        self._paused = None
        log.info("partitions_revoked", count=len(partitions))

    async def _call[T](self, function: Callable[[], T]) -> T:
        return await self._loop.run_in_executor(self._thread, function)


async def run_fallback(worker: "ComputeWorker", settings: Settings, stop: asyncio.Event) -> None:
    """Claims from Postgres the jobs that Kafka didn't bring in time.

    These are the jobs that are still queued after ``cdc_fallback_after_s``,
    and the jobs whose worker died. When their messages do arrive later, the
    claim by id finds the jobs finished and skips them.
    """
    while not stop.is_set():
        try:
            claimed = await worker.step(settings.cdc_fallback_after_s)
        except (psycopg.Error, PoolTimeout) as exc:
            log.warning("claim_failed", error=type(exc).__name__)
            claimed = 0
        if claimed:
            log.info("jobs_claimed", source="fallback", count=claimed)
            # There may be a backlog: claim again as soon as a slot frees.
            await worker.wait_for_slot(FALLBACK_INTERVAL_S)
        else:
            await sleep_until_stop(stop, FALLBACK_INTERVAL_S)


async def run_cdc(worker: "ComputeWorker", settings: Settings, stop: asyncio.Event) -> None:
    """Runs the worker on the ``cdc`` transport until ``stop`` is set.

    On shutdown the worker stops polling, lets the running jobs finish,
    commits their offsets, and leaves the group.
    """
    consumer = JobConsumer(worker, settings)
    try:
        await asyncio.gather(consumer.run(stop), run_fallback(worker, settings, stop))
        await worker.drain()
    finally:
        await consumer.close()
