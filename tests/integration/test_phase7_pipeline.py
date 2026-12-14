"""End-to-end Phase 7 HTTP tests: validation, pull request and human decision."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.git.mock import MockPullRequestProvider
from test_resolution.adapters.sandbox.local import LocalSandbox
from test_resolution.application.decisions import HumanDecisionService
from test_resolution.application.ingestion import IngestionService
from test_resolution.application.patching import PatchService
from test_resolution.application.pull_requests import PullRequestService
from test_resolution.application.validation import ValidationService
from test_resolution.application.workflow import TransitionService
from test_resolution.composition import Container
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import ExecutionState, JobStage, ValidationStatus
from test_resolution.domain.events import FailureEvent
from test_resolution.main import create_app
from tests.support.fakes import (
    FakeValidationRunner,
    InMemoryJobQueue,
    InMemoryPatchStore,
    InMemoryPullRequestStore,
    InMemoryValidationRunStore,
    InMemoryWorkflowStore,
    valid_event_payload,
)
from tests.support.pipeline import build_pipeline

API_TOKEN = "phase7-api-token"
HUMAN_TOKEN = "phase7-human-token"
SUITES = [
    {"name": "unit", "argv": ["pytest", "tests"], "gate": "unit_tests"},
    {
        "name": "failing",
        "argv": ["pytest", "tests/test_cart.py"],
        "gate": "previously_failing_test",
    },
    {"name": "regression", "argv": ["pytest", "tests/regression"], "gate": "regression"},
    {"name": "security", "argv": ["pytest", "tests/security"], "gate": "security"},
]


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class Harness:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = root / "repo"
        write(self.repo / "src" / "cart.py", "value = 1\n")
        self.settings = Settings(
            _env_file=None,
            app_env=AppEnvironment.TEST,
            api_auth_token=SecretStr(API_TOKEN),
            patch_creation_enabled=True,
            patch_allowed_paths="src/*,tests/*",
            git_provider="mock",
            git_allowed_repositories="bank/example-checkout",
            git_allowed_branches="feature/*",
            validation_enabled=True,
            validation_suites=json.dumps(SUITES),
            pr_creation_enabled=True,
            human_decisions_enabled=True,
            human_decision_token=SecretStr(HUMAN_TOKEN),
            repository_workspace_root=str(self.repo),
            sandbox_root=str(root / "sandboxes"),
        )
        self.store = InMemoryWorkflowStore()
        pipeline = build_pipeline(self.store, self.settings)
        self.sandbox = LocalSandbox(settings=self.settings)
        self.patches = InMemoryPatchStore()
        self.runs = InMemoryValidationRunStore()
        self.pull_requests = InMemoryPullRequestStore()
        self.provider = MockPullRequestProvider()
        self.runner = FakeValidationRunner()
        self.validation = ValidationService(
            store=self.store,
            patches=self.patches,
            validation_runs=self.runs,
            artifact_store=pipeline.evidence.artifact_store,
            sandbox=self.sandbox,
            runner=self.runner,
            settings=self.settings,
        )
        self.pull_request = PullRequestService(
            store=self.store,
            patches=self.patches,
            validation_runs=self.runs,
            evidence_store=pipeline.evidence.evidence_store,
            pull_requests=self.pull_requests,
            provider=self.provider,
            settings=self.settings,
        )
        self.decisions = HumanDecisionService(store=self.store, settings=self.settings)
        container = Container(
            settings=self.settings,
            database=Database(self.settings.database_url),
            workflow_store=self.store,
            job_queue=InMemoryJobQueue(),
            artifact_store=pipeline.evidence.artifact_store,
            artifact_source=pipeline.evidence.artifact_source,
            evidence_store=pipeline.evidence.evidence_store,
            llm_provider=pipeline.provider,
            llm_gateway=pipeline.gateway,
            ingestion_service=IngestionService(store=self.store, settings=self.settings),
            transition_service=TransitionService(store=self.store),
            evidence_service=pipeline.evidence.service,
            classification_service=pipeline.classification,
            tool_registry=pipeline.tool.registry,
            mcp_client=pipeline.tool.client,
            tool_invocation_store=self.store,
            tool_service=pipeline.tool.service,
            investigation_service=pipeline.investigation,
            patch_store=self.patches,
            sandbox=self.sandbox,
            patch_service=PatchService(
                store=self.store,
                patches=self.patches,
                artifact_store=pipeline.evidence.artifact_store,
                sandbox=self.sandbox,
                settings=self.settings,
            ),
            validation_run_store=self.runs,
            validation_runner=self.runner,
            validation_service=self.validation,
            pull_request_store=self.pull_requests,
            pull_request_provider=self.provider,
            pull_request_service=self.pull_request,
            human_decision_service=self.decisions,
        )
        self.app: FastAPI = create_app(self.settings, container=container)
        self.execution_id = self._seed()

    def _seed(self) -> UUID:
        event = FailureEvent.model_validate(valid_event_payload())

        async def seed() -> UUID:
            result = await self.store.create_execution(
                event=event,
                correlation_id="phase7-correlation",
                actor_id="ci-webhook",
                job_stage=JobStage.VALIDATE_EVENT,
                max_attempts=3,
            )
            execution = result.execution
            self.store.executions[execution.id] = replace(
                execution,
                status=ExecutionState.INVESTIGATING,
            )
            return execution.id

        return asyncio.run(seed())

    def auth(self) -> dict[str, str]:
        return {"authorization": f"Bearer {API_TOKEN}"}

    def human_auth(self, actor: str = "alice.reviewer") -> dict[str, str]:
        return {
            "authorization": f"Bearer {HUMAN_TOKEN}",
            "x-human-actor": actor,
        }

    def patch_body(self) -> dict[str, object]:
        return {
            "plan": {
                "files_allowed_to_change": ["src/cart.py"],
                "intended_behavior": "Fix the checkout total.",
                "evidence_ids": ["evidence-1"],
                "required_tests": ["pytest tests/test_cart.py"],
                "declared_risk_level": "low",
            },
            "diff": (
                "--- a/src/cart.py\n+++ b/src/cart.py\n@@ -1,1 +1,1 @@\n-value = 1\n+value = 2\n"
            ),
        }

    def submit_patch(self, client: TestClient) -> dict[str, object]:
        response = client.post(
            f"/api/v1/executions/{self.execution_id}/patches",
            json=self.patch_body(),
            headers=self.auth(),
        )
        assert response.status_code == 201, response.text
        payload: dict[str, object] = response.json()
        return payload


def test_happy_path_validation_pull_request_and_approval(tmp_path: Path) -> None:
    harness = Harness(tmp_path)

    with TestClient(harness.app) as client:
        patch = harness.submit_patch(client)
        validated = client.post(
            f"/api/v1/executions/{harness.execution_id}/validate",
            json={},
            headers=harness.auth(),
        )
        report = client.get(
            f"/api/v1/executions/{harness.execution_id}/validation",
            headers=harness.auth(),
        )
        created = client.post(
            f"/api/v1/executions/{harness.execution_id}/pull-request",
            headers=harness.auth(),
        )
        listed = client.get(
            f"/api/v1/executions/{harness.execution_id}/pull-request",
            headers=harness.auth(),
        )
        decision = client.post(
            f"/api/v1/executions/{harness.execution_id}/decision",
            json={"decision": "approve", "rationale": "Diff and validation report reviewed."},
            headers=harness.human_auth(),
        )

    assert validated.status_code == 200, validated.text
    payload = validated.json()
    assert payload["execution_status"] == ExecutionState.PR_READY.value
    assert payload["validation_status"] == "passed"
    assert payload["patch_id"] == patch["patch_id"]
    assert len(payload["suites"]) == 4
    assert all(suite["mandatory"] for suite in payload["suites"])
    assert report.status_code == 200
    assert report.json()["validation_status"] == "passed"

    assert created.status_code == 201, created.text
    pr = created.json()
    assert pr["head_branch"] == f"agent/test-resolution/{harness.execution_id}"
    assert pr["status"] == "open"
    assert pr["validation_status"] == "passed"
    assert len(pr["body_hash"]) == 64
    assert listed.status_code == 200
    assert [item["pull_request_id"] for item in listed.json()] == [pr["pull_request_id"]]

    assert decision.status_code == 200, decision.text
    body = decision.json()
    assert body["decision"] == "approve"
    assert body["status"] == ExecutionState.APPROVED.value
    assert body["pr_reference"] == pr["url"]

    execution = harness.store.executions[harness.execution_id]
    assert execution.status is ExecutionState.APPROVED
    assert execution.pr_reference == pr["url"]
    assert harness.provider.create_calls == 1
    assert list((tmp_path / "sandboxes").iterdir()) == []


def test_failed_mandatory_suite_blocks_pull_request(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.runner.statuses["security"] = ValidationStatus.FAILED

    with TestClient(harness.app) as client:
        harness.submit_patch(client)
        validated = client.post(
            f"/api/v1/executions/{harness.execution_id}/validate",
            json={},
            headers=harness.auth(),
        )
        blocked = client.post(
            f"/api/v1/executions/{harness.execution_id}/pull-request",
            headers=harness.auth(),
        )

    assert validated.status_code == 200
    assert validated.json()["execution_status"] == ExecutionState.NEEDS_HUMAN_REVIEW.value
    assert validated.json()["validation_status"] == "failed"
    assert blocked.status_code == 409
    assert harness.provider.create_calls == 0
    assert harness.store.executions[harness.execution_id].status is (
        ExecutionState.NEEDS_HUMAN_REVIEW
    )


def test_repeated_pull_request_creation_is_idempotent(tmp_path: Path) -> None:
    harness = Harness(tmp_path)

    with TestClient(harness.app) as client:
        harness.submit_patch(client)
        client.post(
            f"/api/v1/executions/{harness.execution_id}/validate",
            json={},
            headers=harness.auth(),
        )
        first = client.post(
            f"/api/v1/executions/{harness.execution_id}/pull-request",
            headers=harness.auth(),
        )
        second = client.post(
            f"/api/v1/executions/{harness.execution_id}/pull-request",
            headers=harness.auth(),
        )

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["pull_request_id"] == second.json()["pull_request_id"]
    assert harness.provider.create_calls == 1


def test_decision_requires_dedicated_human_credential(tmp_path: Path) -> None:
    harness = Harness(tmp_path)

    with TestClient(harness.app) as client:
        harness.submit_patch(client)
        client.post(
            f"/api/v1/executions/{harness.execution_id}/validate",
            json={},
            headers=harness.auth(),
        )
        client.post(
            f"/api/v1/executions/{harness.execution_id}/pull-request",
            headers=harness.auth(),
        )
        api_token_attempt = client.post(
            f"/api/v1/executions/{harness.execution_id}/decision",
            json={"decision": "approve", "rationale": "Approved via the API token."},
            headers={**harness.auth(), "x-human-actor": "alice.reviewer"},
        )
        missing_actor = client.post(
            f"/api/v1/executions/{harness.execution_id}/decision",
            json={"decision": "approve", "rationale": "Approved without identity."},
            headers={"authorization": f"Bearer {HUMAN_TOKEN}"},
        )
        service_actor = client.post(
            f"/api/v1/executions/{harness.execution_id}/decision",
            json={"decision": "approve", "rationale": "Service approves itself."},
            headers=harness.human_auth("agent-runner"),
        )

    assert api_token_attempt.status_code == 401
    assert missing_actor.status_code == 401
    assert service_actor.status_code == 403
    assert harness.store.executions[harness.execution_id].status is ExecutionState.HUMAN_REVIEW


def test_human_decision_route_fails_closed_without_configuration(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.app.state.settings = harness.settings.model_copy(
        update={
            "human_decisions_enabled": False,
            "human_decision_token": SecretStr(""),
        }
    )

    with TestClient(harness.app) as client:
        response = client.post(
            f"/api/v1/executions/{harness.execution_id}/decision",
            json={"decision": "approve", "rationale": "Approving without configuration."},
            headers=harness.human_auth(),
        )

    assert response.status_code == 503


def test_validation_endpoint_returns_conflict_without_report(tmp_path: Path) -> None:
    harness = Harness(tmp_path)

    with TestClient(harness.app) as client:
        harness.submit_patch(client)
        response = client.get(
            f"/api/v1/executions/{harness.execution_id}/validation",
            headers=harness.auth(),
        )

    assert response.status_code == 409


def test_validation_requires_api_token(tmp_path: Path) -> None:
    harness = Harness(tmp_path)

    with TestClient(harness.app) as client:
        response = client.post(
            f"/api/v1/executions/{harness.execution_id}/validate",
            json={},
        )

    assert response.status_code == 401


@pytest.mark.parametrize("decision", ["approve", "reject", "close", "request_investigation"])
def test_decision_enum_excludes_illegal_modes(tmp_path: Path, decision: str) -> None:
    harness = Harness(tmp_path)

    with TestClient(harness.app) as client:
        response = client.post(
            f"/api/v1/executions/{harness.execution_id}/decision",
            json={"decision": decision, "rationale": "Trying an unsupported decision."},
            headers=harness.human_auth(),
        )

    if decision == "request_investigation":
        assert response.status_code == 422
    else:
        assert response.status_code == 409
