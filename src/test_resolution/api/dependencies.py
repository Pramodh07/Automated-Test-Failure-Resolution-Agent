"""FastAPI dependency providers."""

from __future__ import annotations

import hmac
import secrets
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status

from test_resolution.adapters.database.engine import Database
from test_resolution.application.decisions import HumanDecisionService
from test_resolution.application.ingestion import IngestionService
from test_resolution.application.patching import PatchService
from test_resolution.application.pull_requests import PullRequestService
from test_resolution.application.validation import ValidationService
from test_resolution.composition import Container
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.human_auth import ReviewerAssertionError, verify_assertion
from test_resolution.ports.artifacts import ArtifactStore
from test_resolution.ports.evidence import EvidenceStore
from test_resolution.ports.repository import WorkflowStore


def get_container(request: Request) -> Container:
    container = getattr(request.app.state, "container", None)
    if not isinstance(container, Container):
        msg = "application container is not configured"
        raise RuntimeError(msg)
    return container


def get_app_settings(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        msg = "settings are not configured for this application instance"
        raise RuntimeError(msg)
    return settings


def get_database(request: Request) -> Database:
    """Return the process database handle, or fail closed if unconfigured."""

    database = getattr(request.app.state, "database", None)
    if not isinstance(database, Database):
        msg = "database is not configured for this application instance"
        raise RuntimeError(msg)
    return database


def get_ingestion_service(request: Request) -> IngestionService:
    return get_container(request).ingestion_service


def get_workflow_store(request: Request) -> WorkflowStore:
    return get_container(request).workflow_store


def get_evidence_store(request: Request) -> EvidenceStore:
    return get_container(request).evidence_store


def get_artifact_store(request: Request) -> ArtifactStore:
    return get_container(request).artifact_store


def get_patch_service(request: Request) -> PatchService:
    return get_container(request).patch_service


def get_validation_service(request: Request) -> ValidationService:
    service = get_container(request).validation_service
    if service is None:
        msg = "validation service is not configured"
        raise RuntimeError(msg)
    return service


def get_pull_request_service(request: Request) -> PullRequestService:
    service = get_container(request).pull_request_service
    if service is None:
        msg = "pull request service is not configured"
        raise RuntimeError(msg)
    return service


def get_human_decision_service(request: Request) -> HumanDecisionService:
    service = get_container(request).human_decision_service
    if service is None:
        msg = "human decision service is not configured"
        raise RuntimeError(msg)
    return service


def get_correlation_id(request: Request) -> str:
    state = request.scope.get("state") or {}
    correlation_id = state.get("correlation_id")
    if isinstance(correlation_id, str) and correlation_id:
        return correlation_id
    return secrets.token_hex(16)


def _require_bearer(request: Request, expected: str) -> None:
    if not expected:
        return
    header = request.headers.get("authorization", "")
    scheme, _, presented = header.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(presented, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )


def require_api_token(
    request: Request,
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> None:
    """Enforce the general bearer token when one is configured.

    Local development may leave the token empty; staging and production must
    set it at startup. Comparison is constant-time.
    """

    _require_bearer(request, settings.api_auth_token.get_secret_value())


def require_human_decision_token(
    request: Request,
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> None:
    """Enforce the dedicated human-decision credential.

    The general API token is never accepted for a human decision, and a
    deployment without a configured decision credential fails closed instead of
    treating an anonymous caller as a reviewer.
    """

    expected = settings.human_decision_token.get_secret_value()
    if not settings.human_decisions_enabled or not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="human decisions are not configured",
        )
    _require_bearer(request, expected)


def get_human_actor(
    request: Request,
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> str:
    """Verify the reviewer identity presented by the authenticating proxy.

    A signed assertion is mandatory whenever ``HUMAN_ASSERTION_SECRET`` is set,
    and staging/production always require it. The bare ``X-Human-Actor`` header
    is accepted only in local/test with no assertion secret configured, so a
    misconfigured deployment fails closed instead of trusting a caller-supplied
    string.
    """

    presented = request.headers.get("x-human-assertion", "").strip()
    secret = settings.human_assertion_secret.get_secret_value()
    if presented:
        try:
            assertion = verify_assertion(
                presented,
                secret=secret,
                issuer=settings.human_assertion_issuer,
                audience=settings.human_assertion_audience,
                required_role=settings.human_required_role,
                max_age_seconds=settings.human_assertion_max_age_seconds,
            )
        except ReviewerAssertionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="the presented reviewer assertion is not authorized",
            ) from exc
        request.state.human_actor = assertion.subject
        request.state.human_assertion_id = assertion.assertion_id
        return assertion.subject

    if secret or settings.app_env not in {AppEnvironment.LOCAL, AppEnvironment.TEST}:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="a signed reviewer assertion is required",
        )

    actor = request.headers.get("x-human-actor", "").strip()
    if not actor:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="a human actor identity is required",
        )
    return actor


def require_trusted_origin(
    request: Request,
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> None:
    """Reject a browser cross-origin decision request.

    Bearer credentials are not ambient like cookies, but a compromised browser
    extension or a same-site form can still attempt a cross-origin post. When an
    ``Origin`` header is present it must match the reviewed allowlist. Outside
    local/test the allowlist must be non-empty and configured at startup.
    """

    origin = request.headers.get("origin")
    if origin is None:
        return
    allowed = settings.human_allowed_origin_list
    if origin not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="the request origin is not trusted for human decisions",
        )


def require_evidence_token(
    request: Request,
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> None:
    """Enforce the evidence-reader credential.

    Evidence is more sensitive than workflow status, so a deployment may issue a
    dedicated token to the evidence-reader role. When it is not configured the
    general read token is accepted for local development; staging and production
    require a separate token at startup.
    """

    expected = (
        settings.api_evidence_read_token.get_secret_value()
        or settings.api_auth_token.get_secret_value()
    )
    _require_bearer(request, expected)
