"""Process-wide observability wiring.

Configuration happens once per process. ``ensure_observability`` is intentionally
idempotent so repeated application construction (for example in tests) does not
register duplicate Prometheus collectors or replace a live tracer provider.
"""

from __future__ import annotations

from dataclasses import dataclass

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter
from prometheus_client import CollectorRegistry

from test_resolution.config.settings import Settings
from test_resolution.observability.metrics import (
    MetricsSink,
    NoOpMetrics,
    build_metrics,
    get_metrics,
    metrics_registry,
    reset_metrics,
    set_metrics,
)
from test_resolution.observability.tracing import (
    configure_tracing,
    current_trace_context,
    current_trace_ids,
    extract_trace_context,
    get_tracer,
    inject_trace_context,
    reset_tracing,
    span,
)


@dataclass(frozen=True, slots=True)
class Observability:
    """The configured observability handles for this process."""

    enabled: bool
    metrics_enabled: bool
    metrics: MetricsSink
    tracer_provider: TracerProvider
    meter_provider: MeterProvider
    registry: CollectorRegistry

    def render_metrics(self) -> bytes:
        if not self.metrics_enabled:
            return b""
        renderer = getattr(self.metrics, "render", None)
        if renderer is None:
            return b""
        result = renderer()
        return result if isinstance(result, bytes) else b""


_state: Observability | None = None


def configure_observability(
    settings: Settings,
    *,
    span_exporter: SpanExporter | None = None,
    registry: CollectorRegistry | None = None,
) -> Observability:
    """Build fresh observability handles, replacing any previous process state."""

    global _state

    if settings.observability_enabled:
        tracer_provider = configure_tracing(
            enabled=True,
            service_name=settings.service_name,
            service_namespace=settings.otel_service_namespace,
            environment=settings.app_env.value,
            exporter=settings.otel_traces_exporter,
            endpoint=settings.otel_exporter_otlp_endpoint,
            sample_ratio=settings.otel_traces_sample_ratio,
            span_exporter=span_exporter,
        )
    else:
        tracer_provider = configure_tracing(
            enabled=False,
            service_name=settings.service_name,
            service_namespace=settings.otel_service_namespace,
            environment=settings.app_env.value,
            exporter="none",
            endpoint="",
            sample_ratio=0.0,
            span_exporter=None,
        )

    metrics: MetricsSink
    meter_provider: MeterProvider
    resolved_registry: CollectorRegistry
    metrics_active = settings.observability_enabled and settings.metrics_enabled
    if metrics_active:
        prometheus_metrics, meter_provider, resolved_registry = build_metrics(
            service_name=settings.service_name,
            service_namespace=settings.otel_service_namespace,
            environment=settings.app_env.value,
            registry=registry,
        )
        metrics = prometheus_metrics
        set_metrics(metrics, resolved_registry)
    else:
        metrics = NoOpMetrics()
        resolved_registry = registry or CollectorRegistry(auto_describe=True)
        meter_provider = MeterProvider()
        set_metrics(metrics, resolved_registry)

    _state = Observability(
        enabled=settings.observability_enabled,
        metrics_enabled=metrics_active,
        metrics=metrics,
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
        registry=resolved_registry,
    )
    return _state


def ensure_observability(
    settings: Settings,
    *,
    span_exporter: SpanExporter | None = None,
    registry: CollectorRegistry | None = None,
) -> Observability:
    """Return the configured state, building it only once per process."""

    global _state
    if _state is not None and span_exporter is None and registry is None:
        return _state
    return configure_observability(
        settings,
        span_exporter=span_exporter,
        registry=registry,
    )


def get_observability() -> Observability | None:
    return _state


def reset_observability() -> None:
    """Testing hook: drop providers and return to a no-op metrics sink."""

    global _state
    reset_tracing()
    reset_metrics()
    _state = None


__all__ = [
    "Observability",
    "configure_observability",
    "current_trace_context",
    "current_trace_ids",
    "ensure_observability",
    "extract_trace_context",
    "get_metrics",
    "get_observability",
    "get_tracer",
    "inject_trace_context",
    "metrics_registry",
    "reset_observability",
    "span",
]
