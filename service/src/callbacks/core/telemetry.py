"""OpenTelemetry traces and metrics. Off unless an OTLP endpoint is set.

Telemetry is on only when ``OTEL_EXPORTER_OTLP_ENDPOINT`` has a value. When
it's off, nothing here starts a thread or opens a connection: the tracer and
the instruments below stay the no-op ones of the OpenTelemetry API, so the
calls in the request path cost almost nothing.

An async request crosses three processes. The API saves its trace context on
the request row, and each worker continues from it, so one trace shows the
request, the job, and every callback attempt.
"""

import os
import re
from typing import Any, Literal

from opentelemetry import metrics, trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF, ALWAYS_ON, ParentBased
from opentelemetry.trace import SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from sqlalchemy import event
from sqlalchemy.engine import ExceptionContext
from sqlalchemy.ext.asyncio import AsyncEngine

ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"

RefusalReason = Literal[
    "rate_limited", "queue_delay", "caller_quota", "sync_busy", "signup_rate_limited"
]

# The name that sqlc puts at the top of every generated statement.
_QUERY_NAME = re.compile(r"-- name: (\w+)")
_SPAN_KEY = "callbacks_span"

_propagator = TraceContextTextMapPropagator()
_meter = metrics.get_meter("callbacks")

tracer = trace.get_tracer("callbacks")

# Metric attributes stay low in cardinality: never a request id, a caller id,
# or a host name.
_requests_refused = _meter.create_counter(
    "callbacks.requests.refused",
    unit="{request}",
    description="Requests turned away to protect the service, by reason.",
)
job_duration = _meter.create_histogram(
    "callbacks.job.duration",
    unit="s",
    description="Time the work takes, by mode (sync or async).",
    explicit_bucket_boundaries_advisory=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10],
)
delivery_attempts = _meter.create_counter(
    "callbacks.delivery.attempts",
    unit="{attempt}",
    description="Callback attempts, by outcome and error kind.",
)
queue_oldest_age = _meter.create_gauge(
    "callbacks.queue.oldest_age",
    unit="s",
    description="Age of the oldest queued request.",
)
queue_depth = _meter.create_gauge(
    "callbacks.queue.depth",
    unit="{request}",
    description="Requests that wait for a compute worker.",
)


def configure_telemetry(service_name: str, *, sample_root_spans: bool = True) -> bool:
    """Turns telemetry on if an OTLP endpoint is set. Returns whether it's on.

    Call it once per process, before the process creates its database engine.
    An unset or empty ``OTEL_EXPORTER_OTLP_ENDPOINT`` means off.

    Spans and metrics leave over OTLP/HTTP from background threads. The span
    queue is bounded and drops spans when it's full, so a slow or missing
    collector never blocks a request. Both providers flush at exit.

    Args:
        service_name: The ``service.name`` that names this process in a trace.
        sample_root_spans: Whether a span without a parent starts a trace. The
            workers pass False: their polling queries have no parent and would
            bury the traces of real requests. A span that continues a
            request's trace is always kept.
    """
    if not telemetry_enabled():
        return False
    # The stable HTTP conventions leave the host name out of metric attributes.
    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")
    resource = Resource.create({"service.name": service_name})

    root_sampler = ALWAYS_ON if sample_root_spans else ALWAYS_OFF
    tracer_provider = TracerProvider(resource=resource, sampler=ParentBased(root_sampler))
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tracer_provider)

    reader = PeriodicExportingMetricReader(OTLPMetricExporter())
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))
    return True


def telemetry_enabled() -> bool:
    """Returns whether an OTLP endpoint is set, which is what turns telemetry on."""
    return bool(os.environ.get(ENDPOINT_ENV, "").strip())


def trace_statements(engine: AsyncEngine) -> None:
    """Records one span for each statement that the engine runs.

    A span is named after its query in ``db/queries``, and carries the SQL
    text with placeholders. It never carries the parameter values, the
    database address, or the text of an error, which can quote the values.
    """
    event.listen(engine.sync_engine, "before_cursor_execute", _start_statement_span)
    event.listen(engine.sync_engine, "after_cursor_execute", _end_statement_span)
    event.listen(engine.sync_engine, "handle_error", _fail_statement_span)


def _start_statement_span(
    conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
) -> None:
    named = _QUERY_NAME.match(statement)
    name = named.group(1) if named else statement.split(maxsplit=1)[0].lower()
    attributes = {"db.system.name": "postgresql", "db.query.text": statement}
    span = tracer.start_span(name, kind=SpanKind.CLIENT, attributes=attributes)
    setattr(context, _SPAN_KEY, span)


def _end_statement_span(
    conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
) -> None:
    getattr(context, _SPAN_KEY).end()


def _fail_statement_span(error: ExceptionContext) -> None:
    span = getattr(error.execution_context, _SPAN_KEY, None)
    if span is not None:
        span.set_status(StatusCode.ERROR, type(error.original_exception).__name__)
        span.end()


def current_traceparent() -> str | None:
    """Returns the active span's W3C ``traceparent``, or None when there's no span."""
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    return carrier.get("traceparent")


def parent_context(traceparent: str | None) -> Context:
    """Returns a context under which a new span continues the saved trace."""
    return _propagator.extract({"traceparent": traceparent} if traceparent else {})


def inject_traceparent(headers: dict[str, str]) -> None:
    """Adds the active span's ``traceparent`` header, so a receiver can join the trace."""
    _propagator.inject(headers)


def count_refusal(reason: RefusalReason) -> None:
    """Counts one request that was refused with a 429 or a 503."""
    _requests_refused.add(1, {"reason": reason})
