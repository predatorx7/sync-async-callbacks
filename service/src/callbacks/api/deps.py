"""Dependencies that run the per-request checks in a fixed order.

The order is cheapest first: authentication, then the rate limit, then body
validation, then the extra rate-limit charge for a large job. Each step
depends on the one before it, so a request that fails an early check never
reaches a later, more expensive one.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError

from callbacks.api.auth import ApiKey, authenticate
from callbacks.api.ratelimit import enforce_rate_limit, work_tokens
from callbacks.api.resources import Res


async def current_caller(res: Res, key: Annotated[ApiKey, Depends(authenticate)]) -> ApiKey:
    await enforce_rate_limit(res, key)
    return key


Caller = Annotated[ApiKey, Depends(current_caller)]


def json_body[M: BaseModel](model: type[M]) -> Callable[..., Awaitable[M]]:
    """Returns a dependency that reads and validates the JSON body as ``model``.

    FastAPI parses a declared body parameter before it runs any dependency.
    Reading the body here instead keeps parsing behind authentication and
    the rate limit.
    """

    async def read_body(request: Request, res: Res, caller: Caller) -> M:
        try:
            body = model.model_validate_json(await request.body())
        except ValidationError as exc:
            errors = exc.errors(include_url=False, include_context=False, include_input=False)
            for error in errors:
                error["loc"] = ("body", *error["loc"])
            raise RequestValidationError(errors) from None
        # The caller already paid one token to get this far. A job that asks
        # for more work pays the rest now that its size is known.
        iterations = getattr(body, "iterations", None)
        if isinstance(iterations, int):
            extra = work_tokens(iterations) - 1
            if extra > 0:
                await enforce_rate_limit(res, caller, extra)
        return body

    return read_body
