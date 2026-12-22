"""The HTTP API process. Run it with ``uvicorn callbacks.api.app:app``."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from scalar_fastapi import (
    get_scalar_api_reference,  # pyright: ignore[reportUnknownVariableType]
)

from callbacks.api import health, routes_account, routes_async, routes_requests, routes_sync
from callbacks.api.auth import seed_api_keys
from callbacks.api.body_limit import BodyLimitMiddleware
from callbacks.api.openapi import build_openapi
from callbacks.api.problems import register_problem_handlers
from callbacks.api.ratelimit import TOKEN_BUCKET_LUA
from callbacks.api.resources import Resources
from callbacks.core import work
from callbacks.core.config import check_startup_settings, get_settings
from callbacks.core.db import create_engine
from callbacks.core.logging import configure_logging
from callbacks.core.redis_client import create_redis
from callbacks.core.telemetry import configure_telemetry

_DESCRIPTION = """
One piece of work, two ways to ask for it.

- `POST /sync` runs the work and returns the result in the response.
- `POST /async` queues the work and sends the result to your callback URL,
  signed, with retries.

Every endpoint except `POST /signup` and the health checks needs an API key,
sent as a bearer token. Where signup is on, `POST /signup` gives you a key
and a webhook secret. Errors use the Problem Details format (RFC 9457) with the media type
`application/problem+json`.
"""

_TAGS = [
    {"name": "Work", "description": "Submit work, inline or as a queued job."},
    {"name": "Requests", "description": "Read your requests and manage callback delivery."},
    {"name": "Account", "description": "Sign up, and rotate your API key and webhook secret."},
    {"name": "Health", "description": "Probes for load balancers and orchestrators."},
]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    configure_logging()
    settings = get_settings()
    check_startup_settings(settings)
    # Redis is on the path of every request, but only as an optimization or a
    # guard. Its short timeouts keep a slow Redis from slowing every request down.
    engine = create_engine()
    redis = create_redis(settings)
    executor = work.create_executor()
    try:
        await seed_api_keys(engine)
        app.state.resources = Resources(
            engine=engine,
            redis=redis,
            rate_limit_script=redis.register_script(TOKEN_BUCKET_LUA),
            executor=executor,
            sync_slots=asyncio.Semaphore(work.worker_count()),
        )
        yield
    finally:
        executor.shutdown()
        await redis.aclose()
        await engine.dispose()


app = FastAPI(
    title="Callbacks API",
    version="0.1.0",
    summary="Run a piece of work inline, or queue it and get a signed callback.",
    description=_DESCRIPTION,
    openapi_tags=_TAGS,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)
app.add_middleware(BodyLimitMiddleware, max_bytes=get_settings().max_body_bytes)
register_problem_handlers(app)
for module in (routes_sync, routes_async, routes_requests, routes_account, health):
    app.include_router(module.router)

# Telemetry is set up at import: the tracing middleware can't be added once
# the app has started.
if configure_telemetry("callbacks-api"):
    FastAPIInstrumentor.instrument_app(
        app, excluded_urls="healthz,readyz", exclude_spans=["receive", "send"]
    )


@app.get("/docs", include_in_schema=False)
async def docs() -> HTMLResponse:
    return get_scalar_api_reference(openapi_url="/openapi.json", title=app.title, telemetry=False)


def _openapi() -> dict[str, Any]:
    if app.openapi_schema is None:
        app.openapi_schema = build_openapi(app)
    return app.openapi_schema


app.openapi = _openapi
