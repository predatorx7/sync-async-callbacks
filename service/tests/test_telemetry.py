"""Telemetry stays off without an endpoint, and a saved trace context continues its trace."""

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from callbacks.core import db, telemetry
from callbacks.core.telemetry import (
    ENDPOINT_ENV,
    configure_telemetry,
    current_traceparent,
    parent_context,
)
from callbacks.queries import api_keys


@pytest.mark.parametrize("value", [None, "", "  "])
def test_no_endpoint_leaves_the_api_in_no_op_mode(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    # Compose passes an empty value when the variable isn't set on the host.
    if value is None:
        monkeypatch.delenv(ENDPOINT_ENV, raising=False)
    else:
        monkeypatch.setenv(ENDPOINT_ENV, value)

    assert configure_telemetry("callbacks-test") is False
    assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
    assert current_traceparent() is None


def test_a_saved_traceparent_continues_the_trace_in_another_process() -> None:
    api = TracerProvider().get_tracer("api")
    worker = TracerProvider().get_tracer("worker")

    with api.start_as_current_span("POST /async") as request_span:
        saved = current_traceparent()
    with worker.start_as_current_span("job.run", context=parent_context(saved)) as job_span:
        pass

    assert job_span.get_span_context().trace_id == request_span.get_span_context().trace_id
    assert job_span.parent is not None
    assert job_span.parent.span_id == request_span.get_span_context().span_id


def test_a_request_without_a_saved_context_starts_no_trace_in_a_worker() -> None:
    # Rows written while telemetry was off have no traceparent.
    assert not trace.get_current_span(parent_context(None)).get_span_context().is_valid


async def test_a_statement_span_names_its_query_and_carries_no_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "tracer", provider.get_tracer("test"))
    engine = db.create_engine(max_size=1)
    telemetry.trace_statements(engine)
    secret = b"a-key-hash-that-must-not-leak"

    try:
        async with db.connect(engine) as conn:
            await api_keys.AsyncQuerier(conn).get_active_api_key(key_hash=memoryview(secret))
    except db.DatabaseError as exc:
        pytest.skip(f"Postgres isn't reachable: {type(exc).__name__}")
    finally:
        await engine.dispose()

    [span] = [span for span in exporter.get_finished_spans() if span.name == "get_active_api_key"]
    assert span.attributes is not None
    assert set(span.attributes) == {"db.system.name", "db.query.text"}
    assert "key_hash = " in str(span.attributes["db.query.text"])
    assert secret.decode() not in str(dict(span.attributes))
