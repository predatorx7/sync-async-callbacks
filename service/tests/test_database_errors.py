"""What the service does when Postgres is unreachable or every connection is in use.

SQLAlchemy raises its own error classes, and each handler names the ones it
expects. These tests make the real errors happen, so a handler that stops
matching fails here and not in production.
"""

import dataclasses
import hashlib
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacks.api import admission
from callbacks.api.app import app
from callbacks.api.resources import Resources
from callbacks.core import db
from callbacks.core.config import Settings, get_settings
from callbacks.queries import api_keys, models, requests
from callbacks.workers import runtime
from tests.conftest import MAIN_KEY, Keys

UNAVAILABLE = "/problems/database-unavailable"


@pytest.fixture
async def unreachable(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncEngine]:
    """An engine whose database refuses every connection."""
    settings = Settings(database_url="postgresql://callbacks:callbacks@127.0.0.1:1/callbacks")
    monkeypatch.setattr(db, "get_settings", lambda: settings)
    engine = db.create_engine()
    yield engine
    await engine.dispose()


def resources() -> Resources:
    return app.state.resources


async def test_unreachable_database_gets_a_503_problem(
    client: AsyncClient, unreachable: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        app.state, "resources", dataclasses.replace(resources(), engine=unreachable)
    )

    response = await client.get("/readyz")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json()["type"] == UNAVAILABLE


async def test_exhausted_pool_gets_a_503_problem_after_the_pool_wait(client: AsyncClient) -> None:
    settings = get_settings()
    async with AsyncExitStack() as held:
        for _ in range(settings.db_pool_max):
            await held.enter_async_context(db.connect(resources().engine))
        started = time.monotonic()
        response = await client.get("/readyz")
        waited = time.monotonic() - started
    after = await client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["type"] == UNAVAILABLE
    assert settings.db_pool_wait_s <= waited < settings.db_pool_wait_s + 0.5
    assert after.status_code == 200


async def test_admission_admits_when_postgres_cannot_tell_the_queue_age(
    client: AsyncClient, unreachable: AsyncEngine
) -> None:
    blind = dataclasses.replace(resources(), engine=unreachable)

    assert await admission._queue_age_from_postgres(blind) is None  # pyright: ignore[reportPrivateUsage]


async def test_a_failed_write_is_retried_and_then_raised(
    unreachable: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "WRITE_RETRY_SLEEP_S", 0)
    attempts = 0

    async def write() -> None:
        nonlocal attempts
        attempts += 1
        async with db.connect(unreachable):
            pass

    with pytest.raises(db.DatabaseError):
        await runtime.retry_write(write)
    assert attempts == runtime.WRITE_ATTEMPTS


async def test_enum_columns_arrive_as_the_generated_enums(client: AsyncClient, keys: Keys) -> None:
    body = {"text": "t", "salt": "s", "iterations": 1}
    created = (await client.post("/sync", json=body, headers=keys.main)).json()

    async with db.connect(resources().engine) as conn:
        key_hash = memoryview(hashlib.sha256(MAIN_KEY.encode()).digest())
        key = await api_keys.AsyncQuerier(conn).get_active_api_key(key_hash=key_hash)
        assert key is not None
        row = await requests.AsyncQuerier(conn).get_request(
            id=UUID(created["id"]), api_key_id=key.id
        )

    assert row is not None
    assert row.mode is models.RequestMode.SYNC
    assert row.status is models.RequestStatus.SUCCEEDED
