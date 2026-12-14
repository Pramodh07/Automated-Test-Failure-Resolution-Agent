"""Process composition root.

Wiring lives in one place so the HTTP app and the worker share the same
validated settings and adapter implementations. Tests inject fakes here instead
of reaching into module globals.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from test_resolution.adapters.artifacts.local import LocalArtifactSource
from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.database.evidence import SqlAlchemyEvidenceStore
from test_resolution.adapters.database.patches import SqlAlchemyPatchStore
from test_resolution.adapters.database.pull_requests import SqlAlchemyPullRequestStore
from test_resolution.adapters.database.repositories import SqlAlchemyWorkflowStore
from test_resolution.adapters.database.tool_invocations import SqlAlchemyToolInvocationStore
from test_resolution.adapters.database.validation import SqlAlchemyValidationRunStore
from test_resolution.adapters.git.github import GitHubPullRequestProvider
from test_resolution.adapters.git.gitlab import GitLabPullRequestProvider
from test_resolution.adapters.git.mock import MockPullRequestProvider
from test_resolution.adapters.llm.mock import DeterministicMockProvider
from test_resolution.adapters.llm.openai import OpenAIProvider
from test_resolution.adapters.mcp.local import LocalMcpClient
from test_resolution.adapters.queue.database import PostgresJobQueue
from test_resolution.adapters.sandbox.local import LocalSandbox
from test_resolution.adapters.storage.local import LocalArtifactStore
from test_resolution.adapters.storage.s3 import S3ArtifactStore
from test_resolution.adapters.validation.local import LocalValidationRunner
from test_resolution.application.classification import ClassificationService
from test_resolution.application.decisions import HumanDecisionService
from test_resolution.application.evidence import EvidenceService
from test_resolution.application.ingestion import IngestionService
from test_resolution.application.investigation import InvestigationService
from test_resolution.application.llm_gateway import LlmGateway
from test_resolution.application.patching import PatchService
from test_resolution.application.pull_requests import PullRequestService
from test_resolution.application.tools import ToolInvocationService
from test_resolution.application.validation import ValidationService
from test_resolution.application.workflow import TransitionService
from test_resolution.config.settings import Settings
from test_resolution.domain.tools import ToolRegistry, build_default_registry
from test_resolution.ports.artifacts import ArtifactSource, ArtifactStore
from test_resolution.ports.evidence import EvidenceStore
from test_resolution.ports.llm import LlmProvider
from test_resolution.ports.mcp import McpClient, ToolInvocationStore
from test_resolution.ports.patches import PatchStore
from test_resolution.ports.pull_requests import PullRequestProvider, PullRequestStore
from test_resolution.ports.queue import JobQueue
from test_resolution.ports.repository import WorkflowStore
from test_resolution.ports.sandbox import Sandbox
from test_resolution.ports.validation import ValidationRunner, ValidationRunStore


@dataclass(slots=True)
class Container:
    """Adapters and application services for one process."""

    settings: Settings
    database: Database
    workflow_store: WorkflowStore
    job_queue: JobQueue
    evidence_store: EvidenceStore
    artifact_store: ArtifactStore
    artifact_source: ArtifactSource
    llm_provider: LlmProvider
    llm_gateway: LlmGateway
    ingestion_service: IngestionService
    transition_service: TransitionService
    evidence_service: EvidenceService
    classification_service: ClassificationService
    tool_registry: ToolRegistry
    mcp_client: McpClient
    tool_invocation_store: ToolInvocationStore
    tool_service: ToolInvocationService
    investigation_service: InvestigationService
    patch_store: PatchStore
    sandbox: Sandbox
    patch_service: PatchService
    validation_run_store: ValidationRunStore | None = None
    validation_runner: ValidationRunner | None = None
    validation_service: ValidationService | None = None
    pull_request_store: PullRequestStore | None = None
    pull_request_provider: PullRequestProvider | None = None
    pull_request_service: PullRequestService | None = None
    human_decision_service: HumanDecisionService | None = None

    async def aclose(self) -> None:
        """Release provider connections and the database pool."""

        provider_close = getattr(self.llm_provider, "aclose", None)
        if provider_close is not None:
            await provider_close()
        mcp_close = getattr(self.mcp_client, "aclose", None)
        if mcp_close is not None:
            await mcp_close()
        provider_close = getattr(self.pull_request_provider, "aclose", None)
        if provider_close is not None:
            await provider_close()
        artifact_close = getattr(self.artifact_store, "aclose", None)
        if artifact_close is not None:
            await artifact_close()
        await self.database.dispose()


def _build_artifact_store(settings: Settings) -> ArtifactStore:
    if settings.object_storage_backend == "s3":
        return S3ArtifactStore(settings=settings)
    return LocalArtifactStore(settings.object_storage_root)


def _build_pull_request_provider(settings: Settings) -> PullRequestProvider:
    builders: dict[str, Callable[[], PullRequestProvider]] = {
        "mock": MockPullRequestProvider,
        "github": lambda: GitHubPullRequestProvider(settings=settings),
        "gitlab": lambda: GitLabPullRequestProvider(settings=settings),
    }
    return builders[settings.git_provider]()


def _build_llm_provider(settings: Settings) -> LlmProvider:
    if settings.llm_provider == "mock":
        return DeterministicMockProvider()
    if settings.llm_provider == "openai":
        return OpenAIProvider(settings=settings)
    msg = (
        "only the mock and OpenAI-compatible LLM providers are implemented; "
        "set LLM_PROVIDER=mock or openai"
    )
    raise ValueError(msg)


def build_container(settings: Settings, *, database: Database | None = None) -> Container:
    """Build the production adapter graph."""

    resolved_database = database or Database(settings.database_url)
    store = SqlAlchemyWorkflowStore(resolved_database)
    queue = PostgresJobQueue(resolved_database)
    evidence_store = SqlAlchemyEvidenceStore(resolved_database)
    artifact_store = _build_artifact_store(settings)
    artifact_source = LocalArtifactSource(settings.artifact_source_root)
    llm_provider = _build_llm_provider(settings)
    llm_gateway = LlmGateway(
        provider=llm_provider,
        budget_store=store,
        settings=settings,
    )
    tool_registry = build_default_registry(
        timeout_seconds=settings.mcp_timeout_seconds,
        max_response_bytes=settings.mcp_max_response_bytes,
    )
    mcp_client = LocalMcpClient(
        evidence_store=evidence_store,
        artifact_store=artifact_store,
        settings=settings,
        workflow_store=store,
    )
    tool_invocation_store = SqlAlchemyToolInvocationStore(resolved_database)
    tool_service = ToolInvocationService(
        registry=tool_registry,
        client=mcp_client,
        store=tool_invocation_store,
        audit_store=store,
        settings=settings,
    )
    patch_store = SqlAlchemyPatchStore(resolved_database)
    sandbox = LocalSandbox(settings=settings)
    patch_service = PatchService(
        store=store,
        patches=patch_store,
        artifact_store=artifact_store,
        sandbox=sandbox,
        settings=settings,
    )
    validation_run_store = SqlAlchemyValidationRunStore(resolved_database)
    validation_runner = LocalValidationRunner(
        settings=settings,
        artifact_store=artifact_store,
    )
    validation_service = ValidationService(
        store=store,
        patches=patch_store,
        validation_runs=validation_run_store,
        artifact_store=artifact_store,
        sandbox=sandbox,
        runner=validation_runner,
        settings=settings,
    )
    pull_request_store = SqlAlchemyPullRequestStore(resolved_database)
    pull_request_provider = _build_pull_request_provider(settings)
    pull_request_service = PullRequestService(
        store=store,
        patches=patch_store,
        validation_runs=validation_run_store,
        evidence_store=evidence_store,
        pull_requests=pull_request_store,
        provider=pull_request_provider,
        settings=settings,
    )
    human_decision_service = HumanDecisionService(store=store, settings=settings)
    return Container(
        settings=settings,
        database=resolved_database,
        workflow_store=store,
        job_queue=queue,
        evidence_store=evidence_store,
        artifact_store=artifact_store,
        artifact_source=artifact_source,
        llm_provider=llm_provider,
        llm_gateway=llm_gateway,
        ingestion_service=IngestionService(store=store, settings=settings),
        transition_service=TransitionService(store=store),
        evidence_service=EvidenceService(
            store=store,
            evidence_store=evidence_store,
            artifact_store=artifact_store,
            artifact_source=artifact_source,
            settings=settings,
        ),
        classification_service=ClassificationService(
            store=store,
            evidence_store=evidence_store,
            artifact_store=artifact_store,
            gateway=llm_gateway,
            settings=settings,
        ),
        tool_registry=tool_registry,
        mcp_client=mcp_client,
        tool_invocation_store=tool_invocation_store,
        tool_service=tool_service,
        investigation_service=InvestigationService(
            store=store,
            tools=tool_service,
            settings=settings,
        ),
        patch_store=patch_store,
        sandbox=sandbox,
        patch_service=patch_service,
        validation_run_store=validation_run_store,
        validation_runner=validation_runner,
        validation_service=validation_service,
        pull_request_store=pull_request_store,
        pull_request_provider=pull_request_provider,
        pull_request_service=pull_request_service,
        human_decision_service=human_decision_service,
    )
