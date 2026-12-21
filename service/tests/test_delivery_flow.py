"""A job from the queue to the receiver, through both workers, on a real Postgres.

The workers claim from the whole queue, so run this test while no other
worker is running on the same database. The test skips when Postgres is
unreachable.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, LiteralString

import psycopg
import pytest
from aiohttp import web
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from callbacks.core import work
from callbacks.core.config import Settings, get_settings
from callbacks.core.db import create_pool
from callbacks.core.signing import verify
from callbacks.workers.compute import ComputeWorker
from callbacks.workers.delivery import DeliveryWorker, create_session

WEBHOOK_SECRET = "whsec_ZGVsaXZlcnktZmxvdy10ZXN0"  # noqa: S105 - a test value
KNOWN_DIGEST = "3d2e0ebf91ec913770ac9ef3e588ea7f9d96cc14c791d234aececae9ede50742"


class Receiver:
    """A callback receiver that answers each path with a scripted list of statuses."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str], bytes]] = []
        self.scripts: dict[str, list[int]] = {"/flaky": [503, 200], "/gone": [404]}
        self.port = 0

    async def handle(self, request: web.Request) -> web.Response:
        self.calls.append((request.path, dict(request.headers), await request.read()))
        script = self.scripts.get(request.path, [])
        return web.Response(status=script.pop(0) if script else 200)

    def calls_for(self, request_id: uuid.UUID) -> list[tuple[str, dict[str, str], bytes]]:
        return [call for call in self.calls if call[1]["webhook-id"] == str(request_id)]


@pytest.fixture
async def pool() -> AsyncIterator[AsyncConnectionPool]:
    try:
        probe = await psycopg.AsyncConnection.connect(
            get_settings().database_url, connect_timeout=2
        )
    except psycopg.OperationalError:
        pytest.skip("Postgres is unreachable")
    await probe.close()
    pool = create_pool(max_size=4)
    await pool.open()
    yield pool
    await pool.close()


@pytest.fixture
async def receiver() -> AsyncIterator[Receiver]:
    receiver = Receiver()
    app = web.Application()
    app.router.add_post("/{path:.*}", receiver.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    receiver.port = runner.addresses[0][1]
    yield receiver
    await runner.cleanup()


@pytest.fixture
def settings(receiver: Receiver) -> Settings:
    return Settings(
        env="dev",
        callback_allow_private=f"localhost:{receiver.port}",
        retry_base_s=0.01,
        callback_total_timeout_s=5,
    )


@pytest.fixture
async def api_key_id(pool: AsyncConnectionPool) -> AsyncIterator[uuid.UUID]:
    """Creates a caller with a unique name, and removes it and its rows afterwards."""
    name = f"delivery-flow-test-{uuid.uuid4().hex}"
    row = await fetch_one(
        pool,
        "insert into api_keys (name, key_hash, webhook_secret)"
        " values (%s, sha256(%s::bytea), %s) returning id",
        name,
        name,
        WEBHOOK_SECRET,
    )
    key_id: uuid.UUID = row["id"]
    yield key_id
    async with pool.connection() as conn:
        await conn.execute(
            "delete from delivery_attempts where request_id in"
            " (select id from requests where api_key_id = %s)",
            (key_id,),
        )
        await conn.execute("delete from deliveries where api_key_id = %s", (key_id,))
        await conn.execute("delete from requests where api_key_id = %s", (key_id,))
        await conn.execute("delete from api_keys where id = %s", (key_id,))


@pytest.fixture
async def compute(pool: AsyncConnectionPool, settings: Settings) -> AsyncIterator[ComputeWorker]:
    executor = work.create_executor()
    yield ComputeWorker(pool, executor, settings, f"test-compute-{uuid.uuid4().hex}")
    executor.shutdown()


@pytest.fixture
async def delivery(pool: AsyncConnectionPool, settings: Settings) -> AsyncIterator[DeliveryWorker]:
    session = create_session(settings)
    yield DeliveryWorker(pool, session, settings, f"test-delivery-{uuid.uuid4().hex}")
    await session.close()


async def fetch_one(
    pool: AsyncConnectionPool, query: LiteralString, *params: Any
) -> dict[str, Any]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(query, params)
        row = await cur.fetchone()
    assert row is not None
    return row


async def insert_job(
    pool: AsyncConnectionPool, api_key_id: uuid.UUID, callback_url: str
) -> uuid.UUID:
    row = await fetch_one(
        pool,
        "insert into requests (api_key_id, mode, status, input_hmac, text, salt, iterations,"
        " callback_url, callback_host)"
        " values (%s, 'async', 'queued', %s, 'hello world', 'demo-salt', 100000, %s, 'localhost')"
        " returning id",
        api_key_id,
        work.input_hmac("hello world", "demo-salt", 100000, callback_url),
        callback_url,
    )
    return row["id"]


async def delivery_status(pool: AsyncConnectionPool, request_id: uuid.UUID) -> str | None:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("select status from deliveries where request_id = %s", (request_id,))
        row = await cur.fetchone()
    return row["status"] if row else None


async def attempts(pool: AsyncConnectionPool, request_id: uuid.UUID) -> list[tuple[Any, ...]]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "select attempt_no, outcome, http_status, error_kind from delivery_attempts"
            " where request_id = %s order by attempt_no",
            (request_id,),
        )
        return [tuple(row.values()) for row in await cur.fetchall()]


async def step_until(
    worker: ComputeWorker | DeliveryWorker, done: Callable[[], Awaitable[bool]]
) -> None:
    """Runs worker steps until ``done``. The queue is shared, so one step may not reach our row."""
    for _ in range(200):
        await worker.step()
        await worker.drain()
        if await done():
            return
        await asyncio.sleep(0.02)
    pytest.fail("The worker didn't reach the expected state")


async def compute_job(
    pool: AsyncConnectionPool, compute: ComputeWorker, request_id: uuid.UUID
) -> None:
    async def has_delivery() -> bool:
        return await delivery_status(pool, request_id) is not None

    await step_until(compute, has_delivery)


async def deliver_until(
    pool: AsyncConnectionPool, delivery: DeliveryWorker, request_id: uuid.UUID, *statuses: str
) -> str:
    async def reached() -> bool:
        return await delivery_status(pool, request_id) in statuses

    await step_until(delivery, reached)
    status = await delivery_status(pool, request_id)
    assert status is not None
    return status


async def test_callback_arrives_signed_with_the_right_digest(
    pool: AsyncConnectionPool,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    request_id = await insert_job(pool, api_key_id, f"http://localhost:{receiver.port}/ok")
    await compute_job(pool, compute, request_id)
    request = await fetch_one(pool, "select status, text from requests where id = %s", request_id)
    assert request == {"status": "succeeded", "text": None}

    await deliver_until(pool, delivery, request_id, "delivered", "dead")
    assert await attempts(pool, request_id) == [(1, "delivered", 200, None)]

    [(_, headers, body)] = receiver.calls_for(request_id)
    assert verify(
        WEBHOOK_SECRET,
        headers["webhook-id"],
        int(headers["webhook-timestamp"]),
        body,
        headers["webhook-signature"],
    )
    assert headers["Content-Type"] == "application/json"
    payload = json.loads(body)
    assert payload["id"] == str(request_id)
    assert payload["status"] == "succeeded"
    assert payload["result"] == {"digest_hex": KNOWN_DIGEST, "iterations": 100000}
    assert payload["error"] is None


async def test_503_then_200_is_retried_and_delivered(
    pool: AsyncConnectionPool,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    request_id = await insert_job(pool, api_key_id, f"http://localhost:{receiver.port}/flaky")
    await compute_job(pool, compute, request_id)

    first = await deliver_until(pool, delivery, request_id, "retry_scheduled", "delivered", "dead")
    assert first == "retry_scheduled"
    last = await deliver_until(pool, delivery, request_id, "delivered", "dead")
    assert last == "delivered"
    assert await attempts(pool, request_id) == [
        (1, "retry", 503, "http_5xx"),
        (2, "delivered", 200, None),
    ]

    calls = receiver.calls_for(request_id)
    assert len(calls) == 2
    for _, headers, body in calls:
        assert verify(
            WEBHOOK_SECRET,
            str(request_id),
            int(headers["webhook-timestamp"]),
            body,
            headers["webhook-signature"],
        )


async def test_404_goes_straight_to_dead(
    pool: AsyncConnectionPool,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    request_id = await insert_job(pool, api_key_id, f"http://localhost:{receiver.port}/gone")
    await compute_job(pool, compute, request_id)
    status = await deliver_until(pool, delivery, request_id, "retry_scheduled", "delivered", "dead")
    assert status == "dead"
    assert await attempts(pool, request_id) == [(1, "dead", 404, "http_4xx")]
    assert len(receiver.calls_for(request_id)) == 1


async def test_private_address_is_blocked_and_nothing_is_sent(
    pool: AsyncConnectionPool,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    # The same host as the receiver, but a port that isn't on the allowlist.
    # The URL passes the syntax check, so it's the resolver that refuses it.
    request_id = await insert_job(pool, api_key_id, "https://localhost:8443/hook")
    await compute_job(pool, compute, request_id)
    status = await deliver_until(pool, delivery, request_id, "retry_scheduled", "delivered", "dead")
    assert status == "dead"
    assert await attempts(pool, request_id) == [(1, "dead", None, "blocked_url")]
    assert receiver.calls == []


async def test_revoked_key_sends_nothing(
    pool: AsyncConnectionPool,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    request_id = await insert_job(pool, api_key_id, f"http://localhost:{receiver.port}/ok")
    await compute_job(pool, compute, request_id)
    async with pool.connection() as conn:
        await conn.execute("update api_keys set revoked_at = now() where id = %s", (api_key_id,))
    status = await deliver_until(pool, delivery, request_id, "retry_scheduled", "delivered", "dead")
    assert status == "dead"
    assert await attempts(pool, request_id) == [(1, "dead", None, "key_revoked")]
    assert receiver.calls == []


async def test_job_with_expired_lease_is_claimed_and_completed_again(
    pool: AsyncConnectionPool,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
) -> None:
    request_id = await insert_job(pool, api_key_id, f"http://localhost:{receiver.port}/ok")
    async with pool.connection() as conn:
        # The state a worker leaves behind when it dies in the middle of a job.
        await conn.execute(
            "update requests set status = 'running', attempts = 1, lease_owner = 'dead-worker',"
            " started_at = now(), lease_expires_at = now() - interval '1 second' where id = %s",
            (request_id,),
        )
    await compute_job(pool, compute, request_id)
    request = await fetch_one(
        pool,
        "select status, digest_hex, attempts, lease_owner from requests where id = %s",
        request_id,
    )
    assert request == {
        "status": "succeeded",
        "digest_hex": KNOWN_DIGEST,
        "attempts": 2,
        "lease_owner": None,
    }
