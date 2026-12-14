"""Tamper-evident, resumable audit export for an approved SIEM.

The audit table is the system of record. This module produces bounded, ordered
batches of audit events for an external security information and event
management (SIEM) system without ever reading through the request path.

Design rules:

* **Bounded.** A batch has a hard maximum size and the runner has a hard maximum
  number of batches per invocation.
* **Resumable.** A checkpoint records the last exported ``(created_at, id)`` and
  the hash of the last emitted batch. Restarting resumes after that position.
* **Tamper-evident.** Every batch carries the hash of the previous batch and its
  own SHA-256, so a dropped, reordered or edited batch is detectable.
* **Fail closed.** Export refuses to emit a batch when a redaction rule matches
  the serialized payload. A SIEM feed is not a place to discover a secret leak.
* **Append only.** The file sink never rewrites or truncates an existing feed.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from test_resolution.domain.hashing import canonical_json, hash_payload
from test_resolution.domain.redaction import Redactor

EXPORT_SCHEMA_VERSION = "1.0"
MAX_EXPORT_BATCH_SIZE = 1_000
GENESIS_BATCH_HASH = "0" * 64


class AuditExportError(Exception):
    """Base class for audit export failures."""


class AuditExportLeakageError(AuditExportError):
    """The serialized batch matched a sensitive-data redaction rule."""


class AuditExportCheckpointError(AuditExportError):
    """A checkpoint or batch is out of order, tampered with, or inconsistent."""


class AuditExportRecord(BaseModel):
    """One exported audit event with its original hash-chain metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: UUID
    execution_id: UUID | None = None
    actor_type: str = Field(min_length=1, max_length=64)
    actor_id: str = Field(min_length=1, max_length=255)
    action: str = Field(min_length=1, max_length=128)
    decision: str | None = Field(default=None, max_length=64)
    metadata: dict[str, Any] = Field(default_factory=dict)
    previous_event_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    event_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _timestamp_is_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            msg = "audit export timestamps must be timezone-aware"
            raise ValueError(msg)
        return value

    @property
    def position(self) -> tuple[datetime, UUID]:
        return (self.created_at, self.id)


class AuditExportCheckpoint(BaseModel):
    """Durable position of the last successfully delivered batch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: str = EXPORT_SCHEMA_VERSION
    last_created_at: datetime | None = None
    last_event_id: UUID | None = None
    records_exported: int = Field(default=0, ge=0)
    batches_exported: int = Field(default=0, ge=0)
    chain_hash: str = Field(default=GENESIS_BATCH_HASH, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _position_pair_is_complete(self) -> AuditExportCheckpoint:
        if (self.last_created_at is None) != (self.last_event_id is None):
            msg = "checkpoint must record both last_created_at and last_event_id"
            raise ValueError(msg)
        if self.last_created_at is not None and (
            self.last_created_at.tzinfo is None or self.last_created_at.utcoffset() is None
        ):
            msg = "checkpoint timestamps must be timezone-aware"
            raise ValueError(msg)
        return self


class AuditExportBatch(BaseModel):
    """One signed-by-hash batch delivered to the SIEM."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: str = EXPORT_SCHEMA_VERSION
    batch_id: UUID
    generated_at: datetime
    previous_batch_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    records: tuple[AuditExportRecord, ...] = Field(min_length=1)
    batch_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("generated_at")
    @classmethod
    def _timestamp_is_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            msg = "audit export timestamps must be timezone-aware"
            raise ValueError(msg)
        return value

    def hashed_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "batch_id": str(self.batch_id),
            "generated_at": self.generated_at.astimezone(UTC).isoformat(),
            "previous_batch_hash": self.previous_batch_hash,
            "records": [record.model_dump(mode="json") for record in self.records],
        }

    def recompute_hash(self) -> str:
        return hash_payload(self.hashed_payload())


class AuditExportSource(Protocol):
    """Read audit records strictly after a checkpoint position."""

    async def fetch_after(
        self,
        checkpoint: AuditExportCheckpoint,
        *,
        limit: int,
    ) -> list[AuditExportRecord]: ...


class AuditExportSink(Protocol):
    """Deliver one batch to the approved destination."""

    async def write(self, batch: AuditExportBatch) -> None: ...


class CheckpointStore(Protocol):
    """Load and persist the export checkpoint."""

    async def load(self) -> AuditExportCheckpoint: ...

    async def save(self, checkpoint: AuditExportCheckpoint) -> None: ...


@dataclass(frozen=True, slots=True)
class AuditExportRun:
    """Outcome of one bounded export invocation."""

    checkpoint: AuditExportCheckpoint
    batches_written: int
    records_written: int


def _ensure_batch_size(limit: int) -> int:
    if not 1 <= limit <= MAX_EXPORT_BATCH_SIZE:
        msg = f"audit export batch size must be between 1 and {MAX_EXPORT_BATCH_SIZE}"
        raise AuditExportError(msg)
    return limit


def build_batch(
    records: Iterable[AuditExportRecord],
    *,
    previous_batch_hash: str,
    batch_id: UUID | None = None,
    generated_at: datetime | None = None,
) -> AuditExportBatch:
    """Build a deterministic, hash-chained batch from ordered records."""

    materialized = tuple(records)
    if not materialized:
        msg = "refusing to build an empty audit export batch"
        raise AuditExportError(msg)
    if len(materialized) > MAX_EXPORT_BATCH_SIZE:
        msg = f"audit export batch exceeds {MAX_EXPORT_BATCH_SIZE} records"
        raise AuditExportError(msg)
    seen: set[UUID] = set()
    previous: tuple[datetime, UUID] | None = None
    for record in materialized:
        if record.id in seen:
            msg = f"duplicate audit event in batch: {record.id}"
            raise AuditExportCheckpointError(msg)
        seen.add(record.id)
        if previous is not None and record.position <= previous:
            msg = "audit records must be strictly ordered by (created_at, id)"
            raise AuditExportCheckpointError(msg)
        previous = record.position

    draft = AuditExportBatch(
        batch_id=batch_id or uuid4(),
        generated_at=generated_at or datetime.now(UTC),
        previous_batch_hash=previous_batch_hash,
        records=materialized,
        batch_hash=GENESIS_BATCH_HASH,
    )
    return draft.model_copy(update={"batch_hash": draft.recompute_hash()})


def verify_batch(batch: AuditExportBatch) -> None:
    """Reject a batch whose contents no longer match its hash."""

    if not hmac.compare_digest(batch.recompute_hash(), batch.batch_hash):
        msg = f"audit export batch hash mismatch: {batch.batch_id}"
        raise AuditExportCheckpointError(msg)


def advance_checkpoint(
    checkpoint: AuditExportCheckpoint,
    batch: AuditExportBatch,
) -> AuditExportCheckpoint:
    """Validate a batch against the checkpoint and return the next position."""

    verify_batch(batch)
    if not hmac.compare_digest(batch.previous_batch_hash, checkpoint.chain_hash):
        msg = "audit export batch does not extend the checkpoint chain"
        raise AuditExportCheckpointError(msg)
    first = batch.records[0]
    last = batch.records[-1]
    if (
        checkpoint.last_created_at is not None
        and checkpoint.last_event_id is not None
        and first.position <= (checkpoint.last_created_at, checkpoint.last_event_id)
    ):
        msg = "audit export batch overlaps the checkpoint position"
        raise AuditExportCheckpointError(msg)
    return AuditExportCheckpoint(
        last_created_at=last.created_at,
        last_event_id=last.id,
        records_exported=checkpoint.records_exported + len(batch.records),
        batches_exported=checkpoint.batches_exported + 1,
        chain_hash=batch.batch_hash,
    )


def _iter_scalars(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from _iter_scalars(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _iter_scalars(item)
    elif value is not None:
        yield str(value)


def ensure_no_sensitive_data(batch: AuditExportBatch, *, redactor: Redactor | None = None) -> None:
    """Refuse to emit a batch that still matches an approved redaction rule.

    Audit metadata is already redacted before it is persisted. This second scan
    protects the export boundary itself: a serializer bug or a new secret shape
    cannot turn the SIEM feed into a leak.
    """

    scanner = redactor or Redactor(enabled=True)
    for record in batch.records:
        for text in _iter_scalars(record.metadata):
            if scanner.redact_text(text).changed:
                msg = f"audit export payload matched a redaction rule: event={record.id}"
                raise AuditExportLeakageError(msg)


class JsonlAuditExportSink:
    """Append-only JSON Lines sink for an approved collector or offline review."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    async def write(self, batch: AuditExportBatch) -> None:
        line = canonical_json(batch.model_dump(mode="json")) + "\n"
        await asyncio.to_thread(self._append, line)

    def _append(self, line: str) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            self._path,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT,
            0o600,
        )
        try:
            with os.fdopen(descriptor, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(descriptor)
            raise


class HttpAuditExportSink:
    """Bounded HTTP sink with an HMAC-signed request envelope.

    The signature covers ``<unix timestamp>.<raw body>`` using
    ``AUDIT_EXPORT_SIGNING_KEY``. The collector must reject stale timestamps,
    verify the signature in constant time and deduplicate ``Idempotency-Key``.
    """

    def __init__(
        self,
        *,
        url: str,
        signing_key: str,
        client: Any,
        allow_insecure_http: bool = False,
        timeout_seconds: float = 10.0,
    ) -> None:
        parsed = urlparse(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            msg = "audit export URL must be an http(s) URL without credentials, query or fragment"
            raise AuditExportError(msg)
        if parsed.scheme != "https" and not allow_insecure_http:
            msg = "audit export requires https unless explicitly allowed for local development"
            raise AuditExportError(msg)
        if not signing_key:
            msg = "audit export requires a signing key"
            raise AuditExportError(msg)
        self._url = url
        self._key = signing_key.encode("utf-8")
        self._client = client
        self._timeout = timeout_seconds

    @staticmethod
    def sign(signing_key: str, *, timestamp: int, body: bytes) -> str:
        material = f"{timestamp}.".encode() + body
        return hmac.new(signing_key.encode("utf-8"), material, sha256).hexdigest()

    async def write(self, batch: AuditExportBatch) -> None:
        body = canonical_json(batch.model_dump(mode="json")).encode("utf-8")
        timestamp = int(datetime.now(UTC).timestamp())
        signature = self.sign(self._key.decode("utf-8"), timestamp=timestamp, body=body)
        response = await self._client.post(
            self._url,
            content=body,
            headers={
                "content-type": "application/json",
                "idempotency-key": str(batch.batch_id),
                "x-audit-timestamp": str(timestamp),
                "x-audit-signature": signature,
            },
            timeout=self._timeout,
        )
        if response.status_code < 200 or response.status_code >= 300:
            msg = f"audit export collector rejected the batch ({response.status_code})"
            raise AuditExportError(msg)


class JsonCheckpointStore:
    """Atomic JSON checkpoint file used by the export script."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    async def load(self) -> AuditExportCheckpoint:
        return await asyncio.to_thread(self._read)

    async def save(self, checkpoint: AuditExportCheckpoint) -> None:
        await asyncio.to_thread(self._write, checkpoint)

    def _read(self) -> AuditExportCheckpoint:
        if not self._path.exists():
            return AuditExportCheckpoint()
        raw = self._path.read_text(encoding="utf-8")
        return AuditExportCheckpoint.model_validate_json(raw)

    def _write(self, checkpoint: AuditExportCheckpoint) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=self._path.parent, prefix=".checkpoint-")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(checkpoint.model_dump_json(indent=2))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise


async def export_pending(
    *,
    source: AuditExportSource,
    sink: AuditExportSink,
    checkpoints: CheckpointStore,
    batch_size: int = 200,
    max_batches: int = 20,
    clock: Callable[[], datetime] | None = None,
    batch_id_factory: Callable[[], UUID] = uuid4,
    redactor: Redactor | None = None,
) -> AuditExportRun:
    """Deliver up to ``max_batches`` pending batches and persist progress.

    The checkpoint is saved only after the sink accepts a batch. A crash after
    delivery but before the checkpoint write causes a duplicate delivery, which
    the collector deduplicates by ``Idempotency-Key``; a crash before delivery
    loses nothing because the checkpoint has not advanced.
    """

    limit = _ensure_batch_size(batch_size)
    if max_batches < 0:
        msg = "audit export max_batches must not be negative"
        raise AuditExportError(msg)
    now = clock or (lambda: datetime.now(UTC))
    checkpoint = await checkpoints.load()
    batches = 0
    records = 0
    for _ in range(max_batches):
        pending = await source.fetch_after(checkpoint, limit=limit)
        if not pending:
            break
        batch = build_batch(
            pending,
            previous_batch_hash=checkpoint.chain_hash,
            batch_id=batch_id_factory(),
            generated_at=now(),
        )
        ensure_no_sensitive_data(batch, redactor=redactor)
        next_checkpoint = advance_checkpoint(checkpoint, batch)
        await sink.write(batch)
        await checkpoints.save(next_checkpoint)
        checkpoint = next_checkpoint
        batches += 1
        records += len(batch.records)
    return AuditExportRun(
        checkpoint=checkpoint,
        batches_written=batches,
        records_written=records,
    )


def render_run(run: AuditExportRun) -> str:
    """Human-readable summary for operator logs and CI output."""

    position = (
        run.checkpoint.last_created_at.isoformat() if run.checkpoint.last_created_at else "empty"
    )
    return (
        f"audit export: batches={run.batches_written} records={run.records_written} "
        f"chain={run.checkpoint.chain_hash[:12]} position={position}"
    )
