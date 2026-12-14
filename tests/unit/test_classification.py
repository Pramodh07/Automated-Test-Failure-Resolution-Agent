"""Unit tests for evidence-grounded classification and routing policy."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import (
    EvidenceClassification,
    EvidenceKind,
    FailureCategory,
    JobStage,
    RedactionStatus,
)
from test_resolution.domain.errors import (
    ClassificationValidationError,
    LlmOutputError,
    LlmUnavailableError,
)
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.evidence import content_hash, storage_key_for
from test_resolution.ports.evidence import EvidenceRecord
from tests.support.fakes import InMemoryWorkflowStore, valid_event_payload
from tests.support.llm import FakeLlmProvider, classification_json
from tests.support.pipeline import PipelineHarness, build_pipeline


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": AppEnvironment.TEST,
        "llm_model": "test-model",
        "llm_max_attempts": 1,
        "llm_retry_base_seconds": 0.0,
        "llm_max_requests_per_minute": 1_000,
        "llm_max_prompt_chars": 10_000,
        "llm_max_response_chars": 10_000,
        "llm_max_calls_per_execution": 5,
        "llm_max_cost_per_execution": 10.0,
        "llm_max_evidence_chars_total": 5_000,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


async def seed_execution(store: InMemoryWorkflowStore) -> UUID:
    event = FailureEvent.model_validate(valid_event_payload())
    result = await store.create_execution(
        event=event,
        correlation_id="classification-correlation",
        actor_id="test",
        job_stage=JobStage.VALIDATE_EVENT,
        max_attempts=3,
    )
    return result.execution.id


async def add_evidence(
    pipeline: PipelineHarness,
    execution_id: UUID,
    *,
    text: str,
    kind: EvidenceKind = EvidenceKind.CONSOLE_LOG,
    redaction_status: RedactionStatus = RedactionStatus.REDACTED,
    expires_at: datetime | None = None,
) -> EvidenceRecord:
    data = text.encode("utf-8")
    digest = content_hash(data)
    key = storage_key_for(execution_id=execution_id, kind=kind, content_hash=digest)
    await pipeline.evidence.artifact_store.put(key, data, content_type="text/plain")
    now = datetime.now(UTC)
    record = EvidenceRecord(
        id=uuid4(),
        execution_id=execution_id,
        kind=kind,
        storage_key=key,
        content_hash=digest,
        source="test",
        source_reference="artifact-test",
        mime_type="text/plain",
        size_bytes=len(data),
        redaction_status=redaction_status,
        classification=EvidenceClassification.CONFIDENTIAL,
        created_at=now,
        expires_at=expires_at,
    )
    return await pipeline.evidence.evidence_store.add(record)


async def build_harness(
    *,
    provider: FakeLlmProvider | None = None,
    settings: Settings | None = None,
    evidence_text: str | None = "TimeoutError: the Pay button was not visible",
    **settings_overrides: Any,
) -> tuple[PipelineHarness, InMemoryWorkflowStore, UUID]:
    resolved_settings = settings or make_settings(**settings_overrides)
    store = InMemoryWorkflowStore()
    pipeline = build_pipeline(store, resolved_settings, provider=provider)
    execution_id = await seed_execution(store)
    if evidence_text is not None:
        await add_evidence(pipeline, execution_id, text=evidence_text)
    return pipeline, store, execution_id


async def test_classification_cites_evidence_and_routes_to_investigation() -> None:
    pipeline, store, execution_id = await build_harness(
        evidence_text="TimeoutError: password=supersecret customer jane.doe@example.com"
    )

    result = await pipeline.classification.classify(execution_id)

    assert result.decision.auto_investigate is True
    assert result.assessment.category is FailureCategory.APPLICATION_BUG
    assert result.assessment.evidence
    execution = store.executions[execution_id]
    assert execution.failure_category is FailureCategory.APPLICATION_BUG
    assert execution.confidence == pytest.approx(0.9)

    audit = next(draft for draft in store.audits if draft.action == "classification.completed")
    assert "supersecret" not in str(audit.metadata)
    assert "jane.doe@example.com" not in str(audit.metadata)
    assert len(str(audit.metadata["summary_hash"])) == 64

    submitted = pipeline.provider.requests[0].user_prompt
    assert "supersecret" not in submitted
    assert "jane.doe@example.com" not in submitted
    assert "[REDACTED:" in submitted


async def test_unknown_category_escalates_to_human_review() -> None:
    pipeline, _, execution_id = await build_harness(
        provider=FakeLlmProvider(category="unknown"),
    )

    result = await pipeline.classification.classify(execution_id)

    assert result.decision.auto_investigate is False
    assert result.assessment.category is FailureCategory.UNKNOWN
    assert "unknown" in result.decision.reason


async def test_security_related_category_always_escalates() -> None:
    pipeline, _, execution_id = await build_harness(
        provider=FakeLlmProvider(category="security_related", confidence=0.99),
    )

    result = await pipeline.classification.classify(execution_id)

    assert result.decision.auto_investigate is False
    assert result.assessment.category is FailureCategory.SECURITY_RELATED
    assert "security" in result.decision.reason


async def test_non_unknown_classification_without_evidence_is_rejected() -> None:
    provider = FakeLlmProvider(
        responses=[
            classification_json(
                category="application_bug",
                evidence_ids=(),
                confidence=0.99,
                requires_human_investigation=False,
            )
        ]
    )
    pipeline, store, execution_id = await build_harness(provider=provider)

    with pytest.raises(LlmOutputError):
        await pipeline.classification.classify(execution_id)

    assert store.executions[execution_id].failure_category is None
    assert "classification.inconclusive" in store.audit_actions(execution_id)


async def test_low_confidence_escalates_to_human_review() -> None:
    pipeline, _, execution_id = await build_harness(
        provider=FakeLlmProvider(category="application_bug", confidence=0.4),
    )

    result = await pipeline.classification.classify(execution_id)

    assert result.decision.auto_investigate is False
    assert "confidence" in result.decision.reason


async def test_hallucinated_evidence_id_is_rejected_and_audited() -> None:
    provider = FakeLlmProvider(
        responses=[classification_json(evidence_ids=("not-in-this-execution",))]
    )
    pipeline, store, execution_id = await build_harness(provider=provider)

    with pytest.raises(ClassificationValidationError):
        await pipeline.classification.classify(execution_id)

    assert store.executions[execution_id].failure_category is None
    assert "classification.inconclusive" in store.audit_actions(execution_id)


async def test_no_evidence_returns_unknown_without_calling_the_model() -> None:
    pipeline, store, execution_id = await build_harness(evidence_text=None)

    result = await pipeline.classification.classify(execution_id)

    assert pipeline.provider.requests == []
    assert result.assessment.category is FailureCategory.UNKNOWN
    assert result.decision.auto_investigate is False
    assert store.executions[execution_id].failure_category is FailureCategory.UNKNOWN
    audit = next(draft for draft in store.audits if draft.action == "classification.completed")
    assert audit.metadata["reason"] == "insufficient_evidence"


async def test_model_outage_is_audited_and_raised() -> None:
    provider = FakeLlmProvider(responses=[LlmUnavailableError("provider down")])
    pipeline, store, execution_id = await build_harness(provider=provider)

    with pytest.raises(LlmUnavailableError):
        await pipeline.classification.classify(execution_id)

    assert store.executions[execution_id].failure_category is None
    assert "classification.inconclusive" in store.audit_actions(execution_id)


async def test_model_text_is_redacted_before_persistence_and_audit() -> None:
    pipeline, store, execution_id = await build_harness(evidence_text=None)
    record = await add_evidence(
        pipeline,
        execution_id,
        text="TimeoutError: the Pay button was not visible",
    )
    payload = json.loads(classification_json(evidence_ids=(str(record.id),)))
    payload["summary"] = "Observed password=supersecret for jane.doe@example.com"
    payload["recommended_next_action"] = "Contact jane.doe@example.com"
    pipeline.provider.push(json.dumps(payload))

    result = await pipeline.classification.classify(execution_id)

    assert "supersecret" not in result.assessment.summary
    assert "jane.doe@example.com" not in result.assessment.summary
    assert "supersecret" not in str(store.audits)
    assert "jane.doe@example.com" not in str(store.audits)


async def test_expired_and_binary_evidence_are_ignored() -> None:
    pipeline, _, execution_id = await build_harness(evidence_text=None)
    await add_evidence(
        pipeline,
        execution_id,
        text="expired secret password=supersecret",
        expires_at=datetime.now(UTC) - timedelta(days=1),
    )
    await add_evidence(
        pipeline,
        execution_id,
        text="PK\x03\x04binary",
        kind=EvidenceKind.TRACE,
    )

    result = await pipeline.classification.classify(execution_id)

    assert pipeline.provider.requests == []
    assert result.assessment.category is FailureCategory.UNKNOWN


async def test_corrupted_evidence_is_not_submitted() -> None:
    pipeline, _, execution_id = await build_harness(evidence_text=None)
    record = await add_evidence(
        pipeline,
        execution_id,
        text="TimeoutError: the Pay button was not visible",
    )
    pipeline.evidence.artifact_store.objects[record.storage_key] = b"tampered bytes"

    result = await pipeline.classification.classify(execution_id)

    assert pipeline.provider.requests == []
    assert result.assessment.category is FailureCategory.UNKNOWN


async def test_evidence_is_bounded_and_marked_truncated() -> None:
    pipeline, _, execution_id = await build_harness(
        evidence_text="x" * 500,
        llm_max_evidence_chars_per_item=100,
        llm_max_evidence_chars_total=1_000,
    )

    await pipeline.classification.classify(execution_id)

    submitted = pipeline.provider.requests[0].user_prompt
    assert '"truncated":true' in submitted
    assert len(submitted) <= 10_000
