"""Evidence collection use case.

The service resolves only opaque CI references, validates bytes, redacts before
persistence, stores content-addressed objects, records provenance and expiry, and
derives a stable failure signature. It never executes artifact content and never
places raw evidence in PostgreSQL or audit metadata.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import structlog

from test_resolution.adapters.playwright.report import (
    PlaywrightReport,
    extract_failures,
    parse_playwright_report,
)
from test_resolution.config.settings import Settings
from test_resolution.domain.audit import AuditEventDraft
from test_resolution.domain.enums import (
    ActorType,
    EvidenceClassification,
    EvidenceKind,
    RedactionStatus,
)
from test_resolution.domain.errors import (
    ArtifactNotFoundError,
    ArtifactSourceUnavailableError,
    EvidenceError,
    EvidenceValidationError,
    FailureEventMissingError,
)
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.evidence import (
    FailureObservation,
    artifact_reference_items,
    content_hash,
    detect_mime_type,
    ensure_artifact_size,
    ensure_total_size,
    expires_at,
    is_text_kind,
    storage_key_for,
    utcnow,
    validate_artifact_reference,
)
from test_resolution.domain.failure_signature import (
    FailureSignature,
    generate_failure_signature,
)
from test_resolution.domain.redaction import RedactionResult, Redactor
from test_resolution.ports.artifacts import ArtifactSource, ArtifactStore
from test_resolution.ports.evidence import EvidenceRecord, EvidenceStore
from test_resolution.ports.repository import WorkflowStore

logger = structlog.get_logger(__name__)

_SOURCE = "ci_artifact"


@dataclass(frozen=True, slots=True)
class EvidenceCollectionResult:
    """Summary of one idempotent evidence collection pass."""

    collected: tuple[EvidenceRecord, ...]
    skipped: tuple[str, ...]
    failure_signature: FailureSignature | None


class EvidenceService:
    """Collect, sanitize and persist evidence for one execution."""

    def __init__(
        self,
        *,
        store: WorkflowStore,
        evidence_store: EvidenceStore,
        artifact_store: ArtifactStore,
        artifact_source: ArtifactSource,
        settings: Settings,
        actor_id: str = "evidence-collector",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._evidence_store = evidence_store
        self._artifact_store = artifact_store
        self._artifact_source = artifact_source
        self._settings = settings
        self._actor_id = actor_id
        self._clock = clock or utcnow
        self._redactor = Redactor(enabled=settings.redaction_enabled)

    async def collect(self, execution_id: UUID) -> EvidenceCollectionResult:
        execution = await self._store.get_execution(execution_id)
        if execution is None:
            msg = f"execution {execution_id} does not exist"
            raise EvidenceError(msg)
        event = await self._store.get_failure_event(execution_id)
        if event is None:
            raise FailureEventMissingError

        existing = await self._evidence_store.list_for_execution(execution_id)
        existing_keys = {(record.kind, record.source_reference) for record in existing}
        used_bytes = sum(record.size_bytes for record in existing)
        item_count = len(existing)

        now = self._clock()
        collected: list[EvidenceRecord] = []
        skipped: list[str] = []
        observations: list[FailureObservation] = []

        for kind, reference in artifact_reference_items(event.artifact_references):
            validate_artifact_reference(reference)
            if (kind, reference) in existing_keys:
                if kind is EvidenceKind.PLAYWRIGHT_REPORT:
                    await self._recover_report_observations(
                        execution_id,
                        existing,
                        observations,
                    )
                continue

            if item_count >= self._settings.max_evidence_items_per_execution:
                msg = "evidence item limit reached for this execution"
                raise EvidenceValidationError(msg, code="execution_item_limit")

            try:
                payload = await self._artifact_source.fetch(
                    reference,
                    max_bytes=self._settings.max_evidence_bytes,
                )
            except ArtifactNotFoundError:
                logger.warning(
                    "evidence_artifact_missing",
                    execution_id=str(execution_id),
                    kind=kind.value,
                    reference=reference,
                )
                skipped.append(reference)
                await self._audit(
                    execution_id,
                    action="evidence.missing",
                    decision="skipped",
                    metadata={"kind": kind.value, "source_reference": reference},
                    occurred_at=now,
                )
                continue
            except ArtifactSourceUnavailableError:
                raise
            except EvidenceValidationError:
                raise

            ensure_artifact_size(
                kind=kind,
                size=len(payload.data),
                max_bytes=self._settings.max_evidence_bytes,
            )
            ensure_total_size(
                current_bytes=used_bytes,
                new_bytes=len(payload.data),
                max_bytes=self._settings.max_evidence_bytes_per_execution,
            )
            mime_type = detect_mime_type(kind=kind, data=payload.data)

            if is_text_kind(kind):
                if kind is EvidenceKind.PLAYWRIGHT_REPORT:
                    # Bound nesting and node count before redaction recurses.
                    report = parse_playwright_report(
                        payload.data,
                        max_bytes=self._settings.max_evidence_bytes,
                    )
                    observations.extend(extract_failures(report))
                stored, redaction = self._sanitize_text(kind, payload.data)
                classification = EvidenceClassification.CONFIDENTIAL
            else:
                stored = payload.data
                redaction = RedactionResult(
                    text="",
                    findings=(),
                    status=RedactionStatus.NOT_REQUIRED,
                )
                classification = EvidenceClassification.RESTRICTED

            digest = content_hash(stored)
            key = storage_key_for(
                execution_id=execution_id,
                kind=kind,
                content_hash=digest,
            )
            await self._artifact_store.put(key, stored, content_type=mime_type)

            expiry = expires_at(
                now=now,
                retention_days=self._settings.evidence_retention_days,
            )
            record = EvidenceRecord(
                id=uuid4(),
                execution_id=execution_id,
                kind=kind,
                storage_key=key,
                content_hash=digest,
                source=_SOURCE,
                source_reference=reference,
                mime_type=mime_type,
                size_bytes=len(stored),
                redaction_status=redaction.status,
                classification=classification,
                created_at=now,
                expires_at=expiry,
            )
            persisted = await self._evidence_store.add(record)
            collected.append(persisted)
            used_bytes += persisted.size_bytes
            item_count += 1

            await self._audit(
                execution_id,
                action="evidence.collected",
                decision=redaction.status.value,
                metadata={
                    "evidence_id": str(persisted.id),
                    "kind": kind.value,
                    "content_hash": persisted.content_hash,
                    "size_bytes": persisted.size_bytes,
                    "mime_type": persisted.mime_type,
                    "source": persisted.source,
                    "source_reference": persisted.source_reference,
                    "redaction_status": persisted.redaction_status.value,
                    "classification": persisted.classification.value,
                    "expires_at": persisted.expires_at.isoformat()
                    if persisted.expires_at
                    else None,
                    "redaction_findings": {
                        finding.rule: finding.count for finding in redaction.findings
                    },
                },
                occurred_at=now,
            )

        signature = self._signature_for(event, observations)
        if signature is not None and signature.digest != execution.failure_signature:
            await self._store.set_failure_signature(execution_id, signature.digest)
            await self._audit(
                execution_id,
                action="evidence.signature_generated",
                decision="recorded",
                metadata={
                    "signature": signature.digest,
                    "error_type": signature.error_type,
                    "project": signature.project,
                },
                occurred_at=now,
            )

        if collected or not existing:
            await self._audit(
                execution_id,
                action="evidence.collection_completed",
                decision="succeeded",
                metadata={
                    "collected": len(collected),
                    "skipped": len(skipped),
                    "failure_signature": signature.digest if signature else None,
                },
                occurred_at=now,
            )

        logger.info(
            "evidence_collected",
            execution_id=str(execution_id),
            collected=len(collected),
            skipped=len(skipped),
            signature=signature.digest if signature else None,
        )
        return EvidenceCollectionResult(
            collected=tuple(collected),
            skipped=tuple(skipped),
            failure_signature=signature,
        )

    async def purge_expired(self, *, limit: int = 100) -> int:
        """Delete expired objects and metadata, auditing each deletion."""

        now = self._clock()
        expired = await self._evidence_store.list_expired(now=now, limit=limit)
        for record in expired:
            await self._artifact_store.delete(record.storage_key)
            await self._evidence_store.delete(record.id)
            await self._audit(
                record.execution_id,
                action="evidence.expired",
                decision="deleted",
                metadata={
                    "evidence_id": str(record.id),
                    "kind": record.kind.value,
                    "content_hash": record.content_hash,
                },
                occurred_at=now,
            )
        if expired:
            logger.info("evidence_purged", count=len(expired))
        return len(expired)

    def _sanitize_text(
        self,
        kind: EvidenceKind,
        data: bytes,
    ) -> tuple[bytes, RedactionResult]:
        text = data.decode("utf-8")
        if kind is EvidenceKind.PLAYWRIGHT_REPORT:
            try:
                raw: Any = json.loads(text)
            except json.JSONDecodeError as exc:  # pragma: no cover - parser rejects first
                msg = "playwright report is not valid JSON"
                raise EvidenceValidationError(msg, code="invalid_report") from exc
            result = self._redactor.redact_json(raw)
        else:
            result = self._redactor.redact_text(text)
        return result.text.encode("utf-8"), result

    async def _recover_report_observations(
        self,
        execution_id: UUID,
        existing: list[EvidenceRecord],
        observations: list[FailureObservation],
    ) -> None:
        report = next(
            (record for record in existing if record.kind is EvidenceKind.PLAYWRIGHT_REPORT),
            None,
        )
        if report is None:
            return
        data = await self._artifact_store.get(report.storage_key)
        if data is None:
            return
        try:
            parsed: PlaywrightReport = parse_playwright_report(
                data,
                max_bytes=self._settings.max_evidence_bytes,
            )
        except EvidenceValidationError:
            return
        observations.extend(extract_failures(parsed))

    def _signature_for(
        self,
        event: FailureEvent,
        observations: list[FailureObservation],
    ) -> FailureSignature | None:
        if observations:
            failed = event.failed_tests[0]
            selected = next(
                (
                    observation
                    for observation in observations
                    if self._observations_match(observation, failed.test_id, failed.project)
                ),
                observations[0],
            )
            return generate_failure_signature(self._redact_observation(selected))
        if not event.failed_tests:
            return None
        failed = event.failed_tests[0]
        return generate_failure_signature(
            self._redact_observation(
                FailureObservation(
                    test_id=failed.test_id,
                    file=failed.file,
                    project=failed.project,
                    retry=failed.retry,
                    error_type=failed.error_type,
                    error_message=failed.error_summary,
                    stack=None,
                )
            )
        )

    def _redact_observation(self, observation: FailureObservation) -> FailureObservation:
        """Remove sensitive values before a signature or audit is persisted.

        Every string field can be influenced by an untrusted report, including
        the error type and project name. Redact them all so no artifact can
        smuggle a credential into the audit chain through a non-message field.
        """

        def clean(value: str) -> str:
            return self._redactor.redact_text(value).text

        return replace(
            observation,
            test_id=clean(observation.test_id),
            file=clean(observation.file),
            project=clean(observation.project),
            error_type=clean(observation.error_type),
            error_message=clean(observation.error_message),
            stack=clean(observation.stack) if observation.stack is not None else None,
        )

    @staticmethod
    def _observations_match(
        observation: FailureObservation,
        test_id: str,
        project: str,
    ) -> bool:
        if observation.project != project:
            return False
        if observation.test_id == test_id:
            return True
        return observation.test_id.rsplit("::", 1)[-1] == test_id.rsplit("::", 1)[-1]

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
