# ADR 0010 — OpenTelemetry tracing and bounded Prometheus metrics

- **Status:** Accepted
- **Date:** 2026-12-11
- **Context:** Phase 8 needs end-to-end visibility from CI ingestion through the
  durable queue, worker, LLM gateway, MCP calls, sandbox, validation, pull
  request and human decision. The service handles regulated data, so telemetry
  must not become a second copy of evidence, prompts or identifiers. A
  high-cardinality label or an unbounded attribute can also take down the
  metrics backend. Observability must fail open for the workflow (a backend
  outage never blocks a job) while configuration fails closed at startup.
- **Decision:**
  1. **Use the OpenTelemetry API/SDK for traces** with a process-local
     `TracerProvider`. The provider is owned by `observability/tracing.py` rather
     than the one-shot global registry so the API, worker and test suite can
     configure and reset deterministically.
  2. **Propagate W3C trace context through the durable queue.** Ingestion writes
     `traceparent` into the first job payload and each scheduled follow-up job
     carries the current context. The worker extracts it as the parent of the
     `worker.job.{stage}` span, so one trace spans HTTP, queue and worker even
     after a restart.
  3. **Instrument boundaries, not domain code.** Spans exist at HTTP, worker job,
     LLM attempt, MCP tool attempt, sandbox operation, validation suite, pull
     request publication and their variants. The domain layer stays pure and
     free of telemetry.
  4. **Use a Prometheus pull exporter via the OTel SDK** with a dedicated
     `CollectorRegistry`. The API serves `/metrics`; the worker can start a
     dedicated read-only listener (`WORKER_METRICS_ENABLED`) because it has no
     HTTP server. No network exporter is enabled by default.
  5. **Publish exactly the spec metric names** (`agent_executions_total`,
     `patch_validation_total`, `llm_cost_total`, …) and derive any convenience
     metric from the same facade. Instruments are created without the `_total`
     suffix; the exporter adds it.
  6. **Bound every label.** Labels are enumerations (`outcome`, `category`,
     `gate`, `result`, `provider`, `model`, `server`, `tool`, `status`,
     `stage`, `error_type`, `kind`, `method`, `route`). Free-form values are
     sanitised and truncated to 64 characters. UUID path segments are normalised
     to `{id}`; span and metric route labels use the matched FastAPI route
     template. Execution IDs, commit SHAs, test names, repository names and
     customer identifiers never appear as metric labels.
  7. **Identifiers live in traces or structured logs.** The HTTP server span
     records `execution.id` only where a route already identified the execution,
     and logs carry bounded identifiers under existing access controls.
  8. **Fail open at runtime, fail closed at startup.** Instrumentation swallows
     exporter errors and metrics fall back to a no-op sink. Startup rejects
     `OTEL_TRACES_EXPORTER=otlp` without an endpoint, a non-`https` endpoint
     outside local/test, disabled observability in production, and production
     without OTLP traces.
  9. **Ship dashboards and alerts as reviewed assets.** `deploy/observability/`
     contains Prometheus scrape/rules, an OTLP collector example and a Grafana
     provisioning example covering the nine required views. Thresholds are
     defaults to be agreed with the service owner.
- **Consequences:** A single trace follows a failure from CI to human decision,
  including across queue restarts. Operators can measure throughput, duration,
  provider/tool health, cost, validation outcomes and safety events without
  exposing evidence. Metrics stay bounded and cheap. The cost is a small amount
  of per-boundary instrumentation and two processes to scrape (API and worker).
  OTel log export and an OTLP metric exporter are deferred; logs stay structured
  JSON on stdout for the platform collector.
- **Alternatives rejected:** Global one-shot `set_tracer_provider` (unresetable
  in tests, warns on reconfiguration); a vendor SDK at call sites (lock-in and
  scattered policy); high-cardinality labels such as execution ID or test name
  (backend overload and data exposure); pushing traces and metrics by default
  (unexpected egress); authenticated `/metrics` served through the public ingress
  (adds a credential distribution problem without improving the network
  boundary); letting telemetry failures fail workflow jobs (availability risk for
  no safety gain).

## Alternatives considered for metrics transport

- **OTLP push only:** simpler in Kubernetes, but needs a collector on every
  environment and does not give the local `docker compose` stack a zero-dependency
  scrape path. The current pull exporter covers local and pilot deployments; an
  OTLP metric exporter can be added behind the same `MetricsSink` later.
- **Log-derived metrics:** loses histogram fidelity and couples alerting to log
  ingestion.
