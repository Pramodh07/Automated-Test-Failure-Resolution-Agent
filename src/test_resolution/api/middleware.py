"""Correlation-ID propagation, security headers and safe error responses."""

from __future__ import annotations

import re
import secrets
import time

import structlog
from opentelemetry.trace import SpanKind, Status, StatusCode
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from test_resolution.observability import (
    current_trace_ids,
    extract_trace_context,
    get_metrics,
    get_tracer,
)

logger = structlog.get_logger(__name__)

_CORRELATION_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_TOO_LARGE_DETAIL = "request body is too large"
_SKIP_TRACE_PATHS = frozenset({"/health/live", "/health/ready", "/metrics"})
_UUID_SEGMENT = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _normalize_path(path: str) -> str:
    """Replace UUID path segments and bound the total length for span attributes."""

    segments = []
    for segment in path.split("/"):
        segments.append("{id}" if _UUID_SEGMENT.fullmatch(segment) else segment[:64])
    return "/".join(segments)[:256]


def _request_carrier(scope: Scope) -> dict[str, str]:
    carrier: dict[str, str] = {}
    for raw_key, raw_value in scope.get("headers", []):
        try:
            carrier[raw_key.decode("latin-1").lower()] = raw_value.decode("latin-1")
        except UnicodeDecodeError:  # defensive: ASGI headers are latin-1 bytes
            continue
    return carrier


def _incoming_correlation_id(headers: Headers) -> str | None:
    raw = headers.get("x-correlation-id")
    if raw is not None and _CORRELATION_ID_PATTERN.fullmatch(raw):
        return raw
    return None


class RequestBodyLimitMiddleware:
    """Bound body bytes for a configured path prefix before body parsing.

    The JSON envelope escapes newlines, so the byte budget is larger than the
    raw diff limit. Buffering is capped at the limit and replayed to the app;
    anything larger is rejected with 413 without being parsed.
    """

    def __init__(self, app: ASGIApp, *, path_prefix: str, max_bytes: int) -> None:
        self.app = app
        self.path_prefix = path_prefix
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(self.path_prefix):
            await self.app(scope, receive, send)
            return

        declared = Headers(scope=scope).get("content-length")
        if declared is not None:
            try:
                if int(declared) > self.max_bytes:
                    await self._reject(scope, receive, send)
                    return
            except ValueError:
                await self._reject(scope, receive, send)
                return

        buffered: list[Message] = []
        received = 0
        more_body = True
        while more_body:
            message = await receive()
            buffered.append(message)
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            received += len(body)
            if received > self.max_bytes:
                await self._reject(scope, receive, send)
                return
            more_body = message.get("more_body", False)

        position = 0

        async def replay() -> Message:
            nonlocal position
            if position < len(buffered):
                message = buffered[position]
                position += 1
                return message
            return {"type": "http.request", "body": b"", "more_body": False}

        await self.app(scope, replay, send)

    async def _reject(self, scope: Scope, receive: Receive, send: Send) -> None:
        logger.warning("request_body_rejected", http_path=scope["path"])
        response = JSONResponse(status_code=413, content={"detail": _TOO_LARGE_DETAIL})
        await response(scope, receive, send)


class CorrelationIdMiddleware:
    """Pure-ASGI middleware: binds a correlation ID and never leaks errors."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        correlation_id = _incoming_correlation_id(headers) or secrets.token_hex(16)
        method = scope["method"]
        path = scope["path"]
        scope.setdefault("state", {})["correlation_id"] = correlation_id

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            correlation_id=correlation_id,
            http_method=method,
            http_path=path,
        )

        started_at = time.perf_counter()
        response_started = False
        status_code = 500

        async def send_with_headers(message: Message) -> None:
            nonlocal response_started, status_code
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                response_headers = MutableHeaders(scope=message)
                response_headers["X-Correlation-ID"] = correlation_id
                response_headers["X-Content-Type-Options"] = "nosniff"
                response_headers["X-Frame-Options"] = "DENY"
                response_headers["Referrer-Policy"] = "no-referrer"
                response_headers["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception as exc:  # last-resort boundary
            logger.exception(
                "unhandled_exception",
                error_type=type(exc).__name__,
            )
            if response_started:
                raise
            error_response = JSONResponse(
                status_code=500,
                content={
                    "detail": "Internal server error",
                    "correlation_id": correlation_id,
                },
            )
            await error_response(scope, receive, send_with_headers)
        finally:
            duration_ms = (time.perf_counter() - started_at) * 1000.0
            logger.info(
                "http_request_completed",
                status_code=status_code,
                duration_ms=round(duration_ms, 2),
            )
            structlog.contextvars.clear_contextvars()


class TracingMiddleware:
    """Create one server span per request and propagate W3C trace context.

    Health and metrics probes are skipped to keep operational noise out of the
    trace backend. Span names and metric labels use the matched route template
    where available, never the raw path, so they stay low-cardinality.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in _SKIP_TRACE_PATHS:
            await self.app(scope, receive, send)
            return

        method = scope["method"]
        normalized_path = _normalize_path(scope["path"])
        carrier = _request_carrier(scope)
        parent = extract_trace_context(carrier)
        started_at = time.perf_counter()
        status_code = 500
        recorded = False
        tracer = get_tracer()

        with tracer.start_as_current_span(
            f"{method} {normalized_path}",
            context=parent,
            kind=SpanKind.SERVER,
            attributes={
                "http.request.method": method,
                "url.path": normalized_path,
            },
            record_exception=False,
            set_status_on_exception=False,
        ) as current:
            trace_ids = current_trace_ids()
            if trace_ids is not None:
                structlog.contextvars.bind_contextvars(
                    trace_id=trace_ids[0],
                    span_id=trace_ids[1],
                )
            correlation_id = carrier.get("x-correlation-id")
            if correlation_id:
                current.set_attribute("app.correlation_id", correlation_id)

            def route_label() -> str:
                route = scope.get("route")
                route_path = getattr(route, "path", None)
                if isinstance(route_path, str) and route_path:
                    return route_path
                # An unmatched path is attacker-controlled; never use it as a
                # metric label or span name.
                return "unmatched"

            def record_http(status: int) -> None:
                nonlocal recorded
                if recorded:
                    return
                recorded = True
                get_metrics().record_http_request(
                    method=method,
                    route=route_label(),
                    status_code=status,
                    duration_seconds=time.perf_counter() - started_at,
                )

            async def send_with_tracing(message: Message) -> None:
                nonlocal status_code
                if message["type"] == "http.response.start":
                    status_code = int(message["status"])
                    current.set_attribute("http.response.status_code", status_code)
                    current.update_name(f"{method} {route_label()}")
                    if status_code >= 500:
                        current.set_status(Status(StatusCode.ERROR))
                    if trace_ids is not None:
                        headers = MutableHeaders(scope=message)
                        headers["X-Trace-ID"] = trace_ids[0]
                    record_http(status_code)
                await send(message)

            try:
                await self.app(scope, receive, send_with_tracing)
            except Exception as exc:
                current.record_exception(exc)
                current.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                record_http(500)
                logger.exception(
                    "unhandled_exception",
                    error_type=type(exc).__name__,
                    trace_id=trace_ids[0] if trace_ids else None,
                )
                raise
            finally:
                record_http(status_code)
