"""The delivery worker: sends each finished job's result to its callback URL.

Run it with ``python -m callbacks.workers.delivery``. Delivery is at least
once: a receiver can get the same callback again, always with the same
``webhook-id``, and uses that id to ignore duplicates.
"""

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import aiohttp
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacks.core.backoff import decide_retry, parse_retry_after
from callbacks.core.config import Settings, check_startup_settings, get_settings
from callbacks.core.db import DatabaseError, connect, create_engine
from callbacks.core.logging import configure_logging, get_logger
from callbacks.core.signing import sign_with_each
from callbacks.core.telemetry import (
    configure_telemetry,
    delivery_attempts,
    inject_traceparent,
    parent_context,
    tracer,
)
from callbacks.core.url_guard import (
    BlockedAddressError,
    CallbackUrlError,
    GuardedResolver,
    parse_callback_url,
)
from callbacks.queries import deliveries
from callbacks.workers.runtime import (
    required,
    retry_write,
    sleep_until_stop,
    stop_on_signals,
    worker_owner,
)

IDLE_SLEEP_S = 0.1
ERROR_SLEEP_S = 1.0
USER_AGENT = "callbacks/0.1"

log = get_logger("delivery")


@dataclass(frozen=True, slots=True)
class SendResult:
    """What one attempt found out. ``error_kind`` is None when the receiver accepted."""

    http_status: int | None
    error_kind: str | None
    retryable: bool
    retry_after_s: float | None = None


def classify_status(status: int) -> tuple[str | None, bool]:
    """Maps a response status to ``(error_kind, retryable)``.

    Only statuses that can change on their own are retried: the receiver is
    busy (408, 429) or broken (5xx). A redirect or another 4xx means the
    callback URL itself is wrong, and a retry would get the same answer. So
    does a 1xx status as the final answer, which isn't a valid reply.
    """
    if 200 <= status < 300:
        return None, False
    if status in (408, 429):
        return f"http_{status}", True
    if status >= 500:
        return "http_5xx", True
    if 300 <= status < 400:
        return "http_3xx", False
    if status < 200:
        return "http_1xx", False
    return "http_4xx", False


def classify_error(exc: Exception) -> tuple[str, bool]:
    """Maps a failed attempt to ``(error_kind, retryable)``.

    The kinds are coarse on purpose. The exception text can hold a resolved
    address, so it's never stored or logged.
    """
    if isinstance(exc, BlockedAddressError):
        return "blocked_url", False
    if isinstance(exc, TimeoutError):
        return "timeout", True
    if isinstance(exc, aiohttp.ClientConnectorDNSError):
        return "dns_error", True
    if isinstance(exc, aiohttp.ClientSSLError):
        return "tls_error", True
    return "connect_error", True


def callback_body(request: deliveries.GetCallbackRequestRow) -> bytes:
    """Returns the callback body: compact JSON, the exact bytes that are signed."""
    succeeded = request.status == "succeeded"
    result = {"digest_hex": request.digest_hex, "iterations": request.iterations}
    payload = {
        "id": str(request.id),
        "status": request.status,
        "result": result if succeeded else None,
        "error": None if succeeded else request.error,
        "created_at": _timestamp(request.created_at),
        "finished_at": _timestamp(required(request.finished_at, "finish time")),
    }
    return json.dumps(payload, separators=(",", ":")).encode()


def create_session(settings: Settings) -> aiohttp.ClientSession:
    """Returns the HTTP session that every callback goes through.

    Every attempt opens a new connection (no DNS cache, no keep-alive), so
    every attempt resolves the host again and passes through the address
    check. Proxy settings from the environment are ignored: a proxy would do
    the name lookup itself and skip the check.
    """
    connector = aiohttp.TCPConnector(
        resolver=GuardedResolver(settings),
        use_dns_cache=False,
        force_close=True,
        limit=settings.delivery_concurrency,
    )
    timeout = aiohttp.ClientTimeout(
        total=settings.callback_total_timeout_s, connect=settings.callback_connect_timeout_s
    )
    return aiohttp.ClientSession(connector=connector, timeout=timeout, trust_env=False)


class DeliveryWorker:
    """Claims due callbacks and sends them, a bounded number at a time."""

    def __init__(
        self,
        engine: AsyncEngine,
        session: aiohttp.ClientSession,
        settings: Settings,
        owner: str,
    ) -> None:
        self._engine = engine
        self._session = session
        self._settings = settings
        self._owner = owner
        self._in_flight: set[asyncio.Task[None]] = set()

    async def step(self) -> int:
        """Claims one batch and starts it. Returns the number of callbacks claimed.

        The worker claims only what it can send at once, so a claimed callback
        never waits in a local queue while its lease runs out.
        """
        settings = self._settings
        free = settings.delivery_concurrency - len(self._in_flight)
        if free <= 0:
            return 0
        async with connect(self._engine) as conn:
            found = deliveries.AsyncQuerier(conn).claim_deliveries(
                owner=self._owner,
                max_deliveries=min(free, settings.delivery_batch),
                lease=timedelta(seconds=settings.delivery_lease_s),
                host_cap=settings.delivery_host_cap,
            )
            claimed = [delivery async for delivery in found]
        for delivery in claimed:
            task = asyncio.create_task(self._run_attempt(delivery))
            self._in_flight.add(task)
            task.add_done_callback(self._in_flight.discard)
        return len(claimed)

    async def drain(self) -> None:
        """Waits for every attempt that has started."""
        if self._in_flight:
            await asyncio.gather(*self._in_flight, return_exceptions=True)

    async def run(self, stop: asyncio.Event) -> None:
        """Claims and sends callbacks until ``stop`` is set, then finishes what started."""
        while not stop.is_set():
            try:
                claimed = await self.step()
            except DatabaseError as exc:
                log.warning("claim_failed", error=type(exc).__name__)
                await sleep_until_stop(stop, ERROR_SLEEP_S)
                continue
            if claimed == 0 and self._in_flight:
                # Nothing claimable while attempts are running (for example, a host
                # at its cap): wake as soon as one finishes, not on a timer.
                await asyncio.wait(
                    self._in_flight, timeout=IDLE_SLEEP_S, return_when=asyncio.FIRST_COMPLETED
                )
            elif claimed == 0:
                await sleep_until_stop(stop, IDLE_SLEEP_S)
        await self.drain()

    async def _run_attempt(self, delivery: deliveries.ClaimDeliveriesRow) -> None:
        """Runs one attempt and keeps any error away from the worker loop.

        An error that reaches this point came from the database: the attempt
        couldn't be loaded or recorded. The callback stays ``in_flight`` under
        its lease, and a worker claims it again once the lease expires. That
        claim counts as the next attempt, so the trace can skip a number.
        """
        try:
            await self._attempt(delivery)
        except Exception as exc:  # One bad callback must not stop the worker.
            request_id = str(delivery.request_id)
            log.error("attempt_error", request_id=request_id, error=type(exc).__name__)

    async def _attempt(self, delivery: deliveries.ClaimDeliveriesRow) -> None:
        request_id = delivery.request_id
        started_at = datetime.now(UTC)
        started = time.monotonic()
        request = await self._load_request(request_id)
        # The span never records an exception: its text can hold a resolved address.
        with tracer.start_as_current_span(
            "callback.attempt",
            context=parent_context(request.traceparent),
            kind=SpanKind.CLIENT,
            attributes={"request.id": str(request_id), "attempt.number": delivery.attempt_count},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                result = await self._send(request)
            except Exception as exc:
                # A send that fails in a way nobody planned for is still an attempt.
                # Recording it as a retry lets the attempt limit and the deadline end
                # the delivery. Dropping it would repeat the same failure every lease.
                log.error("send_error", request_id=str(request_id), error=type(exc).__name__)
                result = SendResult(None, "internal_error", retryable=True)
            duration_ms = int((time.monotonic() - started) * 1000)

            outcome, error_kind, next_attempt_at = self._decide(result, delivery)
            span.set_attribute("callback.outcome", outcome)
            metric_attributes = {"outcome": outcome}
            if error_kind is not None:
                span.set_attribute("error.kind", error_kind)
                span.set_status(StatusCode.ERROR, error_kind)
                metric_attributes["error_kind"] = error_kind
            delivery_attempts.add(1, metric_attributes)
            recorded = await self._record(
                request_id,
                outcome,
                started_at,
                duration_ms,
                result.http_status,
                error_kind,
                next_attempt_at,
            )
            # False means this worker no longer held the lease: another worker owns the
            # callback now, or an earlier try of this write went through.
            log.info(
                "delivery_attempt" if recorded else "delivery_lease_lost",
                request_id=str(request_id),
                attempt=delivery.attempt_count,
                outcome=outcome,
                http_status=result.http_status,
                error_kind=error_kind,
                duration_ms=duration_ms,
            )

    def _decide(
        self, result: SendResult, delivery: deliveries.ClaimDeliveriesRow
    ) -> tuple[str, str | None, datetime | None]:
        """Returns ``(outcome, error_kind, next_attempt_at)`` for ``record_attempt``."""
        if result.error_kind is None:
            return "delivered", None, None
        if not result.retryable:
            return "dead", result.error_kind, None
        decision = decide_retry(
            result.error_kind,
            # A redelivery starts the retry limits over, but not the attempt numbers.
            delivery.attempt_count - delivery.attempts_before_redelivery,
            required(delivery.first_attempt_at, "first attempt time"),
            datetime.now(UTC),
            result.retry_after_s,
            self._settings,
        )
        return decision.outcome, decision.error_kind, decision.next_attempt_at

    async def _send(self, request: deliveries.GetCallbackRequestRow) -> SendResult:
        """Sends one signed callback and reports what happened. Sends nothing if it must not."""
        if request.revoked_at is not None:
            return SendResult(None, "key_revoked", retryable=False)
        callback_url = required(request.callback_url, "callback URL")
        try:
            target = parse_callback_url(callback_url, self._settings)
        except CallbackUrlError:
            return SendResult(None, "blocked_url", retryable=False)

        body = callback_body(request)
        message_id = str(request.id)
        timestamp = int(time.time())
        headers = {
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "webhook-id": message_id,
            "webhook-timestamp": str(timestamp),
            "webhook-signature": sign_with_each(
                _signing_secrets(request), message_id, timestamp, body
            ),
        }
        inject_traceparent(headers)
        status: int | None = None
        retry_after: str | None = None
        try:
            # The outer timeout also bounds a receiver that sends its response forever.
            async with (
                asyncio.timeout(self._settings.callback_total_timeout_s),
                self._session.post(
                    target.url, data=body, headers=headers, allow_redirects=False
                ) as response,
            ):
                status = response.status
                retry_after = response.headers.get("Retry-After")
                await response.content.read(self._settings.callback_max_response_bytes)
                response.close()
        except (BlockedAddressError, TimeoutError, aiohttp.ClientError, OSError) as exc:
            # The status line is the receiver's answer. A body that stalls or
            # breaks after it doesn't change the outcome.
            if status is None:
                error_kind, retryable = classify_error(exc)
                return SendResult(None, error_kind, retryable)
        error_kind, retryable = classify_status(status)
        retry_after_s = parse_retry_after(retry_after, datetime.now(UTC)) if retryable else None
        return SendResult(status, error_kind, retryable, retry_after_s)

    async def _load_request(self, request_id: UUID) -> deliveries.GetCallbackRequestRow:
        """Loads what the callback needs, with the caller's current secret and revocation."""
        async with connect(self._engine) as conn:
            row = await deliveries.AsyncQuerier(conn).get_callback_request(id=request_id)
        if row is None:
            raise LookupError("The request for a claimed delivery doesn't exist.")
        return row

    async def _record(
        self,
        request_id: UUID,
        outcome: str,
        started_at: datetime,
        duration_ms: int,
        http_status: int | None,
        error_kind: str | None,
        next_attempt_at: datetime | None,
    ) -> bool:
        """Saves the outcome of an attempt. Returns false if the lease was lost."""

        async def write() -> bool:
            async with connect(self._engine) as conn:
                recorded = await deliveries.AsyncQuerier(conn).record_attempt(
                    request_id=request_id,
                    owner=self._owner,
                    outcome=outcome,
                    started_at=started_at,
                    duration_ms=duration_ms,
                    http_status=http_status,
                    error_kind=error_kind,
                    next_attempt_at=next_attempt_at,
                )
            return bool(recorded)

        return await retry_write(write)


def _signing_secrets(request: deliveries.GetCallbackRequestRow) -> list[str]:
    """Returns the caller's secret, then the one it replaced while that one is valid.

    The row is read for every attempt, so a rotation applies to callbacks
    that were queued before it.
    """
    secrets = [request.webhook_secret]
    if request.previous_webhook_secret_valid and request.previous_webhook_secret:
        secrets.append(request.previous_webhook_secret)
    return secrets


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


async def main() -> None:
    configure_logging()
    configure_telemetry("callbacks-delivery", sample_root_spans=False)
    settings = get_settings()
    check_startup_settings(settings)
    owner = worker_owner()
    stop = stop_on_signals()
    engine = create_engine()
    session = create_session(settings)
    log.info("worker_started", owner=owner, concurrency=settings.delivery_concurrency)
    try:
        await DeliveryWorker(engine, session, settings, owner).run(stop)
    finally:
        await session.close()
        await engine.dispose()
        log.info("worker_stopped", owner=owner)


if __name__ == "__main__":
    asyncio.run(main())
