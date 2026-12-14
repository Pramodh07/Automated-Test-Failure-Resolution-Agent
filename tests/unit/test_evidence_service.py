"""Unit tests for the evidence collection service."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import (
    EvidenceClassification,
    EvidenceKind,
    JobStage,
    RedactionStatus,
)
from test_resolution.domain.errors import (
    ArtifactTooLargeError,
    EvidenceError,
    EvidenceValidationError,
    FailureEventMissingError,
    InvalidArtifactReferenceError,
    UnsupportedArtifactTypeError,
)
from test_resolution.domain.events import ArtifactReferences, FailureEvent
from test_resolution.domain.evidence import content_hash
from tests.support.evidence import EvidenceHarness, build_evidence_service
from tests.support.fakes import InMemoryWorkflowStore, valid_event_payload

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
ZIP = b"PK\x03\x04" + b"\x00" * 16


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": AppEnvironment.TEST,
        "ci_webhook_secret": "evidence-secret",
        "git_allowed_repositories": "bank/example-checkout",
        "git_allowed_branches": "feature/*",
        "max_evidence_bytes": 10_000,
        "max_evidence_bytes_per_execution": 20_000,
        "max_evidence_items_per_execution": 10,
        "evidence_retention_days": 30,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def playwright_report(*, message: str | None = None) -> bytes:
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
                                        "retry": 0,
                                        "error": {
                                            "message": message
                                            or (
                                                "TimeoutError: password=supersecret "
                                                "customer jane.doe@example.com"
                                            ),
                                            "stack": (
                                                "at CheckoutPage.submit "
                                                "(/repo/tests/pages/checkout.ts:42:13)"
                                            ),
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


async def prepare(
    store: InMemoryWorkflowStore,
    payload: dict[str, Any] | None = None,
) -> tuple[UUID, FailureEvent]:
    event = FailureEvent.model_validate(payload or valid_event_payload())
    result = await store.create_execution(
        event=event,
        correlation_id="evidence-correlation",
        actor_id="ci-webhook",
        job_stage=JobStage.VALIDATE_EVENT,
        max_attempts=3,
    )
    return result.execution.id, event


def harness(
    store: InMemoryWorkflowStore,
    settings: Settings | None = None,
) -> EvidenceHarness:
    return build_evidence_service(store, settings or make_settings())


async def test_collects_report_and_trace_with_provenance() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    evidence = harness(store)
    evidence.artifact_source.add("artifact-7f3c-report", playwright_report())
    evidence.artifact_source.add("artifact-7f3c-trace", ZIP)

    result = await evidence.service.collect(execution_id)

    assert len(result.collected) == 2
    assert result.failure_signature is not None
    assert store.failure_signatures[execution_id] == result.failure_signature.digest

    records = await evidence.evidence_store.list_for_execution(execution_id)
    by_kind = {record.kind: record for record in records}
    report = by_kind[EvidenceKind.PLAYWRIGHT_REPORT]
    trace = by_kind[EvidenceKind.TRACE]

    assert report.source == "ci_artifact"
    assert report.source_reference == "artifact-7f3c-report"
    assert report.mime_type == "application/json"
    assert report.classification is EvidenceClassification.CONFIDENTIAL
    assert report.redaction_status is RedactionStatus.REDACTED
    assert report.size_bytes > 0
    assert report.expires_at == report.created_at + timedelta(days=30)

    assert trace.mime_type == "application/zip"
    assert trace.classification is EvidenceClassification.RESTRICTED
    assert trace.redaction_status is RedactionStatus.NOT_REQUIRED
    assert evidence.artifact_store.objects[trace.storage_key] == ZIP


async def test_sensitive_values_are_redacted_before_storage() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    evidence = harness(store)
    evidence.artifact_source.add("artifact-7f3c-report", playwright_report())

    await evidence.service.collect(execution_id)

    record = (await evidence.evidence_store.list_for_execution(execution_id))[0]
    stored = evidence.artifact_store.objects[record.storage_key]

    assert b"supersecret" not in stored
    assert b"jane.doe@example.com" not in stored
    assert b"[REDACTED:secret]" in stored
    assert b"[REDACTED:email]" in stored
    assert record.content_hash == content_hash(stored)
    assert record.redaction_status is RedactionStatus.REDACTED


async def test_signature_audit_redacts_non_message_fields() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    evidence = harness(store)
    evidence.artifact_source.add(
        "artifact-7f3c-report",
        playwright_report(message="[REDACTED_STRIPE_KEY]: failed"),
    )

    result = await evidence.service.collect(execution_id)

    signature_audit = next(
        draft for draft in store.audits if draft.action == "evidence.signature_generated"
    )
    assert signature_audit.metadata["error_type"] == "[REDACTED:stripe_key]"
    assert "sk_live" not in json.dumps(signature_audit.metadata)
    assert result.failure_signature is not None
    assert result.failure_signature.error_type == "[REDACTED:stripe_key]"
    assert "sk_live" not in result.failure_signature.normalized_message


async def test_collection_is_idempotent() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    evidence = harness(store)
    evidence.artifact_source.add("artifact-7f3c-report", playwright_report())
    evidence.artifact_source.add("artifact-7f3c-trace", ZIP)
    first = await evidence.service.collect(execution_id)

    second = await evidence.service.collect(execution_id)

    assert len(first.collected) == 2
    assert second.collected == ()
    assert len(evidence.evidence_store.records) == 2
    assert len(evidence.artifact_store.objects) == 2
    assert store.audit_actions(execution_id).count("evidence.signature_generated") == 1


async def test_missing_optional_artifact_is_skipped_and_audited() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    evidence = harness(store)
    evidence.artifact_source.add("artifact-7f3c-report", playwright_report())

    result = await evidence.service.collect(execution_id)

    assert len(result.collected) == 1
    assert result.skipped == ("artifact-7f3c-trace",)
    assert "evidence.missing" in store.audit_actions(execution_id)


async def test_signature_falls_back_to_the_normalized_event() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(
        store,
        valid_event_payload(artifact_references={}),
    )
    evidence = harness(store)

    result = await evidence.service.collect(execution_id)

    assert result.collected == ()
    assert result.failure_signature is not None
    assert store.failure_signatures[execution_id] == result.failure_signature.digest
    assert store.audit_actions(execution_id) == [
        "execution.received",
        "evidence.signature_generated",
        "evidence.collection_completed",
    ]


async def test_binary_evidence_is_stored_verbatim_as_restricted() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(
        store,
        valid_event_payload(
            artifact_references={"screenshot": "artifact-7f3c-shot"},
        ),
    )
    evidence = harness(store)
    evidence.artifact_source.add("artifact-7f3c-shot", PNG)

    result = await evidence.service.collect(execution_id)

    record = result.collected[0]
    assert record.kind is EvidenceKind.SCREENSHOT
    assert record.mime_type == "image/png"
    assert record.classification is EvidenceClassification.RESTRICTED
    assert evidence.artifact_store.objects[record.storage_key] == PNG


async def test_artifact_size_limit_is_enforced() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    evidence = harness(store, make_settings(max_evidence_bytes=4))
    evidence.artifact_source.add("artifact-7f3c-report", playwright_report())

    with pytest.raises(ArtifactTooLargeError):
        await evidence.service.collect(execution_id)


async def test_total_evidence_size_limit_is_enforced() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(
        store,
        valid_event_payload(
            artifact_references={
                "console_log": "console",
                "network_log": "network",
            }
        ),
    )
    evidence = harness(
        store,
        make_settings(max_evidence_bytes=8, max_evidence_bytes_per_execution=8),
    )
    evidence.artifact_source.add("console", b"12345678")
    evidence.artifact_source.add("network", b"87654321")

    with pytest.raises(ArtifactTooLargeError) as error:
        await evidence.service.collect(execution_id)

    assert error.value.code == "execution_size_limit"


async def test_item_limit_is_enforced() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    evidence = harness(store, make_settings(max_evidence_items_per_execution=1))
    evidence.artifact_source.add("artifact-7f3c-report", playwright_report())
    evidence.artifact_source.add("artifact-7f3c-trace", ZIP)

    with pytest.raises(EvidenceValidationError) as error:
        await evidence.service.collect(execution_id)

    assert error.value.code == "execution_item_limit"


async def test_invalid_report_is_rejected() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    evidence = harness(store)
    evidence.artifact_source.add("artifact-7f3c-report", b"{not json}")

    with pytest.raises(UnsupportedArtifactTypeError):
        await evidence.service.collect(execution_id)

    assert evidence.evidence_store.records == {}


async def test_unsafe_reference_is_rejected_before_fetch() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    event = store.failure_events[execution_id]
    unsafe = ArtifactReferences.model_construct(playwright_report="../escape")
    store.failure_events[execution_id] = event.model_copy(update={"artifact_references": unsafe})

    with pytest.raises(InvalidArtifactReferenceError):
        await harness(store).service.collect(execution_id)


async def test_unknown_execution_is_rejected() -> None:
    store = InMemoryWorkflowStore()

    with pytest.raises(EvidenceError):
        await harness(store).service.collect(uuid4())


async def test_missing_event_is_rejected() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    store.failure_events.pop(execution_id)

    with pytest.raises(FailureEventMissingError):
        await harness(store).service.collect(execution_id)


async def test_expired_evidence_is_purged() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    evidence = harness(store)
    evidence.artifact_source.add("artifact-7f3c-report", playwright_report())
    await evidence.service.collect(execution_id)
    record = (await evidence.evidence_store.list_for_execution(execution_id))[0]
    expired = replace(record, expires_at=datetime(2000, 1, 1, tzinfo=UTC))
    evidence.evidence_store.records[record.id] = expired

    purged = await evidence.service.purge_expired()

    assert purged == 1
    assert evidence.evidence_store.records == {}
    assert evidence.artifact_store.objects == {}
    assert "evidence.expired" in store.audit_actions(execution_id)


async def test_purge_ignores_unexpired_evidence() -> None:
    store = InMemoryWorkflowStore()
    execution_id, _ = await prepare(store)
    evidence = harness(store)
    evidence.artifact_source.add("artifact-7f3c-report", playwright_report())
    await evidence.service.collect(execution_id)

    purged = await evidence.service.purge_expired()

    assert purged == 0
    assert len(evidence.evidence_store.records) == 1
