"""API key authentication, new credentials, and the callers seeded at startup."""

import base64
import hashlib
import secrets
from typing import Annotated
from uuid import UUID

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ValidationError
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacks.api.problems import ProblemError
from callbacks.api.resources import Res
from callbacks.core.config import get_settings
from callbacks.core.db import connect
from callbacks.core.signing import WHSEC_PREFIX, decode_secret
from callbacks.queries import api_keys

_CACHE_TTL_S = 60
API_KEY_PREFIX = "cb_"
_CREDENTIAL_BYTES = 32  # 256 bits from the system's random source

_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="ApiKey",
    description="Send your API key as a bearer token: `Authorization: Bearer <api_key>`.",
)


class ApiKey(BaseModel):
    """The part of a caller's record that the API needs. It holds no secret."""

    id: UUID
    name: str
    rate_per_sec: int
    burst: int
    max_outstanding: int


def unauthorized() -> ProblemError:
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


async def _write_cache(res: Res, cache_key: str, key: ApiKey, ttl_s: float) -> None:
    ttl_ms = int(ttl_s * 1000)
    if ttl_ms <= 0:
        return
    try:
        await res.redis.set(cache_key, key.model_dump_json(), px=ttl_ms)
    except RedisError:
        return  # The cache only saves a query. The next request reads Postgres again.


def hash_api_key(api_key: str) -> bytes:
    """Returns what the database stores in place of an API key."""
    return hashlib.sha256(api_key.encode()).digest()


def new_api_key() -> str:
    """Returns a random API key. The prefix makes a leaked key recognisable."""
    return API_KEY_PREFIX + secrets.token_urlsafe(_CREDENTIAL_BYTES)


def new_webhook_secret() -> str:
    """Returns a random webhook secret in the Standard Webhooks format."""
    return WHSEC_PREFIX + base64.b64encode(secrets.token_bytes(_CREDENTIAL_BYTES)).decode()


async def forget_cached_keys(res: Res, *key_hashes: memoryview | None) -> None:
    """Deletes the cached records of keys that a rotation changed.

    Without this, a key that a rotation ended would still authenticate until
    its cache entry expired. The delete is best effort: if Redis can't be
    reached now, an entry lasts for at most the cache lifetime.
    """
    cache_keys = [f"key:{key_hash.hex()}" for key_hash in key_hashes if key_hash is not None]
    if not cache_keys:
        return
    try:
        await res.redis.delete(*cache_keys)
    except RedisError:
        return


async def authenticate(
    res: Res, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> ApiKey:
    """Returns the caller that owns the bearer token, or raises a 401 problem.

    The token is the caller's current key, or the key that a rotation
    replaced, until that key expires.

    Redis holds a short-lived copy of the record. When Redis has no copy or
    can't be reached, Postgres decides. A request never passes unchecked.
    A revoked key can stay valid for up to the cache lifetime. A replaced
    key's copy never outlives the key: it expires when the key does.
    """
    if credentials is None or not credentials.credentials:
        raise unauthorized()
    key_hash = hash_api_key(credentials.credentials)
    cache_key = f"key:{key_hash.hex()}"

    cached = await _read_cache(res, cache_key)
    if cached is not None:
        return cached
    async with connect(res.engine) as conn:
        row = await api_keys.AsyncQuerier(conn).get_active_api_key(key_hash=memoryview(key_hash))
    if row is None:
        raise unauthorized()
    key = ApiKey.model_validate(row, from_attributes=True)
    ttl_s = _CACHE_TTL_S if row.is_current else min(_CACHE_TTL_S, row.previous_key_ttl_s)
    await _write_cache(res, cache_key, key, ttl_s)
    return key


async def seed_api_keys(engine: AsyncEngine) -> None:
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
        async with connect(engine) as conn:
            await api_keys.AsyncQuerier(conn).upsert_api_key(
                name=name,
                key_hash=memoryview(hash_api_key(api_key)),
                webhook_secret=webhook_secret,
                rate_per_sec=rate_per_sec,
                burst=burst,
                max_outstanding=max_outstanding,
            )
