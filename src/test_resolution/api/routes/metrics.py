"""Prometheus scrape endpoint.

The endpoint exposes bounded operational metrics only. It never includes
execution identifiers, repository names, test names, prompts, evidence content or
credentials. Deployments must restrict it to the observability network with a
network policy or mTLS proxy; it is not part of the public API.

The API only serves metrics produced in its own process. ``queue_depth`` is
reported by the worker, which owns the consumer side of the queue, through its
dedicated listener; the scrape endpoint never queries the database and therefore
cannot be slowed down or failed by a database outage.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Response, status
from prometheus_client import CONTENT_TYPE_LATEST

from test_resolution.observability import get_observability

router = APIRouter(tags=["observability"])


@router.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    """Render the current Prometheus registry for an internal scraper."""

    observability = get_observability()
    if observability is None or not observability.metrics_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return Response(content=observability.render_metrics(), media_type=CONTENT_TYPE_LATEST)
