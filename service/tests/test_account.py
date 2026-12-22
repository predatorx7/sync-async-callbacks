"""Signup, the caller's own record, and credential rotation, through the HTTP API."""

import hashlib
import secrets
from collections.abc import AsyncGenerator
from dataclasses import replace
from typing import Any

import psycopg
import pytest
import redis
from httpx import ASGITransport, AsyncClient

from callbacks.api.app import app
from callbacks.api.ratelimit import TOKEN_BUCKET_LUA
from callbacks.core.config import Settings, get_settings
from callbacks.core.redis_client import create_redis
from tests.conftest import MAIN_NAME, Keys

PROBLEM = "application/problem+json"


def bearer(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def key_hash(api_key: str) -> bytes:
    return hashlib.sha256(api_key.encode()).digest()


def run_sql(statement: str, *params: Any) -> list[tuple[Any, ...]]:
    with psycopg.connect(get_settings().database_url) as conn:
        cursor = conn.execute(statement.encode(), params)
        return cursor.fetchall() if cursor.description else []


@pytest.fixture
async def stranger(client: AsyncClient) -> AsyncGenerator[AsyncClient]:
    """A client with an address of its own, so each test starts with a full signup bucket."""
    address = f"198.51.100.{secrets.randbelow(256)}"
    cache = redis.Redis.from_url(get_settings().redis_url)
    cache.delete(f"rl:signup:{address}")
    transport = ASGITransport(app=app, client=(address, 4000))
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http
    cache.delete(f"rl:signup:{address}")
    cache.close()


async def sign_up(stranger: AsyncClient) -> dict[str, Any]:
    response = await stranger.post("/signup", json={"name": MAIN_NAME})
    assert response.status_code == 201
    return response.json()


async def test_signup_credentials_authenticate_and_only_the_hash_is_stored(
    stranger: AsyncClient,
) -> None:
    caller = await sign_up(stranger)

    me = await stranger.get("/me", headers=bearer(caller["api_key"]))

    assert me.status_code == 200
    assert me.json()["id"] == caller["id"]
    assert caller["api_key"].startswith("cb_")
    [(stored_hash, row_text)] = run_sql(
        "select key_hash, api_keys::text from api_keys where id = %s", caller["id"]
    )
    assert bytes(stored_hash) == key_hash(caller["api_key"])
    assert caller["api_key"] not in row_text


async def test_signup_is_refused_when_it_is_turned_off(
    stranger: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "signup_enabled", False)

    response = await stranger.post("/signup")

    assert response.status_code == 404
    assert response.headers["content-type"] == PROBLEM


async def test_signup_fails_closed_when_redis_is_down(
    stranger: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = create_redis(Settings(redis_url="redis://localhost:1/0"))
    resources = replace(
        app.state.resources, redis=dead, rate_limit_script=dead.register_script(TOKEN_BUCKET_LUA)
    )
    monkeypatch.setattr(app.state, "resources", resources)

    response = await stranger.post("/signup", json={"name": f"{MAIN_NAME}-down"})

    assert response.status_code == 503
    assert response.json()["type"] == "/problems/signup-unavailable"
    assert run_sql("select 1 from api_keys where name like %s", f"{MAIN_NAME}-down-%") == []
    await dead.aclose()


async def test_signup_answers_429_once_the_burst_is_spent(stranger: AsyncClient) -> None:
    for _ in range(get_settings().signup_burst):
        await sign_up(stranger)

    refused = await stranger.post("/signup")

    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) >= 1
    assert refused.json()["type"] == "/problems/signup-rate-limited"


async def test_rotated_key_works_and_the_old_key_ends_with_the_overlap(
    stranger: AsyncClient,
) -> None:
    first = (await sign_up(stranger))["api_key"]

    rotated = await stranger.post(
        "/me/api-key/rotate", json={"expire_previous_in_s": 30}, headers=bearer(first)
    )
    second = rotated.json()["api_key"]

    assert rotated.status_code == 200
    assert (await stranger.get("/me", headers=bearer(second))).status_code == 200
    during_overlap = await stranger.get("/me", headers=bearer(first))
    assert during_overlap.status_code == 200
    assert during_overlap.json()["previous_api_key_valid_until"] is not None
    # The cached copy of the old key must not outlive the 30 s that the key has left.
    cache = redis.Redis.from_url(get_settings().redis_url)
    assert 0 < cache.pttl(f"key:{key_hash(first).hex()}") <= 30_000  # pyright: ignore
    cache.close()

    # Rotate with the old key and no overlap. Both earlier keys were used a
    # moment ago, so both are cached, and both must stop working at once.
    again = await stranger.post(
        "/me/api-key/rotate", json={"expire_previous_in_s": 0}, headers=bearer(first)
    )
    third = again.json()["api_key"]

    assert again.json()["previous_api_key_valid_until"] is None
    assert (await stranger.get("/me", headers=bearer(first))).status_code == 401
    assert (await stranger.get("/me", headers=bearer(second))).status_code == 401
    assert (await stranger.get("/me", headers=bearer(third))).status_code == 200


async def test_old_key_gets_401_once_its_expiry_time_passes(stranger: AsyncClient) -> None:
    caller = await sign_up(stranger)
    old = caller["api_key"]
    rotated = await stranger.post("/me/api-key/rotate", headers=bearer(old))
    assert rotated.json()["previous_api_key_valid_until"] is not None  # one day by default

    # Move the expiry into the past instead of waiting a day. The old key was
    # never used after the rotation, so no cached copy stands in for the row.
    run_sql(
        "update api_keys set previous_key_expires_at = now() - interval '1 second' where id = %s",
        caller["id"],
    )

    assert (await stranger.get("/me", headers=bearer(old))).status_code == 401


async def test_me_shows_a_secret_rotation_without_any_key_or_secret(
    stranger: AsyncClient,
) -> None:
    caller = await sign_up(stranger)
    headers = bearer(caller["api_key"])

    rotated = (await stranger.post("/me/webhook-secret/rotate", headers=headers)).json()
    me = await stranger.get("/me", headers=headers)

    assert rotated["webhook_secret"].startswith("whsec_")
    assert rotated["webhook_secret"] != caller["webhook_secret"]
    assert me.json()["previous_webhook_secret_valid_until"] is not None
    assert me.json()["webhook_secret_rotated_at"] is not None
    for hidden in (caller["api_key"], caller["webhook_secret"], rotated["webhook_secret"]):
        assert hidden not in me.text
    assert not {"api_key", "webhook_secret", "key_hash"} & me.json().keys()


async def test_rotation_rejects_an_overlap_above_the_cap(client: AsyncClient, keys: Keys) -> None:
    too_long = get_settings().max_rotation_overlap_s + 1

    response = await client.post(
        "/me/api-key/rotate", json={"expire_previous_in_s": too_long}, headers=keys.main
    )

    assert response.status_code == 422
    assert (await client.get("/me", headers=keys.main)).json()["key_rotated_at"] is None
