"""HTTP integration tests for authorized evidence retrieval."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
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
from test_resolution.domain.enums import JobStage, RedactionStatus
from test_resolution.domain.events import FailureEvent
from test_resolution.main import create_app
from tests.support.evidence import EvidenceHarness
from tests.support.fakes import InMemoryJobQueue, InMemoryWorkflowStore, valid_event_payload
from tests.support.pipeline import build_pipeline

TOKEN = "evidence-read-token"
ZIP = b"PK\x03\x04" + b"\x00" * 16


def report_bytes() -> bytes:
    payload = {
        "suites": [
            {
                "title": "root",
                "file": "tests/checkout.spec.ts",
                "specs": [
                    {
                        "title": "checkout succeeds",
                        "file": "tests/checkout.spec.ts",
                        "tests": [
                            {
                                "projectName": "chromium",
                                "results": [
                                    {
                                        "status": "failed",
                                        "error": {
                                            "message": (
                                                "TimeoutError: password=supersecret "
                                                "customer jane.doe@example.com"
                                            )
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
    }
    return json.dumps(payload).encode()


def build_app(
    *,
    api_auth_token: str = "",
    api_evidence_read_token: str = "",
) -> tuple[FastAPI, InMemoryWorkflowStore, EvidenceHarness]:
    settings = Settings(
        _env_file=None,
        app_env=AppEnvironment.TEST,
        ci_webhook_secret=SecretStr("evidence-secret"),
        git_allowed_repositories="bank/example-checkout",
        git_allowed_branches="feature/*",
        api_auth_token=SecretStr(api_auth_token),
        api_evidence_read_token=SecretStr(api_evidence_read_token),
        max_evidence_bytes=10_000,
        max_evidence_bytes_per_execution=20_000,
    )
    store = InMemoryWorkflowStore()
    pipeline = build_pipeline(store, settings)
    evidence = pipeline.evidence
    container = Container(
        settings=settings,
        database=Database(settings.database_url),
        workflow_store=store,
        job_queue=InMemoryJobQueue(),
        evidence_store=evidence.evidence_store,
        artifact_store=evidence.artifact_store,
        artifact_source=evidence.artifact_source,
        llm_provider=pipeline.provider,
        llm_gateway=pipeline.gateway,
        ingestion_service=IngestionService(store=store, settings=settings),
        transition_service=TransitionService(store=store),
        evidence_service=evidence.service,
        classification_service=pipeline.classification,
        tool_registry=pipeline.tool.registry,
        mcp_client=pipeline.tool.client,
        tool_invocation_store=store,
        tool_service=pipeline.tool.service,
        investigation_service=pipeline.investigation,
        patch_store=pipeline.patch_store,
        sandbox=pipeline.sandbox,
        patch_service=pipeline.patch,
    )
    return create_app(settings, container=container), store, evidence


def seed_execution(
    store: InMemoryWorkflowStore,
    evidence: EvidenceHarness,
) -> UUID:
    event = FailureEvent.model_validate(valid_event_payload())
    evidence.artifact_source.add("artifact-7f3c-report", report_bytes())
    evidence.artifact_source.add("artifact-7f3c-trace", ZIP)

    async def seed() -> UUID:
        result = await store.create_execution(
            event=event,
            correlation_id="evidence-correlation",
            actor_id="ci-webhook",
            job_stage=JobStage.VALIDATE_EVENT,
            max_attempts=3,
        )
        await evidence.service.collect(result.execution.id)
        return result.execution.id

    return asyncio.run(seed())


def find_item(items: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    return next(item for item in items if item["kind"] == kind)


def test_list_requires_bearer_token() -> None:
    app, store, evidence = build_app(api_auth_token=TOKEN)
    execution_id = seed_execution(store, evidence)

    with TestClient(app) as client:
        anonymous = client.get(f"/api/v1/executions/{execution_id}/evidence")
        wrong = client.get(
            f"/api/v1/executions/{execution_id}/evidence",
            headers={"authorization": "Bearer wrong"},
        )
        authorized = client.get(
            f"/api/v1/executions/{execution_id}/evidence",
            headers={"authorization": f"Bearer {TOKEN}"},
        )

    assert anonymous.status_code == 401
    assert wrong.status_code == 401
    assert authorized.status_code == 200


def test_evidence_reader_role_requires_its_own_token() -> None:
    app, store, evidence = build_app(
        api_auth_token="status-token",
        api_evidence_read_token=TOKEN,
    )
    execution_id = seed_execution(store, evidence)

    with TestClient(app) as client:
        general = client.get(
            f"/api/v1/executions/{execution_id}/evidence",
            headers={"authorization": "Bearer status-token"},
        )
        reader = client.get(
            f"/api/v1/executions/{execution_id}/evidence",
            headers={"authorization": f"Bearer {TOKEN}"},
        )
        status = client.get(
            f"/api/v1/executions/{execution_id}",
            headers={"authorization": "Bearer status-token"},
        )

    assert general.status_code == 401
    assert reader.status_code == 200
    assert status.status_code == 200


def test_list_returns_safe_metadata() -> None:
    app, store, evidence = build_app()
    execution_id = seed_execution(store, evidence)

    with TestClient(app) as client:
        response = client.get(f"/api/v1/executions/{execution_id}/evidence")

    assert response.status_code == 200
    payload = response.json()
    assert payload["execution_id"] == str(execution_id)
    assert len(payload["items"]) == 2
    assert "storage_key" not in json.dumps(payload)

    report = find_item(payload["items"], "playwright_report")
    trace = find_item(payload["items"], "trace")
    assert report["content_available"] is True
    assert report["redaction_status"] == "redacted"
    assert report["classification"] == "confidential"
    assert report["mime_type"] == "application/json"
    assert len(report["content_hash"]) == 64
    assert trace["content_available"] is False
    assert trace["classification"] == "restricted"


def test_list_hides_unknown_execution() -> None:
    app, _, _ = build_app()

    with TestClient(app) as client:
        response = client.get("/api/v1/executions/00000000-0000-0000-0000-000000000000/evidence")

    assert response.status_code == 404


def test_redacted_text_content_is_served() -> None:
    app, store, evidence = build_app()
    execution_id = seed_execution(store, evidence)

    with TestClient(app) as client:
        listing = client.get(f"/api/v1/executions/{execution_id}/evidence").json()
        report = find_item(listing["items"], "playwright_report")
        response = client.get(
            f"/api/v1/executions/{execution_id}/evidence/{report['evidence_id']}/content"
        )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert b"supersecret" not in response.content
    assert b"jane.doe@example.com" not in response.content
    assert b"[REDACTED:secret]" in response.content


def test_binary_content_is_not_downloadable() -> None:
    app, store, evidence = build_app()
    execution_id = seed_execution(store, evidence)

    with TestClient(app) as client:
        listing = client.get(f"/api/v1/executions/{execution_id}/evidence").json()
        trace = find_item(listing["items"], "trace")
        response = client.get(
            f"/api/v1/executions/{execution_id}/evidence/{trace['evidence_id']}/content"
        )

    assert response.status_code == 415


def test_unknown_evidence_is_hidden() -> None:
    app, store, evidence = build_app()
    execution_id = seed_execution(store, evidence)

    with TestClient(app) as client:
        response = client.get(
            f"/api/v1/executions/{execution_id}/evidence/"
            "00000000-0000-0000-0000-000000000000/content"
        )

    assert response.status_code == 404


def test_content_hides_unknown_execution() -> None:
    app, _, _ = build_app()

    with TestClient(app) as client:
        response = client.get(
            "/api/v1/executions/00000000-0000-0000-0000-000000000000/evidence/"
            "00000000-0000-0000-0000-000000000000/content"
        )

    assert response.status_code == 404


def test_expired_evidence_is_gone() -> None:
    app, store, evidence = build_app()
    execution_id = seed_execution(store, evidence)
    record = next(iter(evidence.evidence_store.records.values()))
    evidence.evidence_store.records[record.id] = replace(
        record,
        expires_at=datetime(2000, 1, 1, tzinfo=UTC),
    )

    with TestClient(app) as client:
        response = client.get(f"/api/v1/executions/{execution_id}/evidence/{record.id}/content")

    assert response.status_code == 410


def test_tampered_evidence_fails_the_integrity_check() -> None:
    app, store, evidence = build_app()
    execution_id = seed_execution(store, evidence)
    record = next(
        record
        for record in evidence.evidence_store.records.values()
        if record.mime_type == "application/json"
    )
    evidence.artifact_store.objects[record.storage_key] = b'{"tampered": true}'

    with TestClient(app) as client:
        response = client.get(f"/api/v1/executions/{execution_id}/evidence/{record.id}/content")

    assert response.status_code == 503


def test_unredacted_evidence_is_never_served() -> None:
    app, store, evidence = build_app()
    execution_id = seed_execution(store, evidence)
    record = next(
        record
        for record in evidence.evidence_store.records.values()
        if record.mime_type == "application/json"
    )
    evidence.evidence_store.records[record.id] = replace(
        record,
        redaction_status=RedactionStatus.FAILED,
    )

    with TestClient(app) as client:
        response = client.get(f"/api/v1/executions/{execution_id}/evidence/{record.id}/content")

    assert response.status_code == 503
