# Observability — traces, metrics, dashboards and alerts

This document covers the Phase 8 observability slice: OpenTelemetry trace
propagation, bounded Prometheus metrics, the operational dashboards and the alert
rules that ship with the agent. It is written for the platform and security teams
that operate the service.

Observability is **operational metadata only**. It must never receive prompts,
evidence text, diffs, credentials, customer identifiers, test names, commit SHAs
or execution IDs. Identifiers belong in traces (sampled, access controlled) or in
structured logs, never in metric labels.

## 1. Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `OBSERVABILITY_ENABLED` | `true` | Master switch for tracing and metrics. Required `true` outside local/test. |
| `METRICS_ENABLED` | `true` | Enables the meter provider and `/metrics`. Required `true` outside local/test. |
| `OTEL_SERVICE_NAMESPACE` | `test-resolution` | OTel resource namespace. |
| `OTEL_TRACES_EXPORTER` | `none` | `none` or `otlp`. Production requires `otlp` so traces are not silently dropped. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | *(empty)* | OTLP/HTTP endpoint. Required for `otlp`, and must be `https` outside local/test. |
| `OTEL_TRACES_SAMPLE_RATIO` | `0.1` | Parent-based trace-id ratio for the root span. |
| `WORKER_METRICS_ENABLED` | `false` | Serve a Prometheus scrape listener from the worker process. |
| `WORKER_METRICS_HOST` | `127.0.0.1` | Worker listener address. Use `0.0.0.0` in a container behind a network policy. |
| `WORKER_METRICS_PORT` | `9101` | Worker listener port. |

Fail-closed rules enforced by `Settings` at startup:

- `OTEL_TRACES_EXPORTER=otlp` without an endpoint is rejected.
- An OTLP endpoint that is not `http(s)`, carries credentials, a query or a
  fragment is rejected.
- The endpoint must use `https` outside local/test.
- Production requires `OBSERVABILITY_ENABLED=true`, `METRICS_ENABLED=true` and
  `OTEL_TRACES_EXPORTER=otlp`.
- `WORKER_METRICS_ENABLED=true` requires observability and metrics to be enabled
  and a non-blank host.

The API serves `GET /metrics` on its normal HTTP port. The worker has no HTTP
server, so when `WORKER_METRICS_ENABLED=true` it opens a dedicated read-only
listener. Both endpoints must be reachable only from the observability network.
`/metrics` is not part of the public API, is hidden from the OpenAPI schema and
is not part of the authentication surface; restrict it with a network policy or
an mTLS proxy. `queue_depth` is reported by the worker listener, which owns the
consumer side of the queue; the API never queries the database from a scrape.

Trace context is propagated through the durable queue: the ingestion service
writes the current W3C `traceparent` into the first job payload, and the worker
extracts it before each job span. Every scheduled follow-up job carries the
current context as well, so ingestion, evidence, classification, investigation,
patching, validation, pull request and human decision form one trace.

## 2. Metric catalogue

Instruments are named without a `_total` suffix and the Prometheus exporter adds
it. All labels are low-cardinality enumerations; free-form values are bounded to
64 characters.

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `agent_executions_total` | counter | `outcome`, `category` | Executions reaching a terminal state. |
| `agent_execution_duration_seconds` | histogram | `outcome`, `category` | Ingestion to terminal state. |
| `failure_classification_total` | counter | `category`, `routing` | Classification result and routing decision. |
| `root_cause_human_confirmed_total` | counter | `category` | Approved resolutions by root-cause category. |
| `verified_resolution_total` | counter | — | Executions whose mandatory suites all passed. |
| `patch_validation_total` | counter | `gate`, `result`, `mandatory` | Deterministic suite outcomes. |
| `agent_pr_acceptance_total` | counter | `decision` | Human decisions on agent pull requests. |
| `agent_regression_incidents_total` | counter | `gate` | Regression gate did not pass. |
| `agent_pull_requests_total` | counter | `result` | Pull requests created or reused. |
| `mcp_tool_calls_total` | counter | `server`, `tool`, `status` | MCP tool invocations. |
| `mcp_tool_duration_seconds` | histogram | `server`, `tool`, `status` | Tool latency. |
| `llm_requests_total` | counter | `provider`, `model`, `status` | Gateway provider attempts. |
| `llm_request_duration_seconds` | histogram | `provider`, `model`, `status` | Provider latency. |
| `llm_tokens_total` | counter | `provider`, `model`, `kind` | Prompt and completion tokens. |
| `llm_cost_total` | counter | `provider`, `model` | Estimated spend in US dollars. |
| `queue_depth` | gauge | — | Pending or leased durable jobs. |
| `worker_failures_total` | counter | `stage`, `error_type` | Job failures by stage and exception class. |
| `policy_denials_total` | counter | `decision`, `reason_code` | Patch and tool policy denials. |
| `evidence_redaction_failures_total` | counter | `kind` | Evidence skipped because redaction failed. |
| `sandbox_operations_total` | counter | `operation`, `status` | Sandbox create/apply/cleanup outcomes. |
| `http_requests_total` | counter | `method`, `route`, `status` | API requests by route template. |
| `http_request_duration_seconds` | histogram | `method`, `route`, `status` | API latency by route template. |

`route` is the matched FastAPI route template (`/api/v1/executions/{id}/...`),
never the raw path. Unmatched requests use `route="unmatched"` so an
attacker-controlled path cannot inflate label cardinality. UUID path segments
are normalised before a span or metric is created.

## 3. Trace spans

Spans use the OTel GenAI and messaging conventions where they exist and
`app.*` attributes for the rest:

| Span | Attributes |
| --- | --- |
| `HTTP {method} {route}` | `http.request.method`, `url.path`, `http.response.status_code`, `app.correlation_id` |
| `worker.job.{stage}` | `messaging.system`, `messaging.operation`, `app.job.stage`, `app.job.attempt`, `app.job.max_attempts`, `execution.id` |
| `llm.complete` | `llm.provider`, `llm.model`, `llm.attempt` |
| `mcp.call_tool` | `mcp.server`, `mcp.tool`, `mcp.attempt` |
| `sandbox.create` / `sandbox.apply` / `sandbox.cleanup` | `sandbox.repository`, `sandbox.base_commit`, `sandbox.files` |
| `validation.suite` | `validation.suite`, `validation.gate`, `validation.mandatory`, `validation.attempt` |
| `pull_request.publish` | `pull_request.provider`, `pull_request.base_branch` |

Health and `/metrics` probes are not traced. Expected domain outcomes (a failed
validation, a policy denial, a provider outage) are recorded as span events or
metric increments; only unexpected exceptions set the span status to `ERROR`.

## 4. Dashboards

Provisioned dashboards live in `deploy/observability/grafana-dashboard.json`.
They cover the nine required views:

1. **Execution health** — terminal outcomes, duration percentiles, throughput.
2. **Queue and workers** — `queue_depth`, worker failures, job age.
3. **LLM** — request rate by status, latency, tokens and cost per model.
4. **MCP** — call rate, error rate and latency per server/tool.
5. **Classification** — category distribution and routing split.
6. **Validation** — pass/fail by gate and mandatory flag.
7. **Human review and PRs** — decisions, acceptance rate, PR reuse.
8. **Policy and security** — denials by decision and reason, sandbox failures.
9. **Redaction and artifacts** — redaction failures by artifact kind.

## 5. Alerts

The alert rules live in `deploy/observability/alerts.yml`. Thresholds are
defaults; agree final values with the service owner before rollout.

| Alert | Expression | For |
| --- | --- | --- |
| `QueueBacklogHigh` | `queue_depth > 100` | 10m |
| `QueueBacklogCritical` | `queue_depth > 500` | 10m |
| `WorkerCrashRateHigh` | `rate(worker_failures_total[15m]) > 0.2` | 15m |
| `LlmFailureRateHigh` | `sum(rate(llm_requests_total{status!="success"}[10m])) / sum(rate(llm_requests_total[10m])) > 0.25` | 10m |
| `McpFailureRateHigh` | `sum(rate(mcp_tool_calls_total{status!="success"}[10m])) / sum(rate(mcp_tool_calls_total[10m])) > 0.25` | 10m |
| `UnexpectedToolDenial` | `increase(policy_denials_total{decision="tool_denied"}[10m]) > 0` | 5m |
| `RedactionFailureDetected` | `increase(evidence_redaction_failures_total[10m]) > 0` | 5m |
| `SandboxIsolationFailure` | `increase(sandbox_operations_total{status="failed"}[10m]) > 0` | 5m |
| `PolicyDenialSpike` | `increase(policy_denials_total[10m]) > 5` | 10m |
| `LlmCostSpike` | `sum(increase(llm_cost_total[1h])) > 50` | 15m |
| `ExecutionStalled` | `sum(rate(agent_executions_total[30m])) == 0 and on() queue_depth > 0` | 30m |

Alerts for "unexpected write operations", "audit pipeline failure", "secret
leakage detection" and "agent changes touching protected paths" are sourced from
audit logs and the SIEM, not from Prometheus metrics, because they are discrete
security events. `policy_denials_total{decision="requires_security_review"}` and
`policy_denials_total{decision="denied"}` are the metric companions and should be
joined to the `policy.*` audit actions.

## 6. Operations

- Scrape interval: 30s. Keep the scrape network private.
- Traces: sampling is parent-based. Set `OTEL_TRACES_SAMPLE_RATIO` per
  environment; production must export OTLP.
- Retention: follow the organization's observability retention policy. This
  service does not store metrics or traces locally.
- Cardinality guard: do not add labels at call sites. New labels require review.
  If a new dimension is needed, prefer a span attribute.
- Outage behavior: a metrics or tracing backend outage must never fail a
  workflow. Metrics use a no-op sink until configured and instrumentation
  swallows exporter errors; tracing spans are dropped when no processor is
  configured.

## 7. What is intentionally deferred

- OTel log export (logs remain structured JSON on stdout for the platform
  collector).
- An OTLP **metrics** exporter. The worker listener is pull-based; a push
  exporter can be added later behind the same facade.
- Dashboards as code in the organization's Grafana/Thanos stack; the JSON here is
  a provisioning example, not a production-managed dashboard.
- Golden evaluation, load/soak tests, threat model, backup/restore and DR
  runbooks are separate Phase 8 deliverables.
