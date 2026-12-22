"""A job from the queue to the receiver, through both workers, on a real Postgres.

The workers claim from the whole queue, so run this test while no other
worker is running on the same database. The test skips when Postgres is
unreachable.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any, LiteralString

import psycopg
import pytest
from aiohttp import web
from psycopg.rows import DictRow, dict_row
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacks.core import work
from callbacks.core.config import Settings, get_settings
from callbacks.core.db import connect, create_engine
from callbacks.core.signing import sign, verify
from callbacks.queries import api_keys
from callbacks.workers.compute import ComputeWorker
from callbacks.workers.delivery import DeliveryWorker, create_session

WEBHOOK_SECRET = "whsec_ZGVsaXZlcnktZmxvdy10ZXN0"  # noqa: S105 - a test value
KNOWN_DIGEST = "3d2e0ebf91ec913770ac9ef3e588ea7f9d96cc14c791d234aececae9ede50742"
STALL_S = 1.0

# The tests set up and inspect rows with their own SQL on a plain psycopg
# connection. The workers under test run the generated queries on the engine.
type Db = psycopg.AsyncConnection[DictRow]


class Receiver:
    """A callback receiver that answers each path with a scripted list of statuses."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str], bytes]] = []
        self.scripts: dict[str, list[int]] = {"/flaky": [503, 200], "/gone": [404]}
        self.port = 0

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.calls.append((request.path, dict(request.headers), await request.read()))
        if request.path == "/stall":
            return await self._stall(request)
        script = self.scripts.get(request.path, [])
        return web.Response(status=script.pop(0) if script else 200)

    async def _stall(self, request: web.Request) -> web.StreamResponse:
        """Sends the 200 status and headers, then keeps the body open past the timeout."""
        response = web.StreamResponse(status=200)
        await response.prepare(request)
        await asyncio.sleep(STALL_S)
        return response

    def calls_for(self, request_id: uuid.UUID) -> list[tuple[str, dict[str, str], bytes]]:
        return [call for call in self.calls if call[1]["webhook-id"] == str(request_id)]


@pytest.fixture
async def db() -> AsyncIterator[Db]:
    try:
        conn = await psycopg.AsyncConnection.connect(
            get_settings().database_url, connect_timeout=2, autocommit=True, row_factory=dict_row
        )
    except psycopg.OperationalError:
        pytest.skip("Postgres is unreachable")
    yield conn
    await conn.close()


@pytest.fixture
async def engine(db: Db) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(max_size=4)
    yield engine
    await engine.dispose()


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
async def api_key_id(db: Db) -> AsyncIterator[uuid.UUID]:
    """Creates a caller with a unique name, and removes it and its rows afterwards."""
    name = f"delivery-flow-test-{uuid.uuid4().hex}"
    row = await fetch_one(
        db,
        "insert into api_keys (name, key_hash, webhook_secret)"
        " values (%s, sha256(%s::bytea), %s) returning id",
        name,
        name,
        WEBHOOK_SECRET,
    )
    key_id: uuid.UUID = row["id"]
    yield key_id
    await db.execute(
        "delete from delivery_attempts where request_id in"
        " (select id from requests where api_key_id = %s)",
        (key_id,),
    )
    await db.execute("delete from deliveries where api_key_id = %s", (key_id,))
    await db.execute("delete from requests where api_key_id = %s", (key_id,))
    await db.execute("delete from api_keys where id = %s", (key_id,))


@pytest.fixture
async def compute(engine: AsyncEngine, settings: Settings) -> AsyncIterator[ComputeWorker]:
    executor = work.create_executor()
    yield ComputeWorker(engine, executor, settings, f"test-compute-{uuid.uuid4().hex}")
    executor.shutdown()


@pytest.fixture
async def delivery(engine: AsyncEngine, settings: Settings) -> AsyncIterator[DeliveryWorker]:
    session = create_session(settings)
    yield DeliveryWorker(engine, session, settings, f"test-delivery-{uuid.uuid4().hex}")
    await session.close()


async def fetch_one(db: Db, query: LiteralString, *params: Any) -> dict[str, Any]:
    cursor = await db.execute(query, params)
    row = await cursor.fetchone()
    assert row is not None
    return row


async def insert_job(db: Db, api_key_id: uuid.UUID, callback_url: str) -> uuid.UUID:
    row = await fetch_one(
        db,
        "insert into requests (api_key_id, mode, status, input_hmac, text, salt, iterations,"
        " callback_url, callback_host)"
        " values (%s, 'async', 'queued', %s, 'hello world', 'demo-salt', 100000, %s, 'localhost')"
        " returning id",
        api_key_id,
        work.input_hmac("hello world", "demo-salt", 100000, callback_url),
        callback_url,
    )
    return row["id"]


async def delivery_status(db: Db, request_id: uuid.UUID) -> str | None:
    cursor = await db.execute("select status from deliveries where request_id = %s", (request_id,))
    row = await cursor.fetchone()
    return row["status"] if row else None


async def attempts(db: Db, request_id: uuid.UUID) -> list[tuple[Any, ...]]:
    cursor = await db.execute(
        "select attempt_no, outcome, http_status, error_kind from delivery_attempts"
        " where request_id = %s order by attempt_no",
        (request_id,),
    )
    return [tuple(row.values()) for row in await cursor.fetchall()]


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


async def compute_job(db: Db, compute: ComputeWorker, request_id: uuid.UUID) -> None:
    async def has_delivery() -> bool:
        return await delivery_status(db, request_id) is not None

    await step_until(compute, has_delivery)


async def deliver_until(
    db: Db, delivery: DeliveryWorker, request_id: uuid.UUID, *statuses: str
) -> str:
    async def reached() -> bool:
        return await delivery_status(db, request_id) in statuses

    await step_until(delivery, reached)
    status = await delivery_status(db, request_id)
    assert status is not None
    return status


async def test_callback_arrives_signed_with_the_right_digest(
    db: Db,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    request_id = await insert_job(db, api_key_id, f"http://localhost:{receiver.port}/ok")
    await compute_job(db, compute, request_id)
    request = await fetch_one(db, "select status, text from requests where id = %s", request_id)
    assert request == {"status": "succeeded", "text": None}

    await deliver_until(db, delivery, request_id, "delivered", "dead")
    assert await attempts(db, request_id) == [(1, "delivered", 200, None)]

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


async def test_rotated_secret_signs_with_both_secrets_until_the_overlap_ends(
    db: Db,
    receiver: Receiver,
    engine: AsyncEngine,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    new_secret = "whsec_cm90YXRlZC1zZWNyZXQ="  # noqa: S105 - a test value
    url = f"http://localhost:{receiver.port}/ok"

    async def deliver(request_id: uuid.UUID) -> tuple[list[str], list[bool]]:
        """Delivers the job. Returns its signatures, and whether each secret verifies it."""
        await compute_job(db, compute, request_id)
        await deliver_until(db, delivery, request_id, "delivered", "dead")
        [(_, headers, _)] = receiver.calls_for(request_id)
        message = _message(receiver, request_id)
        signature = headers["webhook-signature"]
        return signature.split(), [
            verify(secret, *message, signature) for secret in (new_secret, WEBHOOK_SECRET)
        ]

    # This job is queued before the rotation: the rotation must still apply to it.
    queued_before = await insert_job(db, api_key_id, url)
    async with connect(engine) as conn:
        await api_keys.AsyncQuerier(conn).rotate_webhook_secret(
            id=api_key_id, webhook_secret=new_secret, overlap=timedelta(hours=1)
        )
    signatures, verified = await deliver(queued_before)
    assert len(signatures) == 2
    assert verified == [True, True]
    # The current secret's signature comes first.
    assert signatures[0] == sign(new_secret, *_message(receiver, queued_before))

    await db.execute(
        "update api_keys set previous_webhook_secret_expires_at = now() - interval '1 second'"
        " where id = %s",
        (api_key_id,),
    )
    signatures, verified = await deliver(await insert_job(db, api_key_id, url))
    assert len(signatures) == 1
    assert verified == [True, False]


def _message(receiver: Receiver, request_id: uuid.UUID) -> tuple[str, int, bytes]:
    [(_, headers, body)] = receiver.calls_for(request_id)
    return headers["webhook-id"], int(headers["webhook-timestamp"]), body


async def test_503_then_200_is_retried_and_delivered(
    db: Db,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    request_id = await insert_job(db, api_key_id, f"http://localhost:{receiver.port}/flaky")
    await compute_job(db, compute, request_id)

    first = await deliver_until(db, delivery, request_id, "retry_scheduled", "delivered", "dead")
    assert first == "retry_scheduled"
    last = await deliver_until(db, delivery, request_id, "delivered", "dead")
    assert last == "delivered"
    assert await attempts(db, request_id) == [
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
    db: Db,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    request_id = await insert_job(db, api_key_id, f"http://localhost:{receiver.port}/gone")
    await compute_job(db, compute, request_id)
    status = await deliver_until(db, delivery, request_id, "retry_scheduled", "delivered", "dead")
    assert status == "dead"
    assert await attempts(db, request_id) == [(1, "dead", 404, "http_4xx")]
    assert len(receiver.calls_for(request_id)) == 1


async def test_private_address_is_blocked_and_nothing_is_sent(
    db: Db,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    # The same host as the receiver, but a port that isn't on the allowlist.
    # The URL passes the syntax check, so it's the resolver that refuses it.
    request_id = await insert_job(db, api_key_id, "https://localhost:8443/hook")
    await compute_job(db, compute, request_id)
    status = await deliver_until(db, delivery, request_id, "retry_scheduled", "delivered", "dead")
    assert status == "dead"
    assert await attempts(db, request_id) == [(1, "dead", None, "blocked_url")]
    assert receiver.calls == []


async def test_revoked_key_sends_nothing(
    db: Db,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    request_id = await insert_job(db, api_key_id, f"http://localhost:{receiver.port}/ok")
    await compute_job(db, compute, request_id)
    await db.execute("update api_keys set revoked_at = now() where id = %s", (api_key_id,))
    status = await deliver_until(db, delivery, request_id, "retry_scheduled", "delivered", "dead")
    assert status == "dead"
    assert await attempts(db, request_id) == [(1, "dead", None, "key_revoked")]
    assert receiver.calls == []


async def test_job_with_expired_lease_is_claimed_and_completed_again(
    db: Db,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
) -> None:
    request_id = await insert_job(db, api_key_id, f"http://localhost:{receiver.port}/ok")
    # The state a worker leaves behind when it dies in the middle of a job.
    await db.execute(
        "update requests set status = 'running', attempts = 1, lease_owner = 'dead-worker',"
        " started_at = now(), lease_expires_at = now() - interval '1 second' where id = %s",
        (request_id,),
    )
    await compute_job(db, compute, request_id)
    request = await fetch_one(
        db,
        "select status, digest_hex, attempts, lease_owner from requests where id = %s",
        request_id,
    )
    assert request == {
        "status": "succeeded",
        "digest_hex": KNOWN_DIGEST,
        "attempts": 2,
        "lease_owner": None,
    }


async def test_unexpected_send_error_is_recorded_as_a_retry(
    db: Db,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    request_id = await insert_job(db, api_key_id, f"http://localhost:{receiver.port}/ok")
    await compute_job(db, compute, request_id)
    # Not valid base64, so signing raises an error that no handler expects.
    await db.execute(
        "update api_keys set webhook_secret = 'whsec_abc' where id = %s", (api_key_id,)
    )
    status = await deliver_until(db, delivery, request_id, "retry_scheduled", "delivered", "dead")
    assert status == "retry_scheduled"
    assert await attempts(db, request_id) == [(1, "retry", None, "internal_error")]
    assert receiver.calls == []


async def test_stalled_body_after_a_200_status_is_delivered(
    db: Db,
    engine: AsyncEngine,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
) -> None:
    request_id = await insert_job(db, api_key_id, f"http://localhost:{receiver.port}/stall")
    await compute_job(db, compute, request_id)
    settings = Settings(
        env="dev",
        callback_allow_private=f"localhost:{receiver.port}",
        callback_total_timeout_s=STALL_S / 4,
    )
    async with create_session(settings) as session:
        impatient = DeliveryWorker(engine, session, settings, f"test-delivery-{uuid.uuid4().hex}")
        status = await deliver_until(db, impatient, request_id, "retry_scheduled", "delivered")
    assert status == "delivered"
    assert await attempts(db, request_id) == [(1, "delivered", 200, None)]


async def test_redelivery_continues_the_attempt_numbers(
    db: Db,
    receiver: Receiver,
    api_key_id: uuid.UUID,
    compute: ComputeWorker,
    delivery: DeliveryWorker,
) -> None:
    request_id = await insert_job(db, api_key_id, f"http://localhost:{receiver.port}/gone")
    await compute_job(db, compute, request_id)
    assert await deliver_until(db, delivery, request_id, "delivered", "dead") == "dead"

    queued = await fetch_one(db, "select redeliver(%s, %s) as queued", request_id, api_key_id)
    assert queued["queued"]
    assert await deliver_until(db, delivery, request_id, "delivered", "dead") == "delivered"
    assert await attempts(db, request_id) == [
        (1, "dead", 404, "http_4xx"),
        (2, "delivered", 200, None),
    ]


async def test_host_at_its_cap_does_not_hide_other_hosts(db: Db) -> None:
    """Host A is at the cap and has a long, old backlog. Host B's newer callbacks still go out.

    Everything happens in one transaction that's rolled back, so the claim
    leaves no trace in the shared database. The rows are older than any real
    row, so the claim reaches them first.
    """
    host_cap = limit = 3
    tag = uuid.uuid4().hex
    host_a, host_b = f"a-{tag}.test", f"b-{tag}.test"

    async def add(host: str, status: str, age: str) -> None:
        await db.execute(
            "with key as (select id from api_keys where name = %(tag)s), request as ("
            "  insert into requests (api_key_id, mode, status, input_hmac, salt, iterations,"
            "    callback_url, callback_host)"
            "  select id, 'async', 'succeeded', ''::bytea, 's', 1, 'https://' || %(host)s, %(host)s"
            "  from key returning id, api_key_id)"
            " insert into deliveries (request_id, api_key_id, callback_host, status,"
            "   next_attempt_at, lease_owner, lease_expires_at)"
            " select id, api_key_id, %(host)s, %(status)s::delivery_status,"
            "   now() - %(age)s::interval,"
            "   case when %(status)s = 'in_flight' then 'other-worker' end,"
            "   case when %(status)s = 'in_flight' then now() + interval '1 minute' end"
            " from request",
            {"tag": tag, "host": host, "status": status, "age": age},
        )

    async with db.transaction(force_rollback=True):
        await db.execute(
            "insert into api_keys (name, key_hash, webhook_secret)"
            " values (%s, sha256(%s::bytea), %s)",
            (tag, tag, WEBHOOK_SECRET),
        )
        for _ in range(host_cap):
            await add(host_a, "in_flight", "30 years")
        for _ in range(limit * 4 + 1):  # More than one claim looks at.
            await add(host_a, "pending", "30 years")
        for _ in range(limit):
            await add(host_b, "pending", "29 years")
        cursor = await db.execute(
            "select callback_host from claim_deliveries('test-owner', %s, interval '1 minute', %s)",
            (limit, host_cap),
        )
        claimed = [row["callback_host"] for row in await cursor.fetchall()]
    assert claimed == [host_b] * limit
