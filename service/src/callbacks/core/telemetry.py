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
from typing import Literal

from opentelemetry import metrics, trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF, ALWAYS_ON, ParentBased
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"

RefusalReason = Literal["rate_limited", "queue_delay", "caller_quota", "sync_busy"]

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

    Call it once per process, before the process opens its database pool.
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
    if not os.environ.get(ENDPOINT_ENV, "").strip():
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

    # Spans carry the SQL text with placeholders, never the parameter values.
    PsycopgInstrumentor().instrument()
    return True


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
