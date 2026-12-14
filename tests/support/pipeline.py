"""Evidence + classification harness sharing one in-memory object store."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from test_resolution.adapters.sandbox.local import LocalSandbox
from test_resolution.application.classification import ClassificationService
from test_resolution.application.investigation import InvestigationService
from test_resolution.application.llm_gateway import LlmGateway
from test_resolution.application.patching import PatchService
from test_resolution.config.settings import Settings
from tests.support.evidence import EvidenceHarness, build_evidence_service
from tests.support.fakes import InMemoryPatchStore, InMemoryWorkflowStore
from tests.support.llm import FakeLlmProvider
from tests.support.mcp import FakeMcpClient, ToolHarness, build_tool_service


async def _no_sleep(seconds: float) -> None:
    del seconds


@dataclass(slots=True)
class PipelineHarness:
    evidence: EvidenceHarness
    provider: FakeLlmProvider
    gateway: LlmGateway
    classification: ClassificationService
    tool: ToolHarness
    investigation: InvestigationService
    patch_store: InMemoryPatchStore
    sandbox: LocalSandbox
    patch: PatchService


def build_pipeline(
    store: InMemoryWorkflowStore,
    settings: Settings,
    *,
    provider: FakeLlmProvider | None = None,
    evidence: EvidenceHarness | None = None,
    tool_client: FakeMcpClient | None = None,
    clock: datetime | None = None,
) -> PipelineHarness:
    resolved_evidence = evidence or build_evidence_service(store, settings)
    resolved_provider = provider or FakeLlmProvider()
    gateway = LlmGateway(
        provider=resolved_provider,
        budget_store=store,
        settings=settings,
        sleep=_no_sleep,
    )
    classification = ClassificationService(
        store=store,
        evidence_store=resolved_evidence.evidence_store,
        artifact_store=resolved_evidence.artifact_store,
        gateway=gateway,
        settings=settings,
        actor_id="classification-test",
        clock=(lambda: clock) if clock is not None else None,
    )
    tool = build_tool_service(store, settings, client=tool_client)
    investigation = InvestigationService(
        store=store,
        tools=tool.service,
        settings=settings,
        actor_id="investigation-test",
        clock=(lambda: clock) if clock is not None else None,
    )
    patch_store = InMemoryPatchStore()
    sandbox = LocalSandbox(settings=settings)
    patch = PatchService(
        store=store,
        patches=patch_store,
        artifact_store=resolved_evidence.artifact_store,
        sandbox=sandbox,
        settings=settings,
        clock=(lambda: clock) if clock is not None else None,
    )
    return PipelineHarness(
        evidence=resolved_evidence,
        provider=resolved_provider,
        gateway=gateway,
        classification=classification,
        tool=tool,
        investigation=investigation,
        patch_store=patch_store,
        sandbox=sandbox,
        patch=patch,
    )
