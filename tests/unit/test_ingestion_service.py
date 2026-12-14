"""Unit tests for the ingestion use case."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from test_resolution.application.ingestion import IngestionService
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import ExecutionState
from test_resolution.domain.errors import DuplicateEventConflictError, InvalidEventError
from test_resolution.domain.policies import BranchNotAllowedError, RepositoryNotAllowedError
from test_resolution.domain.signature import (
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    InvalidSignatureError,
    StaleSignatureError,
    WebhookNotConfiguredError,
)
from tests.support.fakes import (
    InMemoryWorkflowStore,
    signed_headers,
    valid_event_payload,
)

SECRET = "unit-test-secret"
CORRELATION_ID = "test-correlation"


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": AppEnvironment.TEST,
        "ci_webhook_secret": SECRET,
        "git_allowed_repositories": "bank/example-checkout",
        "git_allowed_branches": "feature/*",
        "queue_max_attempts": 3,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def make_service(
    settings: Settings | None = None,
    store: InMemoryWorkflowStore | None = None,
) -> tuple[IngestionService, InMemoryWorkflowStore]:
    resolved_store = store or InMemoryWorkflowStore()
    return (
        IngestionService(store=resolved_store, settings=settings or make_settings()),
        resolved_store,
    )


def body(payload: dict[str, Any] | None = None) -> bytes:
    return json.dumps(payload or valid_event_payload()).encode()


async def ingest(
    service: IngestionService,
    raw_body: bytes,
    *,
    secret: str = SECRET,
    timestamp: int | None = None,
) -> Any:
    headers = signed_headers(raw_body, secret, timestamp=timestamp)
    return await service.ingest(
        body=raw_body,
        timestamp=headers[HEADER_TIMESTAMP],
        signature=headers[HEADER_SIGNATURE],
        correlation_id=CORRELATION_ID,
    )


async def test_valid_event_is_persisted_and_audited() -> None:
    service, store = make_service()
    result = await ingest(service, body())

    assert result.status is ExecutionState.RECEIVED
    assert result.duplicate is False
    assert len(store.executions) == 1
    assert store.executions[result.execution_id].correlation_id == CORRELATION_ID
    assert store.audit_actions(result.execution_id) == ["execution.received"]


async def test_duplicate_event_returns_existing_execution() -> None:
    service, store = make_service()
    first = await ingest(service, body())
    second = await ingest(service, body())

    assert second.execution_id == first.execution_id
    assert second.duplicate is True
    assert len(store.executions) == 1


async def test_duplicate_event_with_different_content_is_a_conflict() -> None:
    service, store = make_service()
    await ingest(service, body())

    changed = valid_event_payload()
    changed["failed_tests"][0]["error_summary"] = "a different failure"
    with pytest.raises(DuplicateEventConflictError):
        await ingest(service, body(changed))

    assert len(store.executions) == 1


async def test_invalid_signature_is_rejected_before_parsing() -> None:
    service, store = make_service()
    raw_body = b"not-json"
    headers = signed_headers(raw_body, "wrong-secret")
    with pytest.raises(InvalidSignatureError):
        await service.ingest(
            body=raw_body,
            timestamp=headers[HEADER_TIMESTAMP],
            signature=headers[HEADER_SIGNATURE],
            correlation_id=CORRELATION_ID,
        )
    assert store.executions == {}


async def test_stale_timestamp_is_rejected() -> None:
    service, store = make_service()
    stale = int(time.time()) - 3_600
    with pytest.raises(StaleSignatureError):
        await ingest(service, body(), timestamp=stale)
    assert store.executions == {}


async def test_repository_outside_allowlist_is_rejected() -> None:
    service, store = make_service(make_settings(git_allowed_repositories="bank/other"))
    with pytest.raises(RepositoryNotAllowedError):
        await ingest(service, body())
    assert store.executions == {}


async def test_empty_allowlist_denies_every_repository() -> None:
    service, store = make_service(make_settings(git_allowed_repositories=""))
    with pytest.raises(RepositoryNotAllowedError):
        await ingest(service, body())
    assert store.executions == {}


async def test_branch_outside_allowlist_is_rejected() -> None:
    service, store = make_service(make_settings(git_allowed_branches="main,release/*"))
    with pytest.raises(BranchNotAllowedError):
        await ingest(service, body())
    assert store.executions == {}


async def test_empty_branch_allowlist_denies_every_branch() -> None:
    service, store = make_service(make_settings(git_allowed_branches=""))
    with pytest.raises(BranchNotAllowedError):
        await ingest(service, body())
    assert store.executions == {}


async def test_exact_branch_entry_is_accepted() -> None:
    service, _ = make_service(make_settings(git_allowed_branches="main,feature/checkout-fix"))
    result = await ingest(service, body())
    assert result.duplicate is False


async def test_invalid_schema_is_rejected() -> None:
    service, store = make_service()
    with pytest.raises(InvalidEventError):
        await ingest(service, b'{"event_id":"not-a-uuid"}')
    assert store.executions == {}


async def test_unsupported_schema_version_is_rejected() -> None:
    service, store = make_service()
    payload = valid_event_payload(schema_version="2.0")
    with pytest.raises(InvalidEventError):
        await ingest(service, body(payload))
    assert store.executions == {}


async def test_unconfigured_secret_fails_closed() -> None:
    service, store = make_service(make_settings(ci_webhook_secret=""))
    with pytest.raises(WebhookNotConfiguredError):
        await ingest(service, body())
    assert store.executions == {}
