"""Integration tests for the Prometheus scrape endpoint."""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from prometheus_client import CONTENT_TYPE_LATEST

from test_resolution.api.dependencies import get_database
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.main import create_app
from test_resolution.observability import get_metrics, reset_observability


class ReadyDatabase:
    async def ping(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    reset_observability()
    yield
    reset_observability()


def build_client(**overrides: object) -> TestClient:
    settings = Settings(
        _env_file=None,
        app_env=AppEnvironment.TEST,
        **overrides,  # type: ignore[arg-type]
    )
    application = create_app(settings)
    application.dependency_overrides[get_database] = lambda: ReadyDatabase()
    return TestClient(application)


def test_metrics_endpoint_exposes_bounded_metrics() -> None:
    with build_client() as client:
        get_metrics().record_execution_outcome(
            outcome="pr_created", category="product_bug", duration_seconds=4.0
        )
        get_metrics().record_validation(gate="unit_tests", result="passed", mandatory=True)
        response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert CONTENT_TYPE_LATEST.split(";")[0] in response.headers["content-type"]
    assert "agent_executions_total" in response.text
    assert "patch_validation_total" in response.text
    assert 'outcome="pr_created"' in response.text


def test_metrics_endpoint_does_not_echo_execution_identifiers() -> None:
    execution_like = "a3f1c2e4-0000-4000-8000-000000000000"
    with build_client() as client:
        get_metrics().record_worker_failure(stage="validate_event", error_type="ValueError")
        response = client.get("/metrics")

    assert execution_like not in response.text
    assert response.status_code == 200


def test_metrics_endpoint_is_hidden_from_the_schema() -> None:
    with build_client() as client:
        schema = client.get("/openapi.json").json()
    assert "/metrics" not in schema["paths"]


def test_metrics_endpoint_is_404_when_disabled() -> None:
    with build_client(metrics_enabled=False) as client:
        response = client.get("/metrics")
    assert response.status_code == 404


def test_metrics_endpoint_is_404_when_observability_is_disabled() -> None:
    with build_client(observability_enabled=False) as client:
        response = client.get("/metrics")
    assert response.status_code == 404


def test_metrics_endpoint_is_not_auth_gated() -> None:
    with build_client() as client:
        assert client.get("/metrics", headers={}).status_code == 200


def test_http_span_returns_the_caller_trace_id() -> None:
    parent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    with build_client(api_auth_token="trace-test-token") as client:
        response = client.get(
            "/api/v1/executions/00000000-0000-4000-8000-000000000000/evidence",
            headers={"traceparent": parent},
        )

    assert response.status_code in {401, 403, 503}
    assert re.fullmatch(r"[0-9a-f]{32}", response.headers["X-Trace-ID"])
    assert response.headers["X-Trace-ID"] == "0af7651916cd43dd8448eb211c80319c"


def test_health_probes_are_not_traced() -> None:
    parent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    with build_client() as client:
        response = client.get("/health/live", headers={"traceparent": parent})
    assert "X-Trace-ID" not in response.headers


def test_route_labels_use_the_route_template_not_the_raw_path() -> None:
    execution_id = "00000000-0000-4000-8000-000000000000"
    with build_client(api_auth_token="trace-test-token") as client:
        client.get(f"/api/v1/executions/{execution_id}/evidence")
        body = client.get("/metrics").text

    assert 'route="/api/v1/executions/{execution_id}/evidence"' in body
    assert execution_id not in body


def test_unmatched_paths_do_not_become_metric_labels() -> None:
    hostile_path = "/attacker-controlled-unbounded-path"
    with build_client() as client:
        assert client.get(hostile_path).status_code == 404
        body = client.get("/metrics").text

    assert 'route="unmatched"' in body
    assert hostile_path not in body
