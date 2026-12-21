"""API key authentication and the callers seeded at startup."""

import hashlib
from typing import Annotated
from uuid import UUID

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, ValidationError
from redis.exceptions import RedisError

from callbacks.api.problems import ProblemError
from callbacks.api.resources import Res, fetch_one
from callbacks.core.config import get_settings
from callbacks.core.signing import decode_secret

_CACHE_TTL_S = 60

_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="ApiKey",
    description="Send your API key as a bearer token: `Authorization: Bearer <api_key>`.",
)

_SELECT_KEY = """
select id, name, rate_per_sec, burst, max_outstanding
from api_keys
where key_hash = %(key_hash)s and revoked_at is null
"""

_UPSERT_KEY = """
insert into api_keys (name, key_hash, webhook_secret, rate_per_sec, burst, max_outstanding)
values (
  %(name)s, %(key_hash)s, %(webhook_secret)s,
  coalesce(%(rate_per_sec)s, 50), coalesce(%(burst)s, 100), coalesce(%(max_outstanding)s, 2000)
)
on conflict (name) do update
set key_hash = excluded.key_hash, webhook_secret = excluded.webhook_secret,
    rate_per_sec = excluded.rate_per_sec, burst = excluded.burst,
    max_outstanding = excluded.max_outstanding
"""


class ApiKey(BaseModel):
    """The part of a caller's record that the API needs. It holds no secret."""

    id: UUID
    name: str
    rate_per_sec: int
    burst: int
    max_outstanding: int


def _unauthorized() -> ProblemError:
    """Returns one answer for every failure, so it doesn't reveal which keys exist."""
    return ProblemError(
        401,
        "unauthorized",
        "The API key is missing or not valid",
        "Send a valid API key in the Authorization header, as a bearer token.",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _read_cache(res: Res, cache_key: str) -> ApiKey | None:
    try:
        cached = await res.redis.get(cache_key)
        return ApiKey.model_validate_json(cached) if cached else None
    except (RedisError, ValidationError):
        return None


async def _write_cache(res: Res, cache_key: str, key: ApiKey) -> None:
    try:
        await res.redis.set(cache_key, key.model_dump_json(), ex=_CACHE_TTL_S)
    except RedisError:
        return  # The cache only saves a query. The next request reads Postgres again.


async def authenticate(
    res: Res, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> ApiKey:
    """Returns the caller that owns the bearer token, or raises a 401 problem.

    Redis holds a short-lived copy of the record. When Redis has no copy or
    can't be reached, Postgres decides. A request never passes unchecked.
    A revoked key can stay valid for up to the cache lifetime.
    """
    if credentials is None or not credentials.credentials:
        raise _unauthorized()
    key_hash = hashlib.sha256(credentials.credentials.encode()).digest()
    cache_key = f"key:{key_hash.hex()}"

    cached = await _read_cache(res, cache_key)
    if cached is not None:
        return cached
    row = await fetch_one(res.pool, _SELECT_KEY, {"key_hash": key_hash})
    if row is None:
        raise _unauthorized()
    key = ApiKey.model_validate(row)
    await _write_cache(res, cache_key, key)
    return key


async def seed_api_keys(pool: AsyncConnectionPool) -> None:
    """Creates or updates the callers listed in ``settings.seed_api_keys``.

    Each entry is ``name:api_key:webhook_secret``, optionally followed by
    ``:rate_per_sec:burst:max_outstanding`` to override the default limits.

    Raises:
        RuntimeError: A webhook secret can't sign callbacks. Startup stops
            here, because every callback for that caller would fail later.
    """
    for entry in filter(None, get_settings().seed_api_keys.split(";")):
        name, api_key, webhook_secret, *limits = entry.strip().split(":")
        try:
            decode_secret(webhook_secret)
        except ValueError:
            raise RuntimeError(
                f"SEED_API_KEYS: the webhook secret of the caller {name!r} must be "
                "whsec_ followed by a base64-encoded key."
            ) from None
        rate_per_sec, burst, max_outstanding = (
            *(int(value) for value in limits),
            None,
            None,
            None,
        )[:3]
        params = {
            "name": name,
            "key_hash": hashlib.sha256(api_key.encode()).digest(),
            "webhook_secret": webhook_secret,
            "rate_per_sec": rate_per_sec,
            "burst": burst,
            "max_outstanding": max_outstanding,
        }
        async with pool.connection() as conn:
            await conn.execute(_UPSERT_KEY, params)
