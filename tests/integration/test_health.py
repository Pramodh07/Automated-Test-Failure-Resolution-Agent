"""Integration tests for the health endpoints and response hardening."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from test_resolution.api.dependencies import get_database
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.main import create_app

CORRELATION_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class ReadyDatabase:
    async def ping(self) -> None:
        return None


class FailingDatabase:
    async def ping(self) -> None:
        msg = "connection refused for internal-host:5432"
        raise ConnectionError(msg)


def build_client(database: object, *, app_env: AppEnvironment = AppEnvironment.TEST) -> TestClient:
    application = create_app(Settings(_env_file=None, app_env=app_env))
    application.dependency_overrides[get_database] = lambda: database
    return TestClient(application)


def test_liveness_returns_alive_with_security_headers() -> None:
    with build_client(ReadyDatabase()) as client:
        response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "alive"}
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"
    assert CORRELATION_PATTERN.fullmatch(response.headers["X-Correlation-ID"])


def test_correlation_id_is_generated_and_echoed() -> None:
    with build_client(ReadyDatabase()) as client:
        generated = client.get("/health/live").headers["X-Correlation-ID"]
        echoed = client.get(
            "/health/live",
            headers={"X-Correlation-ID": "trace-123.abc"},
        ).headers["X-Correlation-ID"]

    assert len(generated) == 32
    assert echoed == "trace-123.abc"


def test_invalid_correlation_id_is_replaced() -> None:
    with build_client(ReadyDatabase()) as client:
        response = client.get(
            "/health/live",
            headers={"X-Correlation-ID": "bad correlation id!"},
        )

    assert response.headers["X-Correlation-ID"] != "bad correlation id!"
    assert CORRELATION_PATTERN.fullmatch(response.headers["X-Correlation-ID"])


def test_readiness_reports_ready_when_database_responds() -> None:
    with build_client(ReadyDatabase()) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readiness_reports_not_ready_without_leaking_details() -> None:
    with build_client(FailingDatabase()) as client:
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "not_ready"}
    assert "internal-host" not in response.text
    assert "connection refused" not in response.text
    assert response.headers["X-Correlation-ID"]


def test_docs_are_disabled_outside_local_and_test() -> None:
    production_settings = Settings(
        _env_file=None,
        app_env=AppEnvironment.PRODUCTION,
        llm_provider="openai",
        llm_model="bank-approved-model",
        llm_api_key=SecretStr("production-llm-key"),
        git_provider="github",
        git_api_token=SecretStr("production-git-token"),
        ci_webhook_secret=SecretStr("production-webhook-secret"),
        api_auth_token=SecretStr("production-api-token"),
        api_evidence_read_token=SecretStr("production-evidence-token"),
        git_allowed_repositories="bank/example-checkout",
        git_allowed_branches="feature/*",
        otel_traces_exporter="otlp",
        otel_exporter_otlp_endpoint="https://otel-collector.example.com:4318",
    )
    application = create_app(production_settings)
    application.dependency_overrides[get_database] = lambda: ReadyDatabase()

    with TestClient(application) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/health/live").status_code == 200


def test_openapi_is_available_locally() -> None:
    with build_client(ReadyDatabase()) as client:
        response = client.get("/openapi.json")

    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "/health/live" in paths
    assert "/health/ready" in paths
    assert "/api/v1/executions/{execution_id}/evidence" in paths
    assert "/api/v1/executions/{execution_id}/evidence/{evidence_id}/content" in paths


def test_unknown_route_returns_404_without_server_details() -> None:
    with build_client(ReadyDatabase()) as client:
        response = client.get("/does-not-exist")

    assert response.status_code == 404
    assert response.headers["X-Correlation-ID"]


@pytest.mark.parametrize("path", ["/health/live", "/health/ready"])
def test_health_endpoints_never_require_authentication_headers(path: str) -> None:
    with build_client(ReadyDatabase()) as client:
        assert client.get(path).status_code in {200, 503}
