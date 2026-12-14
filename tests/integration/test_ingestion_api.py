"""HTTP integration tests for signed ingestion and execution status."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from test_resolution.adapters.database.engine import Database
from test_resolution.application.ingestion import IngestionService
from test_resolution.application.workflow import TransitionService
from test_resolution.composition import Container
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import FailureCategory
from test_resolution.main import create_app
from tests.support.fakes import (
    InMemoryJobQueue,
    InMemoryWorkflowStore,
    signed_headers,
    valid_event_payload,
)
from tests.support.pipeline import build_pipeline

SECRET = "api-test-secret"


def build_app(
    *,
    secret: str = SECRET,
    allowlist: str = "bank/example-checkout",
    branches: str = "feature/*",
    max_webhook_bytes: int = 1_000_000,
    api_auth_token: str = "",
    store: InMemoryWorkflowStore | None = None,
    queue: InMemoryJobQueue | None = None,
) -> tuple[FastAPI, InMemoryWorkflowStore, InMemoryJobQueue]:
    settings = Settings(
        _env_file=None,
        app_env=AppEnvironment.TEST,
        ci_webhook_secret=SecretStr(secret),
        git_allowed_repositories=allowlist,
        git_allowed_branches=branches,
        max_webhook_bytes=max_webhook_bytes,
        api_auth_token=SecretStr(api_auth_token),
        queue_max_attempts=3,
    )
    resolved_store = store or InMemoryWorkflowStore()
    resolved_queue = queue or InMemoryJobQueue()
    pipeline = build_pipeline(resolved_store, settings)
    container = Container(
        settings=settings,
        database=Database(settings.database_url),
        workflow_store=resolved_store,
        job_queue=resolved_queue,
        evidence_store=pipeline.evidence.evidence_store,
        artifact_store=pipeline.evidence.artifact_store,
        artifact_source=pipeline.evidence.artifact_source,
        llm_provider=pipeline.provider,
        llm_gateway=pipeline.gateway,
        ingestion_service=IngestionService(store=resolved_store, settings=settings),
        transition_service=TransitionService(store=resolved_store),
        evidence_service=pipeline.evidence.service,
        classification_service=pipeline.classification,
        tool_registry=pipeline.tool.registry,
        mcp_client=pipeline.tool.client,
        tool_invocation_store=resolved_store,
        tool_service=pipeline.tool.service,
        investigation_service=pipeline.investigation,
        patch_store=pipeline.patch_store,
        sandbox=pipeline.sandbox,
        patch_service=pipeline.patch,
    )
    return create_app(settings, container=container), resolved_store, resolved_queue


def body_of(payload: dict[str, Any] | None = None) -> bytes:
    return json.dumps(payload or valid_event_payload()).encode()


def post_event(
    client: TestClient,
    raw_body: bytes,
    *,
    secret: str = SECRET,
    timestamp: int | None = None,
    content_type: str = "application/json",
) -> Any:
    headers = signed_headers(raw_body, secret, timestamp=timestamp)
    headers["content-type"] = content_type
    return client.post("/api/v1/ci/failures", content=raw_body, headers=headers)


def test_signed_event_is_accepted() -> None:
    app, store, _ = build_app()
    with TestClient(app) as client:
        response = post_event(client, body_of())

    assert response.status_code == 202
    payload = response.json()
    assert payload["duplicate"] is False
    assert payload["status"] == "received"
    assert len(store.executions) == 1


def test_duplicate_event_returns_same_execution() -> None:
    app, store, _ = build_app()
    with TestClient(app) as client:
        first = post_event(client, body_of())
        second = post_event(client, body_of())

    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json()["duplicate"] is True
    assert second.json()["execution_id"] == first.json()["execution_id"]
    assert len(store.executions) == 1


def test_reused_event_id_with_new_content_is_a_conflict() -> None:
    app, _, _ = build_app()
    changed = valid_event_payload()
    changed["failed_tests"][0]["error_summary"] = "different content"

    with TestClient(app) as client:
        first = post_event(client, body_of())
        second = post_event(client, body_of(changed))

    assert first.status_code == 202
    assert second.status_code == 409


def test_missing_signature_headers_are_rejected() -> None:
    app, store, _ = build_app()
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/ci/failures",
            content=body_of(),
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 401
    assert store.executions == {}


def test_bad_signature_is_rejected() -> None:
    app, store, _ = build_app()
    with TestClient(app) as client:
        response = post_event(client, body_of(), secret="wrong-secret")

    assert response.status_code == 401
    assert store.executions == {}


def test_stale_timestamp_is_rejected() -> None:
    app, store, _ = build_app()
    with TestClient(app) as client:
        response = post_event(client, body_of(), timestamp=int(time.time()) - 3_600)

    assert response.status_code == 401
    assert store.executions == {}


def test_unconfigured_secret_fails_closed() -> None:
    app, store, _ = build_app(secret="")
    with TestClient(app) as client:
        response = post_event(client, body_of(), secret="")

    assert response.status_code == 503
    assert store.executions == {}


def test_repository_outside_allowlist_is_forbidden() -> None:
    app, store, _ = build_app(allowlist="bank/other")
    with TestClient(app) as client:
        response = post_event(client, body_of())

    assert response.status_code == 403
    assert store.executions == {}


def test_branch_outside_allowlist_is_forbidden() -> None:
    app, store, _ = build_app(branches="main")
    with TestClient(app) as client:
        response = post_event(client, body_of())

    assert response.status_code == 403
    assert store.executions == {}


def test_invalid_schema_is_rejected() -> None:
    app, store, _ = build_app()
    with TestClient(app) as client:
        response = post_event(client, b'{"event_id":"not-a-uuid"}')

    assert response.status_code == 422
    assert store.executions == {}


def test_non_json_content_type_is_rejected() -> None:
    app, _, _ = build_app()
    with TestClient(app) as client:
        response = post_event(client, body_of(), content_type="text/plain")

    assert response.status_code == 415


def test_oversized_payload_is_rejected() -> None:
    app, store, _ = build_app(max_webhook_bytes=64)
    with TestClient(app) as client:
        response = post_event(client, body_of())

    assert response.status_code == 413
    assert store.executions == {}


def test_status_endpoint_returns_safe_projection() -> None:
    app, _, _ = build_app()
    with TestClient(app) as client:
        accepted = post_event(client, body_of())
        execution_id = accepted.json()["execution_id"]
        response = client.get(f"/api/v1/executions/{execution_id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["execution_id"] == execution_id
    assert payload["repository"] == "bank/example-checkout"
    assert payload["status"] == "received"
    assert payload["human_action_required"] is False
    assert payload["pr_reference"] is None
    assert "payload_json" not in payload


def test_status_endpoint_exposes_classification_metadata() -> None:
    app, store, _ = build_app()
    with TestClient(app) as client:
        accepted = post_event(client, body_of())
        execution_id = UUID(accepted.json()["execution_id"])
        asyncio.run(
            store.set_classification(
                execution_id,
                category=FailureCategory.APPLICATION_BUG,
                confidence=0.9,
            )
        )
        response = client.get(f"/api/v1/executions/{execution_id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["failure_category"] == "application_bug"
    assert payload["confidence"] == 0.9


def test_status_endpoint_hides_unknown_executions() -> None:
    app, _, _ = build_app()
    with TestClient(app) as client:
        response = client.get("/api/v1/executions/00000000-0000-0000-0000-000000000000")

    assert response.status_code == 404


def test_status_endpoint_requires_bearer_token_when_configured() -> None:
    app, _, _ = build_app(api_auth_token="read-token")
    with TestClient(app) as client:
        accepted = post_event(client, body_of())
        execution_id = accepted.json()["execution_id"]

        anonymous = client.get(f"/api/v1/executions/{execution_id}")
        wrong = client.get(
            f"/api/v1/executions/{execution_id}",
            headers={"authorization": "Bearer wrong"},
        )
        authorized = client.get(
            f"/api/v1/executions/{execution_id}",
            headers={"authorization": "Bearer read-token"},
        )

    assert anonymous.status_code == 401
    assert wrong.status_code == 401
    assert authorized.status_code == 200


def test_ingestion_response_carries_correlation_id() -> None:
    app, _, _ = build_app()
    with TestClient(app) as client:
        response = post_event(client, body_of())

    assert response.headers["X-Correlation-ID"]
