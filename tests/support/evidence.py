"""Evidence-service test harness built from in-memory ports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from test_resolution.application.evidence import EvidenceService
from test_resolution.config.settings import Settings
from test_resolution.ports.repository import WorkflowStore
from tests.support.fakes import (
    InMemoryArtifactSource,
    InMemoryArtifactStore,
    InMemoryEvidenceStore,
)


@dataclass(slots=True)
class EvidenceHarness:
    service: EvidenceService
    evidence_store: InMemoryEvidenceStore
    artifact_store: InMemoryArtifactStore
    artifact_source: InMemoryArtifactSource


def build_evidence_service(
    store: WorkflowStore,
    settings: Settings,
    *,
    artifact_source: InMemoryArtifactSource | None = None,
    clock: datetime | None = None,
) -> EvidenceHarness:
    evidence_store = InMemoryEvidenceStore()
    artifact_store = InMemoryArtifactStore()
    source = artifact_source or InMemoryArtifactSource()
    service = EvidenceService(
        store=store,
        evidence_store=evidence_store,
        artifact_store=artifact_store,
        artifact_source=source,
        settings=settings,
        actor_id="evidence-test",
        clock=(lambda: clock) if clock is not None else None,
    )
    return EvidenceHarness(
        service=service,
        evidence_store=evidence_store,
        artifact_store=artifact_store,
        artifact_source=source,
    )
