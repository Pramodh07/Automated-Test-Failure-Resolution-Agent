"""Unit tests for the observability facade, metrics and trace propagation."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import CollectorRegistry

from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import JobStage
from test_resolution.domain.events import FailureEvent
from test_resolution.observability import (
    configure_observability,
    current_trace_context,
    ensure_observability,
    extract_trace_context,
    get_metrics,
    get_tracer,
    inject_trace_context,
    reset_observability,
)
from test_resolution.observability.metrics import (
    NoOpMetrics,
    PrometheusMetrics,
    _label,
)
from test_resolution.workers.execution_worker import ExecutionWorker
from tests.support.fakes import (
    InMemoryJobQueue,
    InMemoryWorkflowStore,
    valid_event_payload,
)
from tests.support.pipeline import build_pipeline


def make_settings(**overrides: Any) -> Settings:
    return Settings(
        _env_file=None,
        app_env=AppEnvironment.TEST,
        **overrides,
    )


def make_worker(
    store: InMemoryWorkflowStore,
    queue: InMemoryJobQueue,
    settings: Settings,
) -> ExecutionWorker:
    pipeline = build_pipeline(store, settings)
    return ExecutionWorker(
        store=store,
        queue=queue,
        settings=settings,
        worker_id="observability-test",
        evidence_service=pipeline.evidence.service,
        classification_service=pipeline.classification,
        investigation_service=pipeline.investigation,
    )


async def prepare(store: InMemoryWorkflowStore, queue: InMemoryJobQueue) -> None:
    result = await store.create_execution(
        event=FailureEvent.model_validate(valid_event_payload()),
        correlation_id="observability-test",
        actor_id="ci-webhook",
        job_stage=JobStage.VALIDATE_EVENT,
        max_attempts=3,
    )
    queue.enqueue(result.execution.id, JobStage.VALIDATE_EVENT)


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    reset_observability()
    yield
    reset_observability()


def test_configured_metrics_render_prometheus_text() -> None:
    registry = CollectorRegistry(auto_describe=True)
    state = configure_observability(make_settings(), registry=registry)
    metrics = get_metrics()

    metrics.record_execution_outcome(
        outcome="pr_created", category="product_bug", duration_seconds=12.5
    )
    metrics.record_failure_classification(category="test_data_issue", auto_investigate=True)
    metrics.record_validation(gate="regression", result="passed", mandatory=True)
    metrics.record_mcp_call(
        server="local", tool="read_repository_file", status="ok", duration_seconds=0.2
    )
    metrics.record_llm_request(
        provider="mock", model="approved-model", status="success", duration_seconds=0.1
    )
    metrics.record_llm_tokens(
        provider="mock", model="approved-model", prompt_tokens=10, completion_tokens=5
    )
    metrics.record_llm_cost(provider="mock", model="approved-model", cost_usd=0.01)
    metrics.record_queue_depth(3)

    body = state.render_metrics().decode("utf-8")

    assert "agent_executions_total" in body
    assert "agent_execution_duration_seconds" in body
    assert "failure_classification_total" in body
    assert "patch_validation_total" in body
    assert "mcp_tool_calls_total" in body
    assert "mcp_tool_duration_seconds" in body
    assert "llm_requests_total" in body
    assert "llm_tokens_total" in body
    assert "llm_cost_total" in body
    assert "queue_depth" in body
    assert 'outcome="pr_created"' in body
    assert 'category="product_bug"' in body


def test_metrics_are_noop_until_configured() -> None:
    metrics = get_metrics()
    assert isinstance(metrics, NoOpMetrics)
    # The no-op sink must accept every call without a registry or provider.
    metrics.record_execution_outcome(outcome="failed", category="unknown", duration_seconds=1.0)
    metrics.record_queue_depth(0)


def test_metrics_disabled_renders_nothing() -> None:
    settings = make_settings(metrics_enabled=False)
    state = configure_observability(settings)
    assert state.metrics_enabled is False
    assert state.render_metrics() == b""


def test_observability_disabled_disables_metrics_locally() -> None:
    settings = make_settings(observability_enabled=False)
    state = configure_observability(settings)
    assert state.enabled is False
    assert state.metrics_enabled is False
    assert state.render_metrics() == b""


def test_ensure_observability_is_idempotent() -> None:
    settings = make_settings()
    first = ensure_observability(settings)
    second = ensure_observability(settings)
    assert first is second
    assert isinstance(first.metrics, PrometheusMetrics)


def test_metrics_labels_are_bounded() -> None:
    noisy = "x" * 500
    assert _label(noisy) == "x" * 64
    assert _label("   ") == "unknown"
    assert _label("bad value!") == "bad_value_"


def test_trace_context_round_trips() -> None:
    settings = make_settings()
    configure_observability(settings)
    tracer = get_tracer()

    with tracer.start_as_current_span("root") as span:
        trace_id = span.get_span_context().trace_id
        carrier: dict[str, str] = {}
        inject_trace_context(carrier)

    assert "traceparent" in carrier
    extracted = extract_trace_context(carrier)
    extracted_span = trace.get_current_span(extracted)
    assert extracted_span.get_span_context().trace_id == trace_id


def test_current_trace_context_is_empty_without_span() -> None:
    configure_observability(make_settings())
    assert current_trace_context() == {}


async def test_worker_job_span_continues_the_queue_trace() -> None:
    exporter = InMemorySpanExporter()
    settings = make_settings()
    configure_observability(settings, span_exporter=exporter)

    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    tracer = get_tracer()
    with tracer.start_as_current_span("ingest.request") as parent:
        parent_trace_id = parent.get_span_context().trace_id
        parent_span_id = parent.get_span_context().span_id
        carrier = current_trace_context()
        result = await store.create_execution(
            event=FailureEvent.model_validate(valid_event_payload()),
            correlation_id="trace-test",
            actor_id="ci-webhook",
            job_stage=JobStage.VALIDATE_EVENT,
            max_attempts=3,
        )
        queue.enqueue(result.execution.id, JobStage.VALIDATE_EVENT, payload=carrier)

    worker = make_worker(store, queue, settings)
    await worker.run_once()

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert "worker.job.validate_event" in spans
    job_span = spans["worker.job.validate_event"]
    assert job_span.context.trace_id == parent_trace_id
    assert job_span.parent is not None
    assert job_span.parent.span_id == parent_span_id
    assert job_span.attributes is not None
    assert job_span.attributes["app.job.stage"] == "validate_event"


async def test_worker_records_queue_depth_when_configured() -> None:
    registry = CollectorRegistry(auto_describe=True)
    settings = make_settings()
    configure_observability(settings, registry=registry)

    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    await prepare(store, queue)

    worker = make_worker(store, queue, settings)
    await worker.run_once()

    metrics = get_metrics()
    assert isinstance(metrics, PrometheusMetrics)
    body = metrics.render().decode("utf-8")
    assert "queue_depth" in body


def test_settings_require_endpoint_for_otlp() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="OTEL_EXPORTER_OTLP_ENDPOINT"):
        Settings(_env_file=None, otel_traces_exporter="otlp")


def test_production_requires_otlp_exporter() -> None:
    from pydantic import ValidationError

    from tests.unit.test_settings import production_settings

    with pytest.raises(ValidationError, match="OTEL_TRACES_EXPORTER"):
        production_settings(otel_traces_exporter="none")


def test_otlp_requires_https_outside_local_and_test() -> None:
    from pydantic import ValidationError

    from tests.unit.test_settings import production_settings

    with pytest.raises(ValidationError, match="https"):
        production_settings(otel_exporter_otlp_endpoint="http://otel-collector:4318")


@pytest.mark.parametrize(
    "endpoint",
    [
        "ftp://collector:4318",
        "https://user:pass@collector:4318",
        "https://collector:4318?token=secret",
        "https://collector:4318#fragment",
        "not-a-url",
    ],
)
def test_otlp_endpoint_rejects_unsafe_values(endpoint: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="OTEL_EXPORTER_OTLP_ENDPOINT"):
        Settings(_env_file=None, otel_exporter_otlp_endpoint=endpoint)


def test_production_disables_observability_is_rejected() -> None:
    from pydantic import ValidationError

    from tests.unit.test_settings import production_settings

    with pytest.raises(ValidationError, match="OBSERVABILITY_ENABLED"):
        production_settings(observability_enabled=False)
    with pytest.raises(ValidationError, match="METRICS_ENABLED"):
        production_settings(metrics_enabled=False)


def test_local_allows_http_otlp_endpoint() -> None:
    settings = Settings(
        _env_file=None,
        app_env=AppEnvironment.LOCAL,
        otel_traces_exporter="otlp",
        otel_exporter_otlp_endpoint="http://localhost:4318/",
    )
    assert settings.otel_exporter_otlp_endpoint == "http://localhost:4318"
