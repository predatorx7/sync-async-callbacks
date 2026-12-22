"""Error responses in the Problem Details format (RFC 9457)."""

from collections.abc import Mapping, Sequence
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException

from callbacks.core.db import DatabaseUnavailableError
from callbacks.core.logging import get_logger

PROBLEM_MEDIA_TYPE = "application/problem+json"

log = get_logger(__name__)


class FieldError(BaseModel):
    detail: str = Field(description="What is wrong with the value.")
    pointer: str | None = Field(
        default=None, description="A JSON Pointer to the field in the request body."
    )
    parameter: str | None = Field(
        default=None, description="The name of the query, path, or header parameter."
    )


class Problem(BaseModel):
    """An error, in the Problem Details format (RFC 9457)."""

    type: str = Field(description="A URI reference that identifies the kind of problem.")
    title: str = Field(description="A short summary of the kind of problem.")
    status: int = Field(description="The HTTP status code.")
    detail: str = Field(description="What went wrong in this request, and what to do next.")
    instance: str = Field(description="The path of the request that failed.")
    errors: list[FieldError] | None = Field(
        default=None, description="One entry per invalid field. Present on validation errors."
    )


class ProblemError(Exception):
    """Raise this anywhere in a handler to answer with a problem response."""

    def __init__(
        self,
        status: int,
        slug: str,
        title: str,
        detail: str,
        *,
        headers: Mapping[str, str] | None = None,
        errors: Sequence[FieldError] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.slug = slug
        self.title = title
        self.detail = detail
        self.headers = headers
        self.errors = errors


def problem_response(
    request: Request,
    status: int,
    slug: str,
    title: str,
    detail: str,
    *,
    headers: Mapping[str, str] | None = None,
    errors: Sequence[FieldError] | None = None,
) -> JSONResponse:
    """Builds every error response, so that all of them have the same shape."""
    problem = Problem(
        type=f"/problems/{slug}",
        title=title,
        status=status,
        detail=detail,
        instance=request.url.path,
        errors=list(errors) if errors else None,
    )
    return JSONResponse(
        problem.model_dump(exclude_none=True),
        status_code=status,
        headers=dict(headers) if headers else None,
        media_type=PROBLEM_MEDIA_TYPE,
    )


def _field_error(error: Mapping[str, Any]) -> FieldError:
    """Converts one Pydantic error. It never copies the rejected value."""
    source, *path = error["loc"] or ("body",)
    if source == "body":
        return FieldError(detail=error["msg"], pointer="/".join(["#", *map(str, path)]))
    return FieldError(detail=error["msg"], parameter=str(path[-1]) if path else str(source))


async def _on_problem(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ProblemError)
    return problem_response(
        request,
        exc.status,
        exc.slug,
        exc.title,
        exc.detail,
        headers=exc.headers,
        errors=exc.errors,
    )


async def _on_validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    return problem_response(
        request,
        422,
        "validation-error",
        "The request is not valid",
        "Fix the fields listed in errors, then send the request again.",
        errors=[_field_error(error) for error in exc.errors()],
    )


async def _on_http_error(request: Request, exc: Exception) -> JSONResponse:
    """Handles the errors the router raises itself, such as 404 and 405."""
    assert isinstance(exc, HTTPException)
    phrase = HTTPStatus(exc.status_code).phrase
    return problem_response(
        request,
        exc.status_code,
        phrase.lower().replace(" ", "-"),
        phrase,
        f"{request.method} {request.url.path} can't be served: {phrase.lower()}.",
        headers=exc.headers,
    )


async def _on_database_error(request: Request, exc: Exception) -> JSONResponse:
    """Turns a busy or unreachable database into a fast, retryable answer.

    It handles every class in ``DatabaseUnavailableError``: a lost or refused
    connection, and a pool whose connections are all in use.
    """
    log.warning("database_unavailable", error=type(exc).__name__, path=request.url.path)
    return problem_response(
        request,
        503,
        "database-unavailable",
        "The database is busy or unreachable",
        "The request wasn't processed. Retry after the delay in the Retry-After header.",
        headers={"Retry-After": "1"},
    )


async def _on_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    log.error("unhandled_error", error=type(exc).__name__, path=request.url.path)
    return problem_response(
        request,
        500,
        "internal-error",
        "Internal error",
        "The service failed to process the request. Retrying might help.",
    )


def register_problem_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ProblemError, _on_problem)
    app.add_exception_handler(RequestValidationError, _on_validation_error)
    app.add_exception_handler(HTTPException, _on_http_error)
    for error in DatabaseUnavailableError:
        app.add_exception_handler(error, _on_database_error)
    app.add_exception_handler(Exception, _on_unexpected_error)


_DESCRIPTIONS = {
    401: "The API key is missing, unknown, or revoked.",
    404: "No request with this ID belongs to the caller.",
    409: "The callback can't be queued again, because it isn't dead.",
    413: "The request body is larger than the limit.",
    422: "The request is not valid. The `errors` member lists each invalid field.",
    429: "Too many requests. Wait for the time in the `Retry-After` header.",
    503: "The service is at capacity or a dependency is unreachable. Retry later.",
}


def problem_responses(*statuses: int | tuple[int, str]) -> dict[int | str, dict[str, Any]]:
    """Returns OpenAPI entries that document the given error statuses.

    A bare status gets the shared description. A ``(status, description)``
    pair documents a status that means something else on one route.
    """
    content = {PROBLEM_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}}
    pairs = [(item, _DESCRIPTIONS[item]) if isinstance(item, int) else item for item in statuses]
    return {status: {"description": text, "content": content} for status, text in pairs}
