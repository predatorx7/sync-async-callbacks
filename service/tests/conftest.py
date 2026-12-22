"""Shared setup for the API tests. They run against the local Postgres and Redis.

When either one isn't reachable, the tests that need them are skipped.
Each run creates its own callers and deletes their rows afterwards, so it
doesn't disturb other data in the same database.
"""

import hashlib
import os
import secrets
from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass

import psycopg
import pytest
import redis
from httpx import ASGITransport, AsyncClient

RUN_ID = secrets.token_hex(6)
MAIN_NAME = f"test-api-{RUN_ID}"
MAIN_KEY = f"key-{secrets.token_urlsafe(16)}"
STRICT_NAME = f"test-api-strict-{RUN_ID}"
STRICT_KEY = f"key-{secrets.token_urlsafe(16)}"

# The app reads its settings once, at import. Set them before that happens.
os.environ["SEED_API_KEYS"] = f"{MAIN_NAME}:{MAIN_KEY}:whsec_dGVzdC1zZWNyZXQ="
os.environ["SIGNUP_ENABLED"] = "true"

from callbacks.api.app import app  # noqa: E402
from callbacks.core.config import get_settings  # noqa: E402

_INSERT_STRICT_KEY = """
insert into api_keys (name, key_hash, webhook_secret, rate_per_sec, burst)
values (%s, %s, 'whsec_dGVzdC1zZWNyZXQ=', 1, 1)
"""

# Rows go in the order the foreign keys need.
_DELETE_OWN_ROWS = (
    "delete from delivery_attempts where request_id in"
    " (select id from requests where api_key_id = any(%(ids)s))",
    "delete from deliveries where api_key_id = any(%(ids)s)",
    "delete from requests where api_key_id = any(%(ids)s)",
    "delete from api_keys where id = any(%(ids)s)",
)


@dataclass(frozen=True)
class Keys:
    main: dict[str, str]
    strict: dict[str, str]  # A caller with a burst of one request.


def _key_hash(api_key: str) -> bytes:
    return hashlib.sha256(api_key.encode()).digest()


def _delete_own_data() -> None:
    settings = get_settings()
    with psycopg.connect(settings.database_url) as conn:
        # Callers that a test signs up carry the run ID in their names too.
        rows = conn.execute(
            "select id from api_keys where name like %s", (f"test-api-%{RUN_ID}%",)
        ).fetchall()
        ids = [row[0] for row in rows]
        for statement in _DELETE_OWN_ROWS:
            conn.execute(statement, {"ids": ids})
    client = redis.Redis.from_url(settings.redis_url)
    client.delete(
        *(f"key:{_key_hash(key).hex()}" for key in (MAIN_KEY, STRICT_KEY)),
        *(f"rl:{key_id}" for key_id in ids),
    )
    client.close()


@pytest.fixture(scope="session")
def keys() -> Generator[Keys]:
    settings = get_settings()
    try:
        with psycopg.connect(settings.database_url, connect_timeout=2) as conn:
            conn.execute(_INSERT_STRICT_KEY, (STRICT_NAME, _key_hash(STRICT_KEY)))
        probe = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2)
        probe.ping()
        probe.close()
    except (psycopg.OperationalError, redis.RedisError) as exc:
        pytest.skip(f"Postgres or Redis isn't reachable: {type(exc).__name__}")
    yield Keys(
        main={"Authorization": f"Bearer {MAIN_KEY}"},
        strict={"Authorization": f"Bearer {STRICT_KEY}"},
    )
    _delete_own_data()


@pytest.fixture
async def client(keys: Keys) -> AsyncGenerator[AsyncClient]:
    """An HTTP client wired to the app, with the app's startup and shutdown run."""
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http,
    ):
        yield http
