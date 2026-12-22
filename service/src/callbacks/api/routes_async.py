"""``POST /async``: store the work and answer at once."""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Response

from callbacks.api.admission import admit
from callbacks.api.auth import ApiKey
from callbacks.api.deps import Caller, json_body
from callbacks.api.openapi import json_request_body
from callbacks.api.problems import FieldError, ProblemError, problem_responses
from callbacks.api.resources import Res, Resources
from callbacks.api.schemas import Accepted, AsyncRequest
from callbacks.core import work
from callbacks.core.config import get_settings
from callbacks.core.db import connect
from callbacks.core.telemetry import current_traceparent
from callbacks.core.url_guard import CallbackUrlError, ParsedCallbackUrl, parse_callback_url
from callbacks.queries import requests

router = APIRouter(tags=["Work"])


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


def _replay(
    row: requests.GetRequestByIdempotencyKeyRow | None, input_hmac: bytes, response: Response
) -> Accepted:
    """Answers a repeated ``Idempotency-Key`` with the request that first used it.

    Raises:
        ProblemError: The key was first sent with a different input (422).
    """
    if row is None or not hmac.compare_digest(bytes(row.input_hmac), input_hmac):
        raise ProblemError(
            422,
            "idempotency-key-reused",
            "The idempotency key belongs to a different request",
            "This Idempotency-Key was first sent with a different body. "
            "Use a new key for new work.",
        )
    response.headers["Location"] = f"/requests/{row.id}"
    return Accepted.model_validate(row, from_attributes=True)


async def _find_by_idempotency_key(
    res: Resources, caller: ApiKey, idempotency_key: str | None
) -> requests.GetRequestByIdempotencyKeyRow | None:
    if idempotency_key is None:
        return None
    async with connect(res.engine) as conn:
        return await requests.AsyncQuerier(conn).get_request_by_idempotency_key(
            api_key_id=caller.id, idempotency_key=idempotency_key
        )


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
    # A retry of a request that was already accepted adds no work, so it gets
    # its answer before admission. A busy queue must not turn it into a 429.
    existing = await _find_by_idempotency_key(res, caller, idempotency_key)
    if existing is not None:
        return _replay(existing, input_hmac, response)
    await admit(res, caller)

    async with connect(res.engine) as conn:
        querier = requests.AsyncQuerier(conn)
        cdc = get_settings().job_transport == "cdc"
        insert = querier.insert_job_with_outbox if cdc else querier.insert_job
        row = await insert(
            api_key_id=caller.id,
            input_hmac=memoryview(input_hmac),
            text=body.text,
            salt=body.salt,
            iterations=body.iterations,
            callback_url=url.url,
            callback_host=url.host,
            idempotency_key=idempotency_key,
            # The workers continue this request's trace from the saved context.
            traceparent=current_traceparent(),
        )
    if row is None:
        # Another request inserted the same key a moment ago.
        existing = await _find_by_idempotency_key(res, caller, idempotency_key)
        return _replay(existing, input_hmac, response)
    response.headers["Location"] = f"/requests/{row.id}"
    return Accepted.model_validate(row, from_attributes=True)
