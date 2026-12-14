"""Evidence-grounded root-cause classification use case.

Only redacted, bounded text evidence is sent to the model. The returned
assessment is schema-validated by the gateway, checked against the execution's
own evidence IDs, redacted again before persistence, and routed by deterministic
policy. Model failure never mutates workflow state by itself: the worker turns it
into an audited human-review escalation.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog

from test_resolution.application.llm_gateway import LlmGateway, StructuredLlmResult
from test_resolution.config.settings import Settings
from test_resolution.domain.audit import AuditEventDraft
from test_resolution.domain.classification import (
    ClassificationDecision,
    decide_classification,
    ensure_citations_are_known,
)
from test_resolution.domain.enums import ActorType, FailureCategory, RedactionStatus
from test_resolution.domain.errors import (
    ClassificationValidationError,
    ExecutionNotFoundError,
    FailureEventMissingError,
    LlmError,
)
from test_resolution.domain.events import FailedTest, FailureEvent
from test_resolution.domain.evidence import is_text_kind
from test_resolution.domain.llm import (
    EvidenceExcerpt,
    build_classification_prompt,
)
from test_resolution.domain.models import EvidenceReference, RootCauseAssessment
from test_resolution.domain.redaction import RedactionFinding, Redactor
from test_resolution.observability import get_metrics
from test_resolution.ports.artifacts import ArtifactStore
from test_resolution.ports.evidence import EvidenceRecord, EvidenceStore
from test_resolution.ports.repository import WorkflowStore

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ClassificationResult:
    """Persisted classification plus its routing decision."""

    assessment: RootCauseAssessment
    decision: ClassificationDecision
    evidence_count: int
    llm: StructuredLlmResult | None


class ClassificationService:
    """Classify one failure from its redacted evidence."""

    def __init__(
        self,
        *,
        store: WorkflowStore,
        evidence_store: EvidenceStore,
        artifact_store: ArtifactStore,
        gateway: LlmGateway,
        settings: Settings,
        actor_id: str = "classifier",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._evidence_store = evidence_store
        self._artifact_store = artifact_store
        self._gateway = gateway
        self._settings = settings
        self._actor_id = actor_id
        self._clock = clock or (lambda: datetime.now(UTC))
        # Submission redaction is a hard control and is always enabled here,
        # even when local development disables evidence-storage redaction.
        self._redactor = Redactor(enabled=True)

    async def classify(self, execution_id: UUID) -> ClassificationResult:
        execution = await self._store.get_execution(execution_id)
        if execution is None:
            raise ExecutionNotFoundError
        event = await self._store.get_failure_event(execution_id)
        if event is None:
            raise FailureEventMissingError

        now = self._clock()
        records = await self._evidence_store.list_for_execution(execution_id)
        excerpts = await self._collect_excerpts(records, now=now)

        if not excerpts:
            assessment = RootCauseAssessment(
                category=FailureCategory.UNKNOWN,
                summary=(
                    "No redacted text evidence was available for this execution, "
                    "so a root cause cannot be established."
                ),
                confidence=0.0,
                evidence=[],
                alternative_hypotheses=[],
                recommended_next_action="Escalate the failure to a human investigator.",
                requires_human_investigation=True,
            )
            decision = decide_classification(
                assessment,
                min_confidence=self._settings.llm_min_confidence_for_investigation,
            )
            await self._persist_and_audit(
                execution_id,
                assessment,
                decision,
                evidence_count=0,
                llm=None,
                extra_metadata={"reason": "insufficient_evidence"},
                occurred_at=now,
            )
            return ClassificationResult(
                assessment=assessment,
                decision=decision,
                evidence_count=0,
                llm=None,
            )

        prompt = build_classification_prompt(self._redact_event(event), tuple(excerpts))
        try:
            llm = await self._gateway.classify(execution_id=execution_id, prompt=prompt)
            ensure_citations_are_known(llm.assessment, prompt.evidence_ids)
            assessment = self._redact_assessment(llm.assessment)
            decision = decide_classification(
                assessment,
                min_confidence=self._settings.llm_min_confidence_for_investigation,
            )
        except (LlmError, ClassificationValidationError) as exc:
            code = getattr(exc, "code", "invalid_classification")
            await self._audit(
                execution_id,
                action="classification.inconclusive",
                decision="escalated",
                metadata={
                    "code": code,
                    "error_type": type(exc).__name__,
                    "evidence_count": len(excerpts),
                    "prompt_version": prompt.prompt_version,
                },
                occurred_at=now,
            )
            raise

        await self._persist_and_audit(
            execution_id,
            assessment,
            decision,
            evidence_count=len(excerpts),
            llm=llm,
            extra_metadata=None,
            occurred_at=now,
        )
        return ClassificationResult(
            assessment=assessment,
            decision=decision,
            evidence_count=len(excerpts),
            llm=llm,
        )

    async def _collect_excerpts(
        self,
        records: list[EvidenceRecord],
        *,
        now: datetime,
    ) -> list[EvidenceExcerpt]:
        excerpts: list[EvidenceExcerpt] = []
        remaining = self._settings.llm_max_evidence_chars_total

        for record in records:
            if len(excerpts) >= self._settings.llm_max_evidence_items or remaining <= 0:
                break
            if not is_text_kind(record.kind):
                continue
            if record.redaction_status is RedactionStatus.FAILED:
                get_metrics().record_redaction_failure(kind=record.kind.value)
                continue
            if record.expires_at is not None and record.expires_at <= now:
                continue

            data = await self._artifact_store.get(record.storage_key)
            if data is None:
                continue
            if hashlib.sha256(data).hexdigest() != record.content_hash:
                # Never submit evidence whose bytes no longer match the recorded
                # provenance hash; a corrupted object is not trusted input.
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue

            redacted = self._redactor.redact_text(text)
            limit = min(self._settings.llm_max_evidence_chars_per_item, remaining)
            content = redacted.text[:limit]
            truncated = len(redacted.text) > limit
            excerpts.append(
                EvidenceExcerpt(
                    evidence_id=str(record.id),
                    kind=record.kind.value,
                    content=content,
                    truncated=truncated,
                )
            )
            remaining -= len(content)

        return excerpts

    def _redact_event(self, event: FailureEvent) -> FailureEvent:
        def clean(value: str) -> str:
            return self._redactor.redact_text(value).text

        failed_tests: list[FailedTest] = [
            failed.model_copy(
                update={
                    "test_id": clean(failed.test_id),
                    "file": clean(failed.file),
                    "project": clean(failed.project),
                    "error_type": clean(failed.error_type),
                    "error_summary": clean(failed.error_summary),
                }
            )
            for failed in event.failed_tests
        ]
        return event.model_copy(
            update={
                "repository": clean(event.repository),
                "commit_sha": clean(event.commit_sha),
                "branch": clean(event.branch),
                "environment": clean(event.environment),
                "failed_tests": failed_tests,
            }
        )

    def _redact_assessment(self, assessment: RootCauseAssessment) -> RootCauseAssessment:
        def clean(value: str) -> str:
            return self._redactor.redact_text(value).text

        references = [
            EvidenceReference(
                evidence_id=reference.evidence_id,
                reason=clean(reference.reason),
            )
            for reference in assessment.evidence
        ]
        return assessment.model_copy(
            update={
                "summary": clean(assessment.summary),
                "recommended_next_action": clean(assessment.recommended_next_action),
                "alternative_hypotheses": [
                    clean(hypothesis) for hypothesis in assessment.alternative_hypotheses
                ],
                "evidence": references,
            }
        )

    async def _persist_and_audit(
        self,
        execution_id: UUID,
        assessment: RootCauseAssessment,
        decision: ClassificationDecision,
        *,
        evidence_count: int,
        llm: StructuredLlmResult | None,
        extra_metadata: dict[str, Any] | None,
        occurred_at: datetime,
    ) -> None:
        updated = await self._store.set_classification(
            execution_id,
            category=assessment.category,
            confidence=assessment.confidence,
        )
        if updated is None:
            raise ExecutionNotFoundError

        get_metrics().record_failure_classification(
            category=assessment.category.value,
            auto_investigate=decision.auto_investigate,
        )
        metadata: dict[str, Any] = {
            "category": assessment.category.value,
            "confidence": assessment.confidence,
            "requires_human_investigation": assessment.requires_human_investigation,
            "auto_investigate": decision.auto_investigate,
            "decision_reason": decision.reason,
            "evidence_ids": [reference.evidence_id for reference in assessment.evidence],
            "evidence_count": evidence_count,
            "summary_hash": hashlib.sha256(assessment.summary.encode("utf-8")).hexdigest(),
            "next_action_hash": hashlib.sha256(
                assessment.recommended_next_action.encode("utf-8")
            ).hexdigest(),
        }
        if llm is not None:
            metadata.update(
                {
                    "prompt_version": llm.prompt_version,
                    "model": llm.model,
                    "attempts": llm.attempts,
                    "prompt_hash": llm.prompt_hash,
                    "response_hash": llm.response_hash,
                    "prompt_tokens": llm.prompt_tokens,
                    "completion_tokens": llm.completion_tokens,
                    "cost_usd": llm.cost_usd,
                    "redaction_findings": self._findings_to_dict(llm.redaction_findings),
                }
            )
        if extra_metadata:
            metadata.update(extra_metadata)

        await self._audit(
            execution_id,
            action="classification.completed",
            decision="investigate" if decision.auto_investigate else "human_review",
            metadata=metadata,
            occurred_at=occurred_at,
        )
        logger.info(
            "classification_completed",
            execution_id=str(execution_id),
            category=assessment.category.value,
            confidence=assessment.confidence,
            auto_investigate=decision.auto_investigate,
            evidence_count=evidence_count,
        )

    @staticmethod
    def _findings_to_dict(findings: tuple[RedactionFinding, ...]) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for finding in findings:
            counts[finding.rule] += finding.count
        return dict(sorted(counts.items()))

    async def _audit(
        self,
        execution_id: UUID,
        *,
        action: str,
        decision: str,
        metadata: dict[str, Any],
        occurred_at: datetime,
    ) -> None:
        await self._store.append_audit(
            AuditEventDraft(
                execution_id=execution_id,
                actor_type=ActorType.SERVICE,
                actor_id=self._actor_id,
                action=action,
                decision=decision,
                metadata=metadata,
                occurred_at=occurred_at,
            )
        )
