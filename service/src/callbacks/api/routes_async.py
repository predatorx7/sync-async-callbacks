"""``POST /async``: store the work and answer at once."""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Response

from callbacks.api.admission import admit
from callbacks.api.deps import Caller, json_body
from callbacks.api.openapi import json_request_body
from callbacks.api.problems import FieldError, ProblemError, problem_responses
from callbacks.api.resources import Res, Row, fetch_one
from callbacks.api.schemas import Accepted, AsyncRequest
from callbacks.core import work
from callbacks.core.config import get_settings
from callbacks.core.telemetry import current_traceparent
from callbacks.core.url_guard import CallbackUrlError, ParsedCallbackUrl, parse_callback_url

router = APIRouter(tags=["Work"])

# The conflict target is the partial unique index on (api_key_id, idempotency_key).
# A key that another request inserted a moment ago inserts nothing, and that
# request's row is read instead.
_INSERT_JOB = """
insert into requests
  (api_key_id, mode, status, input_hmac, text, salt, iterations,
   callback_url, callback_host, idempotency_key, traceparent)
values
  (%(api_key_id)s, 'async', 'queued', %(input_hmac)s, %(text)s, %(salt)s, %(iterations)s,
   %(callback_url)s, %(callback_host)s, %(idempotency_key)s, %(traceparent)s)
on conflict (api_key_id, idempotency_key) where idempotency_key is not null do nothing
returning id, mode, status, created_at
"""

# The "cdc" job transport: the same statement also writes the outbox row that
# Debezium publishes to Kafka. One statement is atomic, so a job is never
# stored without being announced, or announced without being stored.
_INSERT_JOB_WITH_OUTBOX = (
    "with job as ("  # noqa: S608 (both parts are constants)
    + _INSERT_JOB
    + """),
announced as (
  insert into outbox (request_id) select id from job
)
select id, mode, status, created_at from job
"""
)

_SELECT_BY_IDEMPOTENCY_KEY = """
select id, mode, status, created_at, input_hmac
from requests
where api_key_id = %(api_key_id)s and idempotency_key = %(idempotency_key)s
"""


def _parse_url(callback_url: str) -> ParsedCallbackUrl:
    try:
        return parse_callback_url(callback_url)
    except CallbackUrlError as exc:
        raise ProblemError(
            422,
            "validation-error",
            "The request is not valid",
            "Fix the fields listed in errors, then send the request again.",
            errors=[FieldError(detail=exc.reason, pointer="#/callback_url")],
        ) from None


def _replay(row: Row | None, input_hmac: bytes, response: Response) -> Accepted:
    """Answers a repeated ``Idempotency-Key`` with the request that first used it.

    Raises:
        ProblemError: The key was first sent with a different input (422).
    """
    if row is None or not hmac.compare_digest(bytes(row["input_hmac"]), input_hmac):
        raise ProblemError(
            422,
            "idempotency-key-reused",
            "The idempotency key belongs to a different request",
            "This Idempotency-Key was first sent with a different body. "
            "Use a new key for new work.",
        )
    response.headers["Location"] = f"/requests/{row['id']}"
    return Accepted.model_validate(row)


@router.post(
    "/async",
    summary="Queue the work and get the result as a callback",
    status_code=202,
    response_model=Accepted,
    responses={
        202: {
            "headers": {
                "Location": {
                    "description": "The URL of the request's status.",
                    "schema": {"type": "string"},
                }
            }
        },
        **problem_responses(401, 413, 422, 429, 503),
    },
    openapi_extra=json_request_body("AsyncRequest"),
)
async def run_async(
    res: Res,
    caller: Caller,
    body: Annotated[AsyncRequest, Depends(json_body(AsyncRequest))],
    response: Response,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            min_length=1,
            max_length=255,
            description="A value that is unique to this piece of work. A retry with the "
            "same key and the same body returns the first request and creates nothing new.",
        ),
    ] = None,
) -> Accepted:
    """Stores the work, answers `202` at once, and later sends the result to `callback_url`.

    The callback is a signed `POST` request. Delivery is at least once, so
    your endpoint can receive the same `webhook-id` more than once. To see
    progress, use `GET /requests/{id}`.

    When the queue is slower than its target, or you have too many
    unfinished requests, the endpoint answers `429` with a `Retry-After` header.
    """
    url = _parse_url(body.callback_url)
    input_hmac = work.input_hmac(body.text, body.salt, body.iterations, url.url)
    params = {
        "api_key_id": caller.id,
        "input_hmac": input_hmac,
        "text": body.text,
        "salt": body.salt,
        "iterations": body.iterations,
        "callback_url": url.url,
        "callback_host": url.host,
        "idempotency_key": idempotency_key,
        # The workers continue this request's trace from the saved context.
        "traceparent": current_traceparent(),
    }
    # A retry of a request that was already accepted adds no work, so it gets
    # its answer before admission. A busy queue must not turn it into a 429.
    if idempotency_key is not None:
        existing = await fetch_one(res.pool, _SELECT_BY_IDEMPOTENCY_KEY, params)
        if existing is not None:
            return _replay(existing, input_hmac, response)
    await admit(res, caller)

    cdc = get_settings().job_transport == "cdc"
    row = await fetch_one(res.pool, _INSERT_JOB_WITH_OUTBOX if cdc else _INSERT_JOB, params)
    if row is None:
        existing = await fetch_one(res.pool, _SELECT_BY_IDEMPOTENCY_KEY, params)
        return _replay(existing, input_hmac, response)
    response.headers["Location"] = f"/requests/{row['id']}"
    return Accepted.model_validate(row)
