#!/usr/bin/env python3
"""Delete expired evidence objects and metadata.

Run from a trusted operator environment on a schedule (for example a Kubernetes
CronJob or a systemd timer). The service audits every deletion; this script only
drives the existing application use case.
"""

from __future__ import annotations

import asyncio

import structlog

from test_resolution.composition import build_container
from test_resolution.config.logging import configure_logging
from test_resolution.config.settings import get_settings

logger = structlog.get_logger(__name__)
_BATCH_SIZE = 100


async def main() -> None:
    settings = get_settings()
    configure_logging(
        log_level=settings.log_level.value,
        json_logs=settings.json_logs,
    )
    container = build_container(settings)
    total = 0
    try:
        while True:
            purged = await container.evidence_service.purge_expired(limit=_BATCH_SIZE)
            total += purged
            if purged < _BATCH_SIZE:
                break
        logger.info("evidence_retention_run_completed", purged=total)
    finally:
        await container.database.dispose()


if __name__ == "__main__":
    asyncio.run(main())
