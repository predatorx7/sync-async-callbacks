"""Caller self-service: sign up, read your own record, and rotate your credentials."""

import secrets
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from callbacks.api.auth import (
    forget_cached_keys,
    hash_api_key,
    new_api_key,
    new_webhook_secret,
    unauthorized,
)
from callbacks.api.deps import Caller, optional_json_body, parse_json
from callbacks.api.openapi import json_request_body
from callbacks.api.problems import ProblemError, problem_responses
from callbacks.api.ratelimit import enforce_signup_limit
from callbacks.api.resources import Res
from callbacks.api.schemas import (
    CallerInfo,
    NewCaller,
    RotatedApiKey,
    RotatedWebhookSecret,
    RotateRequest,
    SignupRequest,
)
from callbacks.core.config import get_settings
from callbacks.core.db import connect
from callbacks.core.logging import get_logger
from callbacks.queries import api_keys

router = APIRouter(tags=["Account"])
log = get_logger(__name__)

# A response that shows a key or a secret must never be stored by a cache.
_NO_STORE = "no-store"


def _caller_name(requested: str | None) -> str:
    """Returns a unique name: the requested one, or ``caller``, plus a random suffix.

    The suffix lets two callers ask for the same name, so the answer never
    tells a stranger whether a name is already in use.
    """
    return f"{requested or 'caller'}-{secrets.token_hex(4)}"


@router.post(
    "/signup",
    summary="Create a caller and get its credentials",
    status_code=201,
    response_model=NewCaller,
    responses=problem_responses(
        (404, "Signup is turned off on this deployment."),
        413,
        422,
        (
            429,
            "This client address created too many callers. Wait for the time in the "
            "`Retry-After` header.",
        ),
        (503, "The signup limit can't be checked, so no caller is created. Retry later."),
    ),
    openapi_extra=json_request_body("SignupRequest", required=False),
)
async def sign_up(request: Request, response: Response, res: Res) -> NewCaller:
    """Creates a caller with the default limits. Needs no API key.

    The response is the only place where the API key and the webhook secret
    appear, so store both. Send the API key as a bearer token to every other
    endpoint, and use the webhook secret to verify the callbacks you receive.

    The number of signups from one client address is limited. A deployment
    can turn signup off, and the endpoint then answers `404`.
    """
    if not get_settings().signup_enabled:
        raise ProblemError(
            404, "not-found", "Not Found", "POST /signup can't be served: signup is turned off."
        )
    await enforce_signup_limit(res, request.client.host if request.client else None)
    body = parse_json(SignupRequest, await request.body() or b"{}")
    api_key = new_api_key()
    webhook_secret = new_webhook_secret()
    async with connect(res.engine) as conn:
        row = await api_keys.AsyncQuerier(conn).create_caller(
            name=_caller_name(body.name),
            key_hash=memoryview(hash_api_key(api_key)),
            webhook_secret=webhook_secret,
        )
    if row is None:
        # The random suffix makes this a one-in-billions event, not a state to design for.
        raise ProblemError(
            409, "name-taken", "The generated name is taken", "Send the request again."
        )
    log.info("caller_created", api_key_id=str(row.id), name=row.name)
    response.headers["Cache-Control"] = _NO_STORE
    return NewCaller(
        id=row.id,
        name=row.name,
        api_key=api_key,
        webhook_secret=webhook_secret,
        rate_per_sec=row.rate_per_sec,
        burst=row.burst,
        max_outstanding=row.max_outstanding,
        created_at=row.created_at,
    )


@router.get(
    "/me",
    summary="Show your caller record",
    response_model=CallerInfo,
    responses=problem_responses(401, 429),
)
async def show_me(res: Res, caller: Caller) -> CallerInfo:
    """Returns your name, your limits, and the state of your credentials.

    The response never holds a key or a secret. After a rotation, it shows
    until when the replaced key or secret stays valid.
    """
    async with connect(res.engine) as conn:
        row = await api_keys.AsyncQuerier(conn).get_caller(id=caller.id)
    if row is None:  # Revoked since the key was cached.
        raise unauthorized()
    return CallerInfo(
        id=row.id,
        name=row.name,
        rate_per_sec=row.rate_per_sec,
        burst=row.burst,
        max_outstanding=row.max_outstanding,
        created_at=row.created_at,
        key_rotated_at=row.key_rotated_at,
        webhook_secret_rotated_at=row.webhook_secret_rotated_at,
        previous_api_key_valid_until=(
            row.previous_key_expires_at if row.previous_key_valid else None
        ),
        previous_webhook_secret_valid_until=(
            row.previous_webhook_secret_expires_at if row.previous_webhook_secret_valid else None
        ),
    )


@router.post(
    "/me/api-key/rotate",
    summary="Replace your API key",
    response_model=RotatedApiKey,
    responses=problem_responses(401, 413, 422, 429),
    openapi_extra=json_request_body("RotateRequest", required=False),
)
async def rotate_api_key(
    response: Response,
    res: Res,
    caller: Caller,
    body: Annotated[RotateRequest, Depends(optional_json_body(RotateRequest))],
) -> RotatedApiKey:
    """Returns a new API key. The response is the only place where it appears.

    The key you rotate away from keeps working for `expire_previous_in_s`
    seconds (one day unless you say otherwise), so you can deploy the new key
    without downtime. Send `0` to end it at once, for example after a leak.

    Only one replaced key stays valid at a time. If you rotate again during
    the overlap, the key from before the earlier rotation stops working at once.
    """
    api_key = new_api_key()
    async with connect(res.engine) as conn:
        row = await api_keys.AsyncQuerier(conn).rotate_api_key(
            id=caller.id,
            key_hash=memoryview(hash_api_key(api_key)),
            overlap=timedelta(seconds=body.expire_previous_in_s),
        )
    if row is None or row.key_rotated_at is None:
        raise unauthorized()
    # The replaced key's entry was cached for the full lifetime, and the key
    # before it has ended. Both now read Postgres again.
    await forget_cached_keys(res, row.replaced_key_hash, row.ended_key_hash)
    log.info("api_key_rotated", api_key_id=str(caller.id), overlap_s=body.expire_previous_in_s)
    response.headers["Cache-Control"] = _NO_STORE
    return RotatedApiKey(
        api_key=api_key,
        key_rotated_at=row.key_rotated_at,
        previous_api_key_valid_until=(
            row.previous_key_expires_at if body.expire_previous_in_s else None
        ),
    )


@router.post(
    "/me/webhook-secret/rotate",
    summary="Replace your webhook secret",
    response_model=RotatedWebhookSecret,
    responses=problem_responses(401, 413, 422, 429),
    openapi_extra=json_request_body("RotateRequest", required=False),
)
async def rotate_webhook_secret(
    response: Response,
    res: Res,
    caller: Caller,
    body: Annotated[RotateRequest, Depends(optional_json_body(RotateRequest))],
) -> RotatedWebhookSecret:
    """Returns a new webhook secret. The response is the only place where it appears.

    For `expire_previous_in_s` seconds (one day unless you say otherwise),
    every callback carries two signatures in its `webhook-signature` header,
    separated by a space: first one made with the new secret, then one made
    with the secret you rotate away from. Your receiver accepts a callback
    when either one matches, so you can switch secrets without losing
    callbacks. The rotation also applies to callbacks that are already queued.

    Only one replaced secret stays in use at a time.
    """
    webhook_secret = new_webhook_secret()
    async with connect(res.engine) as conn:
        row = await api_keys.AsyncQuerier(conn).rotate_webhook_secret(
            id=caller.id,
            webhook_secret=webhook_secret,
            overlap=timedelta(seconds=body.expire_previous_in_s),
        )
    if row is None or row.webhook_secret_rotated_at is None:
        raise unauthorized()
    log.info(
        "webhook_secret_rotated", api_key_id=str(caller.id), overlap_s=body.expire_previous_in_s
    )
    response.headers["Cache-Control"] = _NO_STORE
    return RotatedWebhookSecret(
        webhook_secret=webhook_secret,
        webhook_secret_rotated_at=row.webhook_secret_rotated_at,
        previous_webhook_secret_valid_until=(
            row.previous_webhook_secret_expires_at if body.expire_previous_in_s else None
        ),
    )
