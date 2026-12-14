# Observability deployment assets

Example, review-ready configuration for the Phase 8 observability slice. These
files are **not** production-approved by themselves: platform and security teams
must review endpoints, retention, authentication, network policy and access
controls before they are applied.

| File | Purpose |
| --- | --- |
| `prometheus.yml` | Scrape configuration for the API (`app:8000`) and worker (`worker:9101`). |
| `alerts.yml` | Alert rules for backlog, worker failures, dependency failures, cost, redaction, sandbox and policy denials. |
| `otel-collector.yaml` | Minimal OTLP/HTTP collector that prints spans locally. Replace the exporter with the approved backend. |
| `grafana-dashboard.json` | Provisioning example covering the nine required dashboards. |

## Wiring

1. Set `METRICS_ENABLED=true` on the API and scrape `/metrics`.
2. Set `WORKER_METRICS_ENABLED=true` on the worker and scrape `:9101/metrics`.
3. Set `OTEL_TRACES_EXPORTER=otlp` and `OTEL_EXPORTER_OTLP_ENDPOINT` to the
   collector. Outside local/test the endpoint must be `https`.
4. Keep both metric endpoints off the public network. A NetworkPolicy that
   allows only the Prometheus namespace is the minimum control.
5. Load `alerts.yml` into Prometheus and adjust thresholds with the service
   owner.

## Security notes

- Metric labels never include execution IDs, test names, commit SHAs or
  customer identifiers.
- `/metrics` is unauthenticated by design so a standard scraper can read it; the
  network boundary is the access control. Do not expose it through the ingress.
- The OTLP collector must use TLS and an approved egress path in staging and
  production. The local `debug` exporter is for local use only.
- Alert delivery should go to the on-call route and the security channel for
  `RedactionFailureDetected` and `SandboxIsolationFailure`.
