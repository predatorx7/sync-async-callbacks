"""End-to-end tests of the HTTP API against the local Postgres and Redis."""

from httpx import AsyncClient

from callbacks.core.config import get_settings
from tests.conftest import Keys

PROBLEM = "application/problem+json"
VECTOR = {"text": "hello world", "salt": "demo-salt", "iterations": 100_000}
VECTOR_DIGEST = "3d2e0ebf91ec913770ac9ef3e588ea7f9d96cc14c791d234aececae9ede50742"
JOB = {"text": "t", "salt": "s", "iterations": 1, "callback_url": "https://callback.invalid/hook"}


async def test_sync_returns_the_known_digest(client: AsyncClient, keys: Keys) -> None:
    response = await client.post("/sync", json=VECTOR, headers=keys.main)

    assert response.status_code == 200
    body = response.json()
    assert body["digest_hex"] == VECTOR_DIGEST
    assert (body["mode"], body["status"]) == ("sync", "succeeded")


async def test_missing_or_unknown_key_gets_a_401_problem(client: AsyncClient, keys: Keys) -> None:
    for headers in ({}, {"Authorization": "Bearer not-a-real-key"}):
        # The body is not valid either: authentication has to answer first.
        response = await client.post("/sync", json={"nope": 1}, headers=headers)

        assert response.status_code == 401
        assert response.headers["content-type"] == PROBLEM
        assert response.json()["type"] == "/problems/unauthorized"


async def test_validation_rejects_excess_iterations_and_unknown_fields(
    client: AsyncClient, keys: Keys
) -> None:
    too_many = get_settings().max_iterations + 1
    body = {**VECTOR, "iterations": too_many, "extra": "x"}

    response = await client.post("/sync", json=body, headers=keys.main)

    assert response.status_code == 422
    assert response.headers["content-type"] == PROBLEM
    pointers = {error["pointer"] for error in response.json()["errors"]}
    assert pointers == {"#/iterations", "#/extra"}


async def test_oversized_body_gets_413_without_a_content_length(
    client: AsyncClient, keys: Keys
) -> None:
    limit = get_settings().max_body_bytes

    async def chunks():  # noqa: ANN202 - a streamed body has no Content-Length header
        yield b'{"text": "'
        yield b"a" * limit
        yield b'"}'

    response = await client.post("/sync", content=chunks(), headers=keys.main)

    assert response.status_code == 413
    assert response.json()["type"] == "/problems/body-too-large"


async def test_idempotency_key_replays_same_input_and_rejects_different_input(
    client: AsyncClient, keys: Keys
) -> None:
    headers = {**keys.main, "Idempotency-Key": "order-1"}

    first = await client.post("/async", json=JOB, headers=headers)
    replay = await client.post("/async", json=JOB, headers=headers)
    changed = await client.post("/async", json={**JOB, "salt": "other"}, headers=headers)

    assert first.status_code == 202
    assert first.headers["location"] == f"/requests/{first.json()['id']}"
    assert replay.status_code == 202
    assert replay.json()["id"] == first.json()["id"]
    assert changed.status_code == 422
    assert changed.json()["type"] == "/problems/idempotency-key-reused"


async def test_second_request_over_a_burst_of_one_gets_429(client: AsyncClient, keys: Keys) -> None:
    first = await client.get("/requests", headers=keys.strict)
    second = await client.get("/requests", headers=keys.strict)

    assert first.status_code == 200
    assert second.status_code == 429
    assert int(second.headers["retry-after"]) >= 1
    assert second.json()["type"] == "/problems/rate-limited"


async def test_get_request_honours_if_none_match(client: AsyncClient, keys: Keys) -> None:
    created = await client.post("/sync", json={**VECTOR, "iterations": 1}, headers=keys.main)
    url = f"/requests/{created.json()['id']}"

    fresh = await client.get(url, headers=keys.main)
    cached = await client.get(url, headers={**keys.main, "If-None-Match": fresh.headers["etag"]})
    stale = await client.get(url, headers={**keys.main, "If-None-Match": '"something-else"'})

    assert fresh.status_code == 200
    assert "text" not in fresh.json()
    assert fresh.headers["cache-control"] == "private, max-age=3600"
    assert cached.status_code == 304
    assert cached.content == b""
    assert stale.status_code == 200
