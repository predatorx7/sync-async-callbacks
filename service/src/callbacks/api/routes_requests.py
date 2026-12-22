"""Reading a caller's requests, and queueing a dead callback again."""

import hashlib
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request, Response

from callbacks.api.deps import Caller
from callbacks.api.problems import ProblemError, problem_responses
from callbacks.api.resources import Res
from callbacks.api.schemas import (
    Delivery,
    DeliveryStatus,
    Mode,
    Redelivery,
    RequestDetail,
    RequestList,
    RequestSummary,
    Status,
)
from callbacks.core.db import connect
from callbacks.queries import models, requests

router = APIRouter(tags=["Requests"])


@router.get(
    "/requests",
    summary="List your requests",
    response_model=RequestList,
    response_model_exclude_none=True,
    responses={
        200: {
            "headers": {
                "Link": {
                    "description": 'The next page, as `<url>; rel="next"`. '
                    "Absent on the last page.",
                    "schema": {"type": "string"},
                }
            }
        },
        **problem_responses(401, 422, 429, 503),
    },
)
async def list_requests(
    request: Request,
    response: Response,
    res: Res,
    caller: Caller,
    mode: Annotated[Mode | None, Query(description="Return only requests of this mode.")] = None,
    status: Annotated[
        Status | None, Query(description="Return only requests in this status.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100, description="The page size.")] = 20,
    cursor: Annotated[
        UUID | None,
        Query(description="The ID of the last request on the previous page."),
    ] = None,
) -> RequestList:
    """Returns the requests made with your API key, newest first.

    To get the next page, follow the URL in the `Link` header.
    """
    async with connect(res.engine) as conn:
        found = requests.AsyncQuerier(conn).list_requests(
            api_key_id=caller.id,
            mode=models.RequestMode(mode) if mode else None,
            status=models.RequestStatus(status) if status else None,
            cursor=cursor,
            page_size=limit + 1,  # One extra row tells whether another page exists.
        )
        rows = [row async for row in found]
    items = [RequestSummary.model_validate(row, from_attributes=True) for row in rows[:limit]]
    if len(rows) > limit:
        next_url = request.url.include_query_params(cursor=str(items[-1].id))
        response.headers["Link"] = f'<{next_url.path}?{next_url.query}>; rel="next"'
    return RequestList(items=items)


def _cache_control(detail: RequestDetail) -> str:
    """Lets a client keep a response only when nothing in it can change any more."""
    if detail.mode is Mode.SYNC:
        settled = detail.finished_at is not None
    else:
        settled = detail.delivery is not None and detail.delivery.status is DeliveryStatus.DELIVERED
    return "private, max-age=3600" if settled else "private, no-cache"


def _next_attempt_at(row: requests.GetRequestRow) -> datetime | None:
    """Returns when the next attempt is due, or None when no attempt is waiting.

    The column keeps its last value after a callback is delivered or dead,
    and that past time would read as an attempt still to come.
    """
    waiting = row.delivery_status in (
        models.DeliveryStatus.PENDING,
        models.DeliveryStatus.RETRY_SCHEDULED,
    )
    return row.next_attempt_at if waiting else None


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if if_none_match is None:
        return False
    tags = [tag.strip().removeprefix("W/") for tag in if_none_match.split(",")]
    return "*" in tags or etag in tags


@router.get(
    "/requests/{request_id}",
    summary="Get one request and its callback deliveries",
    response_model=RequestDetail,
    responses={
        200: {
            "headers": {
                "ETag": {
                    "description": "A validator for the current state of the request.",
                    "schema": {"type": "string"},
                },
                "Cache-Control": {
                    "description": "`private, max-age=3600` when the request can't change "
                    "any more. Otherwise `private, no-cache`.",
                    "schema": {"type": "string"},
                },
            }
        },
        304: {"description": "The request hasn't changed since the `ETag` you sent."},
        **problem_responses(401, 404, 422, 429, 503),
    },
)
async def get_request(
    request_id: UUID,
    res: Res,
    caller: Caller,
    if_none_match: Annotated[
        str | None,
        Header(
            alias="If-None-Match",
            description="The `ETag` of the copy you have. Lets the server answer `304`.",
        ),
    ] = None,
) -> Response:
    """Returns the request, its result, and every callback attempt so far.

    The response never includes `text`. To poll cheaply, send the last
    `ETag` in `If-None-Match`. The server answers `304` until something changes.
    """
    async with connect(res.engine) as conn:
        row = await requests.AsyncQuerier(conn).get_request(id=request_id, api_key_id=caller.id)
    if row is None:
        raise ProblemError(
            404,
            "request-not-found",
            "Request not found",
            f"No request with the ID {request_id} belongs to this API key.",
        )
    detail = RequestDetail.model_validate(row, from_attributes=True)
    if row.delivery_status is not None:
        async with connect(res.engine) as conn:
            found = requests.AsyncQuerier(conn).list_delivery_attempts(request_id=request_id)
            attempts = [attempt async for attempt in found]
        detail.delivery = Delivery.model_validate(
            {
                "status": row.delivery_status,
                "attempt_count": row.attempt_count,
                "next_attempt_at": _next_attempt_at(row),
                "delivered_at": row.delivered_at,
                "last_error": row.last_error,
                "attempts": attempts,
            },
            from_attributes=True,
        )

    body = detail.model_dump_json(exclude_none=True).encode()
    etag = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
    headers = {"ETag": etag, "Cache-Control": _cache_control(detail)}
    if _etag_matches(if_none_match, etag):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@router.post(
    "/requests/{request_id}/redeliver",
    summary="Queue a dead callback again",
    status_code=202,
    response_model=Redelivery,
    responses=problem_responses(401, 409, 422, 429, 503),
)
async def redeliver(request_id: UUID, res: Res, caller: Caller) -> Redelivery:
    """Puts a callback that reached the `dead` state back in the delivery queue.

    Use this endpoint after you fix your callback endpoint. The retry
    schedule starts over, and attempt numbers continue from the last one.
    A callback in any other state gets a `409` answer.
    """
    async with connect(res.engine) as conn:
        queued = await requests.AsyncQuerier(conn).redeliver(
            request_id=request_id, api_key_id=caller.id
        )
    if not queued:
        raise ProblemError(
            409,
            "not-redeliverable",
            "The callback can't be queued again",
            "Only a callback in the dead state, for a request that belongs to this "
            "API key, can be queued again.",
        )
    return Redelivery(id=request_id, delivery_status=DeliveryStatus.PENDING)
