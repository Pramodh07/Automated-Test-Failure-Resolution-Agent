"""HTTP integration tests for authenticated patch planning and sandboxing."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.sandbox.local import LocalSandbox
from test_resolution.application.ingestion import IngestionService
from test_resolution.application.patching import PatchService
from test_resolution.application.workflow import TransitionService
from test_resolution.composition import Container
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import ExecutionState, JobStage
from test_resolution.domain.events import FailureEvent
from test_resolution.main import create_app
from tests.support.fakes import (
    InMemoryJobQueue,
    InMemoryPatchStore,
    InMemoryWorkflowStore,
    valid_event_payload,
)
from tests.support.pipeline import build_pipeline

TOKEN = "patch-api-token"


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def build_app(
    repo_root: Path,
    *,
    patch_creation_enabled: bool = True,
    api_auth_token: str = TOKEN,
    max_patch_bytes: int = 1_048_576,
) -> tuple[FastAPI, InMemoryWorkflowStore, InMemoryPatchStore, Settings]:
    write(repo_root / "src" / "cart.py", "value = 1\n")
    write(repo_root / "src" / "payments" / "charge.py", "amount = 1\n")
    settings = Settings(
        _env_file=None,
        app_env=AppEnvironment.TEST,
        api_auth_token=SecretStr(api_auth_token),
        patch_creation_enabled=patch_creation_enabled,
        patch_allowed_paths="src/*,tests/*",
        max_patch_bytes=max_patch_bytes,
        git_allowed_repositories="bank/example-checkout",
        git_allowed_branches="feature/*",
        repository_workspace_root=str(repo_root),
        sandbox_root=str(repo_root.parent / "sandboxes"),
    )
    store = InMemoryWorkflowStore()
    pipeline = build_pipeline(store, settings)
    sandbox = LocalSandbox(settings=settings)
    patch_store = InMemoryPatchStore()
    patch_service = PatchService(
        store=store,
        patches=patch_store,
        artifact_store=pipeline.evidence.artifact_store,
        sandbox=sandbox,
        settings=settings,
    )
    container = Container(
        settings=settings,
        database=Database(settings.database_url),
        workflow_store=store,
        job_queue=InMemoryJobQueue(),
        artifact_store=pipeline.evidence.artifact_store,
        artifact_source=pipeline.evidence.artifact_source,
        evidence_store=pipeline.evidence.evidence_store,
        llm_provider=pipeline.provider,
        llm_gateway=pipeline.gateway,
        ingestion_service=IngestionService(store=store, settings=settings),
        transition_service=TransitionService(store=store),
        evidence_service=pipeline.evidence.service,
        classification_service=pipeline.classification,
        tool_registry=pipeline.tool.registry,
        mcp_client=pipeline.tool.client,
        tool_invocation_store=store,
        tool_service=pipeline.tool.service,
        investigation_service=pipeline.investigation,
        patch_store=patch_store,
        sandbox=sandbox,
        patch_service=patch_service,
    )
    return create_app(settings, container=container), store, patch_store, settings


def seed_execution(store: InMemoryWorkflowStore) -> UUID:
    event = FailureEvent.model_validate(valid_event_payload())

    async def seed() -> UUID:
        result = await store.create_execution(
            event=event,
            correlation_id="patch-correlation",
            actor_id="ci-webhook",
            job_stage=JobStage.VALIDATE_EVENT,
            max_attempts=3,
        )
        execution = result.execution
        store.executions[execution.id] = replace(
            execution,
            status=ExecutionState.INVESTIGATING,
        )
        return execution.id

    return asyncio.run(seed())


def diff_for(path: str, removed: str = "value = 1", added: str = "value = 2") -> str:
    return f"--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,1 @@\n-{removed}\n+{added}\n"


def body(path: str = "src/cart.py") -> dict[str, object]:
    removed, added = (
        ("amount = 1", "amount = 2")
        if path.endswith("payments/charge.py")
        else ("value = 1", "value = 2")
    )
    return {
        "plan": {
            "files_allowed_to_change": [path],
            "intended_behavior": "Fix the checkout total.",
            "evidence_ids": ["evidence-1"],
            "required_tests": ["pytest tests/test_cart.py"],
            "declared_risk_level": "low",
        },
        "diff": diff_for(path, removed, added),
    }


def auth(token: str = TOKEN) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


def test_patch_endpoint_requires_bearer_token(tmp_path: Path) -> None:
    app, store, _, _ = build_app(tmp_path / "repo")
    execution_id = seed_execution(store)

    with TestClient(app) as client:
        anonymous = client.post(
            f"/api/v1/executions/{execution_id}/patches",
            json=body(),
        )
        wrong = client.post(
            f"/api/v1/executions/{execution_id}/patches",
            json=body(),
            headers=auth("wrong"),
        )

    assert anonymous.status_code == 401
    assert wrong.status_code == 401


def test_allowed_patch_is_applied_and_reported(tmp_path: Path) -> None:
    app, store, _, _ = build_app(tmp_path / "repo")
    execution_id = seed_execution(store)

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/executions/{execution_id}/patches",
            json=body(),
            headers=auth(),
        )
        listing = client.get(
            f"/api/v1/executions/{execution_id}/patches",
            headers=auth(),
        )

    assert response.status_code == 201
    payload = response.json()
    assert payload["status"] == ExecutionState.PATCHING.value
    assert payload["policy_status"] == "allowed"
    assert payload["risk_level"] == "low"
    assert payload["changed_files"] == ["src/cart.py"]
    assert payload["lines_added"] == 1
    assert payload["lines_removed"] == 1
    assert payload["cleaned_up"] is True
    assert payload["human_review_required"] is True
    assert payload["sandbox_reference"].startswith("sandbox-")
    assert len(payload["diff_hash"]) == 64
    assert listing.status_code == 200
    assert [item["patch_id"] for item in listing.json()] == [payload["patch_id"]]

    execution = store.executions[execution_id]
    assert execution.status is ExecutionState.PATCHING
    assert list((tmp_path / "sandboxes").iterdir()) == []


def test_protected_path_is_blocked_without_touching_the_sandbox(tmp_path: Path) -> None:
    app, store, _, _ = build_app(tmp_path / "repo")
    execution_id = seed_execution(store)

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/executions/{execution_id}/patches",
            json=body("src/payments/charge.py"),
            headers=auth(),
        )

    assert response.status_code == 201
    payload = response.json()
    assert payload["status"] == ExecutionState.BLOCKED.value
    assert payload["policy_status"] == "requires_security_review"
    assert payload["risk_level"] == "critical"
    assert payload["sandbox_reference"] is None
    assert payload["protected_categories"] == ["payments"]


def test_disabled_patch_creation_is_forbidden(tmp_path: Path) -> None:
    app, store, _, _ = build_app(tmp_path / "repo", patch_creation_enabled=False)
    execution_id = seed_execution(store)

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/executions/{execution_id}/patches",
            json=body(),
            headers=auth(),
        )

    assert response.status_code == 403


def test_unknown_execution_is_not_found(tmp_path: Path) -> None:
    app, _, _, _ = build_app(tmp_path / "repo")

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/executions/{UUID(int=1)}/patches",
            json=body(),
            headers=auth(),
        )
        listing = client.get(
            f"/api/v1/executions/{UUID(int=1)}/patches",
            headers=auth(),
        )

    assert response.status_code == 404
    assert listing.status_code == 404


def test_wrong_state_and_invalid_plan_are_rejected(tmp_path: Path) -> None:
    app, store, _, _ = build_app(tmp_path / "repo")
    execution_id = seed_execution(store)
    execution = store.executions[execution_id]
    store.executions[execution_id] = replace(execution, status=ExecutionState.QUEUED)

    with TestClient(app) as client:
        conflict = client.post(
            f"/api/v1/executions/{execution_id}/patches",
            json=body(),
            headers=auth(),
        )

    assert conflict.status_code == 409

    app, store, _, _ = build_app(tmp_path / "repo2")
    execution_id = seed_execution(store)
    invalid = body()
    plan = invalid["plan"]
    assert isinstance(plan, dict)
    invalid["plan"] = {**plan, "files_allowed_to_change": []}
    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/executions/{execution_id}/patches",
            json=invalid,
            headers=auth(),
        )

    assert response.status_code == 422


def test_malformed_diff_is_rejected(tmp_path: Path) -> None:
    app, store, _, _ = build_app(tmp_path / "repo")
    execution_id = seed_execution(store)

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/executions/{execution_id}/patches",
            json={
                "plan": body()["plan"],
                "diff": "this is not a diff",
            },
            headers=auth(),
        )

    assert response.status_code == 422


def test_oversized_patch_request_is_rejected_before_parsing(tmp_path: Path) -> None:
    app, store, _, _ = build_app(tmp_path / "repo", max_patch_bytes=1_024)
    execution_id = seed_execution(store)

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/executions/{execution_id}/patches",
            json={"plan": body()["plan"], "diff": "x" * 70_000},
            headers=auth(),
        )

    assert response.status_code == 413
    assert response.headers["cache-control"] == "no-store"


def test_patch_creation_requires_allowlist() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="PATCH_ALLOWED_PATHS"):
        Settings(
            _env_file=None,
            app_env=AppEnvironment.TEST,
            patch_creation_enabled=True,
        )
