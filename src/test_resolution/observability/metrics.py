"""Bounded OpenTelemetry metrics with a Prometheus scrape endpoint.

Metric labels are deliberately low-cardinality: outcomes, categories, gates,
statuses, provider/model names and registered tool names. Execution IDs, commit
SHAs, test names and repository names are never used as metric labels; put those
identifiers in spans or structured logs instead.

Instruments are defined without a ``_total`` suffix because the Prometheus
exporter appends it to counters automatically.
"""

from __future__ import annotations

import re
from typing import Protocol

from opentelemetry.metrics import Meter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader
from opentelemetry.sdk.resources import Resource
from prometheus_client import CollectorRegistry, generate_latest

_LABEL_CLEANUP = re.compile(r"[^A-Za-z0-9_.:/{}-]+")
_MAX_LABEL_CHARS = 64


def _label(value: object, *, default: str = "unknown") -> str:
    """Return a bounded, printable label value.

    Prometheus label *values* may contain arbitrary text, but bounding and
    normalising them here prevents accidental high-cardinality explosions from
    free-form input such as exception messages.
    """

    text = str(value).strip()
    if not text:
        return default
    cleaned = _LABEL_CLEANUP.sub("_", text)[:_MAX_LABEL_CHARS]
    return cleaned or default


def _seconds(value: float) -> float:
    return max(float(value), 0.0)


class MetricsSink(Protocol):
    """The application-facing metrics surface."""

    def record_execution_outcome(
        self, *, outcome: str, category: str, duration_seconds: float
    ) -> None: ...

    def record_failure_classification(self, *, category: str, auto_investigate: bool) -> None: ...

    def record_root_cause_confirmed(self, *, category: str) -> None: ...

    def record_verified_resolution(self) -> None: ...

    def record_validation(
        self, *, gate: str, result: str, mandatory: bool, duration_seconds: float = 0.0
    ) -> None: ...

    def record_regression_incident(self, *, gate: str) -> None: ...

    def record_pull_request(self, *, created: bool) -> None: ...

    def record_pr_acceptance(self, *, decision: str) -> None: ...

    def record_mcp_call(
        self, *, server: str, tool: str, status: str, duration_seconds: float
    ) -> None: ...

    def record_llm_request(
        self, *, provider: str, model: str, status: str, duration_seconds: float
    ) -> None: ...

    def record_llm_tokens(
        self, *, provider: str, model: str, prompt_tokens: int, completion_tokens: int
    ) -> None: ...

    def record_llm_cost(self, *, provider: str, model: str, cost_usd: float) -> None: ...

    def record_queue_depth(self, depth: int) -> None: ...

    def record_worker_failure(self, *, stage: str, error_type: str) -> None: ...

    def record_policy_denial(self, *, decision: str, reason_code: str) -> None: ...

    def record_redaction_failure(self, *, kind: str) -> None: ...

    def record_sandbox_operation(self, *, operation: str, status: str) -> None: ...

    def record_http_request(
        self, *, method: str, route: str, status_code: int, duration_seconds: float
    ) -> None: ...


class NoOpMetrics:
    """Metrics sink used before configuration and in tests that do not care."""

    def record_execution_outcome(
        self, *, outcome: str, category: str, duration_seconds: float
    ) -> None:
        del outcome, category, duration_seconds

    def record_failure_classification(self, *, category: str, auto_investigate: bool) -> None:
        del category, auto_investigate

    def record_root_cause_confirmed(self, *, category: str) -> None:
        del category

    def record_verified_resolution(self) -> None:
        return None

    def record_validation(
        self, *, gate: str, result: str, mandatory: bool, duration_seconds: float = 0.0
    ) -> None:
        del gate, result, mandatory, duration_seconds

    def record_regression_incident(self, *, gate: str) -> None:
        del gate

    def record_pull_request(self, *, created: bool) -> None:
        del created

    def record_pr_acceptance(self, *, decision: str) -> None:
        del decision

    def record_mcp_call(
        self, *, server: str, tool: str, status: str, duration_seconds: float
    ) -> None:
        del server, tool, status, duration_seconds

    def record_llm_request(
        self, *, provider: str, model: str, status: str, duration_seconds: float
    ) -> None:
        del provider, model, status, duration_seconds

    def record_llm_tokens(
        self, *, provider: str, model: str, prompt_tokens: int, completion_tokens: int
    ) -> None:
        del provider, model, prompt_tokens, completion_tokens

    def record_llm_cost(self, *, provider: str, model: str, cost_usd: float) -> None:
        del provider, model, cost_usd

    def record_queue_depth(self, depth: int) -> None:
        del depth

    def record_worker_failure(self, *, stage: str, error_type: str) -> None:
        del stage, error_type

    def record_policy_denial(self, *, decision: str, reason_code: str) -> None:
        del decision, reason_code

    def record_redaction_failure(self, *, kind: str) -> None:
        del kind

    def record_sandbox_operation(self, *, operation: str, status: str) -> None:
        del operation, status

    def record_http_request(
        self, *, method: str, route: str, status_code: int, duration_seconds: float
    ) -> None:
        del method, route, status_code, duration_seconds


class PrometheusMetrics(NoOpMetrics):
    """A ``MetricsSink`` backed by OpenTelemetry and a Prometheus registry."""

    def __init__(self, *, meter: Meter, registry: CollectorRegistry) -> None:
        self._registry = registry
        self._executions = meter.create_counter(
            "agent_executions",
            unit="{execution}",
            description="Terminal agent executions by outcome and failure category.",
        )
        self._execution_duration = meter.create_histogram(
            "agent_execution_duration_seconds",
            unit="s",
            description="Wall-clock duration from ingestion to a terminal outcome.",
        )
        self._classifications = meter.create_counter(
            "failure_classification",
            unit="{execution}",
            description="Failure classifications by category and routing decision.",
        )
        self._confirmed = meter.create_counter(
            "root_cause_human_confirmed",
            unit="{execution}",
            description="Human-approved resolutions, grouped by root-cause category.",
        )
        self._verified = meter.create_counter(
            "verified_resolution",
            unit="{execution}",
            description="Executions whose mandatory validation suites all passed.",
        )
        self._validation = meter.create_counter(
            "patch_validation",
            unit="{suite}",
            description="Deterministic validation suite results.",
        )
        self._pr_acceptance = meter.create_counter(
            "agent_pr_acceptance",
            unit="{decision}",
            description="Human decisions recorded for agent-created pull requests.",
        )
        self._regression = meter.create_counter(
            "agent_regression_incidents",
            unit="{incident}",
            description="Validation runs where the regression gate did not pass.",
        )
        self._pr_created = meter.create_counter(
            "agent_pull_requests",
            unit="{pull_request}",
            description="Pull requests created or reused by the agent.",
        )
        self._mcp_calls = meter.create_counter(
            "mcp_tool_calls",
            unit="{call}",
            description="MCP tool invocations by server, tool and status.",
        )
        self._mcp_duration = meter.create_histogram(
            "mcp_tool_duration_seconds",
            unit="s",
            description="MCP tool invocation duration.",
        )
        self._llm_requests = meter.create_counter(
            "llm_requests",
            unit="{request}",
            description="LLM provider requests by provider, model and status.",
        )
        self._llm_duration = meter.create_histogram(
            "llm_request_duration_seconds",
            unit="s",
            description="LLM provider request duration.",
        )
        self._llm_tokens = meter.create_counter(
            "llm_tokens",
            unit="{token}",
            description="LLM tokens consumed, split by prompt and completion.",
        )
        self._llm_cost = meter.create_counter(
            "llm_cost",
            description="Estimated LLM cost in US dollars.",
        )
        self._queue_depth = meter.create_gauge(
            "queue_depth",
            unit="{job}",
            description="Durable jobs currently pending or leased.",
        )
        self._worker_failures = meter.create_counter(
            "worker_failures",
            unit="{failure}",
            description="Durable worker failures by stage and error type.",
        )
        self._policy_denials = meter.create_counter(
            "policy_denials",
            unit="{denial}",
            description="Deterministic policy denials by decision and reason.",
        )
        self._redaction_failures = meter.create_counter(
            "evidence_redaction_failures",
            unit="{failure}",
            description="Evidence redaction failures by artifact kind.",
        )
        self._sandbox_operations = meter.create_counter(
            "sandbox_operations",
            unit="{operation}",
            description="Disposable sandbox operations by status.",
        )
        self._http_requests = meter.create_counter(
            "http_requests",
            unit="{request}",
            description="HTTP requests by method, route and status.",
        )
        self._http_duration = meter.create_histogram(
            "http_request_duration_seconds",
            unit="s",
            description="HTTP request duration.",
        )

    def render(self) -> bytes:
        return generate_latest(self._registry)

    def record_execution_outcome(
        self, *, outcome: str, category: str, duration_seconds: float
    ) -> None:
        attributes = {"outcome": _label(outcome), "category": _label(category)}
        self._executions.add(1, attributes=attributes)
        self._execution_duration.record(_seconds(duration_seconds), attributes=attributes)

    def record_failure_classification(self, *, category: str, auto_investigate: bool) -> None:
        self._classifications.add(
            1,
            attributes={
                "category": _label(category),
                "routing": "auto_investigate" if auto_investigate else "human_review",
            },
        )

    def record_root_cause_confirmed(self, *, category: str) -> None:
        self._confirmed.add(1, attributes={"category": _label(category)})

    def record_verified_resolution(self) -> None:
        self._verified.add(1)

    def record_validation(
        self, *, gate: str, result: str, mandatory: bool, duration_seconds: float = 0.0
    ) -> None:
        del duration_seconds
        self._validation.add(
            1,
            attributes={
                "gate": _label(gate),
                "result": _label(result),
                "mandatory": "yes" if mandatory else "no",
            },
        )

    def record_regression_incident(self, *, gate: str) -> None:
        self._regression.add(1, attributes={"gate": _label(gate)})

    def record_pull_request(self, *, created: bool) -> None:
        self._pr_created.add(1, attributes={"result": "created" if created else "reused"})

    def record_pr_acceptance(self, *, decision: str) -> None:
        self._pr_acceptance.add(1, attributes={"decision": _label(decision)})

    def record_mcp_call(
        self, *, server: str, tool: str, status: str, duration_seconds: float
    ) -> None:
        attributes = {
            "server": _label(server),
            "tool": _label(tool),
            "status": _label(status),
        }
        self._mcp_calls.add(1, attributes=attributes)
        self._mcp_duration.record(_seconds(duration_seconds), attributes=attributes)

    def record_llm_request(
        self, *, provider: str, model: str, status: str, duration_seconds: float
    ) -> None:
        attributes = {
            "provider": _label(provider),
            "model": _label(model),
            "status": _label(status),
        }
        self._llm_requests.add(1, attributes=attributes)
        self._llm_duration.record(_seconds(duration_seconds), attributes=attributes)

    def record_llm_tokens(
        self, *, provider: str, model: str, prompt_tokens: int, completion_tokens: int
    ) -> None:
        base = {"provider": _label(provider), "model": _label(model)}
        self._llm_tokens.add(max(prompt_tokens, 0), attributes={**base, "kind": "prompt"})
        self._llm_tokens.add(max(completion_tokens, 0), attributes={**base, "kind": "completion"})

    def record_llm_cost(self, *, provider: str, model: str, cost_usd: float) -> None:
        self._llm_cost.add(
            max(cost_usd, 0.0),
            attributes={"provider": _label(provider), "model": _label(model)},
        )

    def record_queue_depth(self, depth: int) -> None:
        self._queue_depth.set(max(depth, 0))

    def record_worker_failure(self, *, stage: str, error_type: str) -> None:
        self._worker_failures.add(
            1,
            attributes={"stage": _label(stage), "error_type": _label(error_type)},
        )

    def record_policy_denial(self, *, decision: str, reason_code: str) -> None:
        self._policy_denials.add(
            1,
            attributes={
                "decision": _label(decision),
                "reason_code": _label(reason_code),
            },
        )

    def record_redaction_failure(self, *, kind: str) -> None:
        self._redaction_failures.add(1, attributes={"kind": _label(kind)})

    def record_sandbox_operation(self, *, operation: str, status: str) -> None:
        self._sandbox_operations.add(
            1,
            attributes={"operation": _label(operation), "status": _label(status)},
        )

    def record_http_request(
        self, *, method: str, route: str, status_code: int, duration_seconds: float
    ) -> None:
        attributes = {
            "method": _label(method),
            "route": _label(route),
            "status": _label(status_code),
        }
        self._http_requests.add(1, attributes=attributes)
        self._http_duration.record(_seconds(duration_seconds), attributes=attributes)


_metrics: MetricsSink = NoOpMetrics()
_registry: CollectorRegistry | None = None


def get_metrics() -> MetricsSink:
    """Return the process metrics sink (no-op until configured)."""

    return _metrics


def build_metrics(
    *,
    service_name: str,
    service_namespace: str,
    environment: str,
    registry: CollectorRegistry | None = None,
) -> tuple[PrometheusMetrics, MeterProvider, CollectorRegistry]:
    """Create a meter provider and Prometheus registry.

    A fresh registry is used by default so repeated configuration in tests never
    collides with an already-registered collector.
    """

    resolved_registry = registry or CollectorRegistry(auto_describe=True)
    resource = Resource.create(
        {
            "service.name": service_name,
            "service.namespace": service_namespace,
            "deployment.environment.name": environment,
        }
    )
    reader: MetricReader = _prometheus_reader(resolved_registry)
    provider = MeterProvider(resource=resource, metric_readers=[reader])
    meter = provider.get_meter("test_resolution")
    return PrometheusMetrics(meter=meter, registry=resolved_registry), provider, resolved_registry


def _prometheus_reader(registry: CollectorRegistry) -> MetricReader:
    from opentelemetry.exporter.prometheus import PrometheusMetricReader

    return PrometheusMetricReader(registry=registry)


def set_metrics(metrics: MetricsSink, registry: CollectorRegistry | None) -> None:
    global _metrics, _registry
    _metrics = metrics
    _registry = registry


def metrics_registry() -> CollectorRegistry | None:
    return _registry


def reset_metrics() -> None:
    global _metrics, _registry
    _metrics = NoOpMetrics()
    _registry = None
