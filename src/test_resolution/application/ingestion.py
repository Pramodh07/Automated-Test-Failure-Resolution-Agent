"""Webhook ingestion use case.

The HTTP layer hands over raw bytes; this service owns authentication,
validation, allowlisting and idempotent persistence. It never performs an LLM
call or any long-running work inside the request path.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import structlog
from pydantic import ValidationError

from test_resolution.config.settings import Settings
from test_resolution.domain.enums import ExecutionState, JobStage
from test_resolution.domain.errors import DuplicateEventConflictError, InvalidEventError
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.policies import ensure_branch_allowed, ensure_repository_allowed
from test_resolution.domain.signature import verify_signature
from test_resolution.observability import current_trace_context
from test_resolution.ports.repository import WorkflowStore

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class IngestionResult:
    """Outcome returned to the HTTP layer."""

    execution_id: UUID
    status: ExecutionState
    duplicate: bool


class IngestionService:
    """Authenticate and durably accept one CI failure event."""

    def __init__(
        self,
        *,
        store: WorkflowStore,
        settings: Settings,
        actor_id: str = "ci-webhook",
    ) -> None:
        self._store = store
        self._settings = settings
        self._actor_id = actor_id

    async def ingest(
        self,
        *,
        body: bytes,
        timestamp: str | None,
        signature: str | None,
        correlation_id: str,
    ) -> IngestionResult:
        """Verify, validate and persist an event, returning its execution ID.

        Raises:
            WebhookSignatureError: authentication or replay protection failed.
            InvalidEventError: the payload is not a valid schema-version 1.0 event.
            RepositoryNotAllowedError: the repository is not allowlisted.
            DuplicateEventConflictError: the event ID was reused with new content.
        """

        verify_signature(
            secret=self._settings.ci_webhook_secret.get_secret_value(),
            timestamp=timestamp,
            signature=signature,
            body=body,
            tolerance_seconds=self._settings.ci_webhook_timestamp_tolerance_seconds,
        )

        event = self._parse_event(body)
        ensure_repository_allowed(
            event.repository,
            self._settings.git_allowed_repositories_list,
        )
        ensure_branch_allowed(
            event.branch,
            self._settings.git_allowed_branches_list,
        )

        result = await self._store.create_execution(
            event=event,
            correlation_id=correlation_id,
            actor_id=self._actor_id,
            job_stage=JobStage.VALIDATE_EVENT,
            max_attempts=self._settings.queue_max_attempts,
            trace_context=current_trace_context() or None,
        )

        if result.duplicate and result.payload_mismatch:
            logger.warning(
                "duplicate_event_payload_conflict",
                event_id=str(result.execution.event_id),
                repository=event.repository,
            )
            raise DuplicateEventConflictError

        logger.info(
            "failure_event_accepted",
            execution_id=str(result.execution.id),
            repository=event.repository,
            duplicate=result.duplicate,
        )
        return IngestionResult(
            execution_id=result.execution.id,
            status=result.execution.status,
            duplicate=result.duplicate,
        )

    @staticmethod
    def _parse_event(body: bytes) -> FailureEvent:
        try:
            return FailureEvent.model_validate_json(body)
        except ValidationError as exc:
            logger.warning("failure_event_rejected", reason="schema_validation")
            raise InvalidEventError from exc
