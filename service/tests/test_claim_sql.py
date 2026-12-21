"""The claim functions of the job queue, on a real Postgres.

Each test works inside one transaction and rolls it back, so it leaves no
rows behind. The tests skip when Postgres is unreachable.
"""

import secrets
import uuid
from collections.abc import Iterator

import psycopg
import pytest

from callbacks.core.config import get_settings

_INSERT_KEY = """
insert into api_keys (name, key_hash, webhook_secret)
values (%s, %s, 'whsec_dGVzdA==') returning id
"""

_INSERT_JOB = """
insert into requests
  (id, api_key_id, mode, status, input_hmac, text, salt, iterations,
   created_at, lease_owner, lease_expires_at)
values
  (%s, %s, 'async', %s::request_status, '\\x00', 't', 's', 1,
   now() - make_interval(secs => %s), %s, now() + make_interval(secs => %s))
"""


class Queue:
    """Inserts jobs in one open transaction and calls the claim functions."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn
        token = secrets.token_bytes(16)
        row = conn.execute(_INSERT_KEY, (f"test-claim-{token.hex()}", token)).fetchone()
        assert row is not None
        self._api_key_id = row[0]

    def add(self, status: str, *, age_s: float = 0, lease_s: float | None = None) -> uuid.UUID:
        """Adds a job. A negative ``lease_s`` is a lease that expired that long ago."""
        # An id below every UUIDv7 puts the job at the head of the queue, ahead
        # of any rows that other tests or a load run left behind.
        job_id = uuid.UUID(int=secrets.randbits(64))
        owner = None if lease_s is None else "other-worker"
        self._conn.execute(_INSERT_JOB, (job_id, self._api_key_id, status, age_s, owner, lease_s))
        return job_id

    def claim_by_id(self, job_id: uuid.UUID) -> list[tuple[object, ...]]:
        return self._conn.execute(
            "select status, lease_owner, attempts, lease_expires_at > now()"
            " from claim_job_by_id(%s, 'me', interval '60 seconds')",
            (job_id,),
        ).fetchall()

    def claim(self, min_queued_age: str | None = None) -> set[uuid.UUID]:
        extra = ", %s::interval" if min_queued_age else ""
        params = (min_queued_age,) if min_queued_age else ()
        rows = self._conn.execute(
            "select id from claim_jobs('me', 1000, interval '60 seconds'" + extra + ")",  # noqa: S608
            params,
        ).fetchall()
        return {row[0] for row in rows}


@pytest.fixture
def queue() -> Iterator[Queue]:
    try:
        conn = psycopg.connect(get_settings().database_url, connect_timeout=2)
    except psycopg.OperationalError as exc:
        pytest.skip(f"Postgres isn't reachable: {type(exc).__name__}")
    try:
        yield Queue(conn)
    finally:
        conn.rollback()
        conn.close()


def test_claim_by_id_takes_a_job_only_when_no_one_else_has_it(queue: Queue) -> None:
    queued = queue.add("queued")
    finished = queue.add("succeeded")
    leased = queue.add("running", lease_s=60)
    abandoned = queue.add("running", lease_s=-1)

    assert queue.claim_by_id(queued) == [("running", "me", 1, True)]
    assert queue.claim_by_id(abandoned) == [("running", "me", 1, True)]
    assert queue.claim_by_id(finished) == []
    assert queue.claim_by_id(leased) == []
    # A second message for the same job finds the lease of the first claim.
    assert queue.claim_by_id(queued) == []


def test_fallback_claim_leaves_fresh_jobs_to_kafka(queue: Queue) -> None:
    fresh = queue.add("queued")
    stale = queue.add("queued", age_s=120)
    abandoned = queue.add("running", lease_s=-1)

    claimed = queue.claim(min_queued_age="30 seconds")

    assert {stale, abandoned} <= claimed
    assert fresh not in claimed
    # Without the age filter, which is how the pg transport claims, it's taken.
    assert fresh in queue.claim()
