"""OpenTelemetry tracing and W3C context propagation.

A tracer provider is kept in this module rather than in the global OpenTelemetry
registry. That keeps configuration deterministic for the API, the worker and the
test suite, and lets tests attach an in-memory span exporter without fighting the
one-shot global provider.

When tracing is disabled, spans are still created against the API's no-op tracers
so call sites do not branch. When an OTLP endpoint is configured, a batch
processor exports spans over the standard OTLP/HTTP protocol.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, MutableMapping
from contextlib import asynccontextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.context import Context
from opentelemetry.propagate import get_global_textmap, set_global_textmap
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.sdk.trace.sampling import (
    ALWAYS_OFF,
    ALWAYS_ON,
    ParentBased,
    Sampler,
    TraceIdRatioBased,
)
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_INSTRUMENTATION_NAME = "test_resolution"
_MAX_ATTRIBUTE_CHARS = 512

_tracer_provider: TracerProvider | None = None


def _resource(*, service_name: str, service_namespace: str, environment: str) -> Resource:
    return Resource.create(
        {
            "service.name": service_name,
            "service.namespace": service_namespace,
            "deployment.environment.name": environment,
        }
    )


def configure_tracing(
    *,
    enabled: bool,
    service_name: str,
    service_namespace: str,
    environment: str,
    exporter: str,
    endpoint: str,
    sample_ratio: float,
    span_exporter: SpanExporter | None = None,
) -> TracerProvider:
    """Build and install this process's tracer provider.

    ``span_exporter`` is an explicit test hook; production callers should leave
    it ``None`` and select ``exporter="otlp"`` with a validated endpoint.
    """

    global _tracer_provider

    # W3C trace-context plus baggage is the only propagation format we accept.
    set_global_textmap(
        CompositePropagator([TraceContextTextMapPropagator(), W3CBaggagePropagator()])
    )

    if not enabled:
        provider = TracerProvider(
            resource=_resource(
                service_name=service_name,
                service_namespace=service_namespace,
                environment=environment,
            ),
            sampler=ALWAYS_OFF,
        )
        _tracer_provider = provider
        return provider

    sampler: Sampler
    processor: BatchSpanProcessor | SimpleSpanProcessor | None
    if span_exporter is not None:
        sampler = ALWAYS_ON
        processor = SimpleSpanProcessor(span_exporter)
    elif exporter == "otlp":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        sampler = ParentBased(TraceIdRatioBased(sample_ratio))
        processor = BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint))
    else:
        sampler = ParentBased(TraceIdRatioBased(sample_ratio)) if sample_ratio > 0 else ALWAYS_OFF
        processor = None

    provider = TracerProvider(
        resource=_resource(
            service_name=service_name,
            service_namespace=service_namespace,
            environment=environment,
        ),
        sampler=sampler,
    )
    if processor is not None:
        provider.add_span_processor(processor)
    _tracer_provider = provider
    return provider


def get_tracer() -> trace.Tracer:
    """Return this process's tracer, or an API no-op tracer before configuration."""

    provider = _tracer_provider
    if provider is None:
        return trace.get_tracer(_INSTRUMENTATION_NAME)
    return provider.get_tracer(_INSTRUMENTATION_NAME)


def extract_trace_context(carrier: Mapping[str, Any] | None) -> Context:
    """Extract a W3C parent context from a queue payload or request headers."""

    if not carrier:
        return Context()
    cleaned = {
        str(key).lower(): str(value)
        for key, value in carrier.items()
        if isinstance(value, (str, bytes))
    }
    return get_global_textmap().extract(cleaned)


def inject_trace_context(carrier: MutableMapping[str, str]) -> None:
    """Inject the current W3C context into an outgoing carrier."""

    get_global_textmap().inject(carrier)


def current_trace_context() -> dict[str, str]:
    """Return ``{}`` when no valid span is active, otherwise a W3C carrier."""

    if not trace.get_current_span().get_span_context().is_valid:
        return {}
    carrier: dict[str, str] = {}
    inject_trace_context(carrier)
    return carrier


def current_trace_ids() -> tuple[str, str] | None:
    """Return ``(trace_id, span_id)`` as lowercase hex, when a span is active."""

    span_context = trace.get_current_span().get_span_context()
    if not span_context.is_valid:
        return None
    return f"{span_context.trace_id:032x}", f"{span_context.span_id:016x}"


def _clean_attributes(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    if not attributes:
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in attributes.items():
        if isinstance(value, bool | int | float):
            cleaned[key] = value
        elif value is None:
            continue
        else:
            text = str(value)
            cleaned[key] = text[:_MAX_ATTRIBUTE_CHARS]
    return cleaned


@asynccontextmanager
async def span(
    name: str,
    *,
    attributes: Mapping[str, Any] | None = None,
    kind: SpanKind = SpanKind.INTERNAL,
    context: Context | None = None,
) -> AsyncIterator[Span]:
    """Start an active span and record unexpected exceptions on it."""

    tracer = get_tracer()
    with tracer.start_as_current_span(
        name,
        context=context,
        kind=kind,
        attributes=_clean_attributes(attributes),
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except Exception as exc:
            current.record_exception(exc)
            current.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise


def set_span_error(span_handle: Span, exc: BaseException) -> None:
    """Record an expected failure without re-raising it from the context manager."""

    span_handle.record_exception(exc)
    span_handle.set_status(Status(StatusCode.ERROR, type(exc).__name__))


def reset_tracing() -> None:
    global _tracer_provider
    if _tracer_provider is not None:
        _tracer_provider.shutdown()
    _tracer_provider = None
