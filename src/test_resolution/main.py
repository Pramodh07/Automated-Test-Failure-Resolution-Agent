"""ASGI application factory.

Run locally with::

    uvicorn test_resolution.main:app --reload
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from test_resolution import __version__
from test_resolution.api.middleware import (
    CorrelationIdMiddleware,
    RequestBodyLimitMiddleware,
    TracingMiddleware,
)
from test_resolution.api.routes.decisions import router as decisions_router
from test_resolution.api.routes.evidence import router as evidence_router
from test_resolution.api.routes.executions import router as executions_router
from test_resolution.api.routes.health import router as health_router
from test_resolution.api.routes.ingestion import router as ingestion_router
from test_resolution.api.routes.metrics import router as metrics_router
from test_resolution.api.routes.patches import router as patches_router
from test_resolution.api.routes.pull_requests import router as pull_requests_router
from test_resolution.api.routes.validation import router as validation_router
from test_resolution.composition import Container, build_container
from test_resolution.config.logging import configure_logging
from test_resolution.config.settings import Settings, get_settings
from test_resolution.observability import ensure_observability

logger = structlog.get_logger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    container: Container | None = None,
) -> FastAPI:
    """Build the application with explicit, validated configuration."""

    resolved_settings = settings or (container.settings if container else get_settings())
    configure_logging(
        log_level=resolved_settings.log_level.value,
        json_logs=resolved_settings.json_logs,
    )

    app_container = container or build_container(resolved_settings)
    observability = ensure_observability(resolved_settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logger.info(
            "application_started",
            app_env=resolved_settings.app_env.value,
            version=__version__,
        )
        try:
            yield
        finally:
            await app_container.aclose()
            logger.info("application_stopped")

    docs_enabled = resolved_settings.api_docs_enabled
    application = FastAPI(
        title="Automated Test Failure Resolution Agent",
        version=__version__,
        description=(
            "Secure, auditable ingestion and workflow foundation for automated "
            "test failure investigation."
        ),
        docs_url="/docs" if docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs_enabled else None,
        lifespan=lifespan,
    )
    application.state.settings = resolved_settings
    application.state.container = app_container
    application.state.database = app_container.database
    application.state.observability = observability

    application.add_middleware(
        RequestBodyLimitMiddleware,
        path_prefix="/api/v1/executions",
        max_bytes=resolved_settings.max_patch_bytes * 2 + 65_536,
    )
    application.add_middleware(CorrelationIdMiddleware)
    # Outermost: the server span wraps correlation binding and body limiting.
    application.add_middleware(TracingMiddleware)
    application.include_router(metrics_router)
    application.include_router(health_router)
    application.include_router(ingestion_router)
    application.include_router(executions_router)
    application.include_router(evidence_router)
    application.include_router(patches_router)
    application.include_router(validation_router)
    application.include_router(pull_requests_router)
    application.include_router(decisions_router)

    return application


app = create_app()
