"""Audit export: ordering, resumability, leakage and signature tests."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from test_resolution.domain.hashing import hash_payload
from test_resolution.operations.audit_export import (
    GENESIS_BATCH_HASH,
    AuditExportCheckpoint,
    AuditExportCheckpointError,
    AuditExportError,
    AuditExportLeakageError,
    AuditExportRecord,
    HttpAuditExportSink,
    JsonCheckpointStore,
    JsonlAuditExportSink,
    advance_checkpoint,
    build_batch,
    ensure_no_sensitive_data,
    export_pending,
    verify_batch,
)

_BASE = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def _record(
    offset: int = 0,
    *,
    event_id: UUID | None = None,
    metadata: dict[str, object] | None = None,
) -> AuditExportRecord:
    return AuditExportRecord(
        id=event_id or uuid4(),
        execution_id=uuid4(),
        actor_type="human",
        actor_id="reviewer@example.test",
        action="human.decision_recorded",
        decision="approve",
        metadata=metadata or {"rationale_hash": "a" * 64},
        previous_event_hash=None,
        event_hash=hash_payload({"offset": offset, "id": str(event_id)}),
        created_at=_BASE + timedelta(seconds=offset),
    )


class _Source:
    def __init__(self, records: list[AuditExportRecord]) -> None:
        self.records = records
        self.calls = 0

    async def fetch_after(
        self,
        checkpoint: AuditExportCheckpoint,
        *,
        limit: int,
    ) -> list[AuditExportRecord]:
        self.calls += 1
        if checkpoint.last_created_at is None or checkpoint.last_event_id is None:
            pending = self.records
        else:
            pending = [
                record
                for record in self.records
                if record.position > (checkpoint.last_created_at, checkpoint.last_event_id)
            ]
        return pending[:limit]


class _Sink:
    def __init__(self, fail_on: int | None = None) -> None:
        self.batches: list[object] = []
        self.fail_on = fail_on

    async def write(self, batch: object) -> None:
        if self.fail_on is not None and len(self.batches) + 1 == self.fail_on:
            raise AuditExportError("collector unavailable")
        self.batches.append(batch)


class _Checkpoints:
    def __init__(self) -> None:
        self.value = AuditExportCheckpoint()
        self.saves = 0

    async def load(self) -> AuditExportCheckpoint:
        return self.value

    async def save(self, checkpoint: AuditExportCheckpoint) -> None:
        self.value = checkpoint
        self.saves += 1


def test_batch_hash_is_deterministic_and_verifiable() -> None:
    records = [_record(0), _record(1)]
    batch_id = uuid4()
    first = build_batch(
        records,
        previous_batch_hash=GENESIS_BATCH_HASH,
        batch_id=batch_id,
        generated_at=_BASE,
    )
    second = build_batch(
        records,
        previous_batch_hash=GENESIS_BATCH_HASH,
        batch_id=batch_id,
        generated_at=_BASE,
    )

    assert first.batch_hash == second.batch_hash
    verify_batch(first)


def test_batch_rejects_duplicate_events() -> None:
    record = _record(0)
    with pytest.raises(AuditExportCheckpointError, match="duplicate"):
        build_batch([record, record], previous_batch_hash=GENESIS_BATCH_HASH)


def test_batch_rejects_out_of_order_events() -> None:
    with pytest.raises(AuditExportCheckpointError, match="strictly ordered"):
        build_batch(
            [_record(2), _record(1)],
            previous_batch_hash=GENESIS_BATCH_HASH,
        )


def test_batch_rejects_an_empty_record_set() -> None:
    with pytest.raises(AuditExportError, match="empty"):
        build_batch([], previous_batch_hash=GENESIS_BATCH_HASH)


def test_verify_detects_tampering() -> None:
    batch = build_batch([_record(0)], previous_batch_hash=GENESIS_BATCH_HASH)
    tampered = batch.model_copy(
        update={"records": (_record(1),)},
    )

    with pytest.raises(AuditExportCheckpointError, match="hash mismatch"):
        verify_batch(tampered)


def test_advance_rejects_a_broken_chain() -> None:
    batch = build_batch([_record(0)], previous_batch_hash="b" * 64)

    with pytest.raises(AuditExportCheckpointError, match="chain"):
        advance_checkpoint(AuditExportCheckpoint(), batch)


def test_advance_rejects_overlapping_positions() -> None:
    record = _record(0)
    first = build_batch([record], previous_batch_hash=GENESIS_BATCH_HASH)
    checkpoint = advance_checkpoint(AuditExportCheckpoint(), first)
    overlapping = build_batch(
        [record],
        previous_batch_hash=checkpoint.chain_hash,
    )

    with pytest.raises(AuditExportCheckpointError, match="overlaps"):
        advance_checkpoint(checkpoint, overlapping)


async def test_export_writes_bounded_batches_and_advances_checkpoint() -> None:
    records = [_record(index) for index in range(5)]
    sink = _Sink()
    checkpoints = _Checkpoints()

    run = await export_pending(
        source=_Source(records),
        sink=sink,
        checkpoints=checkpoints,
        batch_size=2,
        max_batches=10,
        clock=lambda: _BASE,
    )

    assert len(sink.batches) == 3
    assert run.records_written == 5
    assert run.checkpoint.records_exported == 5
    assert checkpoints.saves == 3
    assert run.checkpoint.last_event_id == records[-1].id


async def test_export_stops_at_max_batches_without_losing_progress() -> None:
    records = [_record(index) for index in range(5)]
    sink = _Sink()
    checkpoints = _Checkpoints()

    run = await export_pending(
        source=_Source(records),
        sink=sink,
        checkpoints=checkpoints,
        batch_size=2,
        max_batches=1,
        clock=lambda: _BASE,
    )

    assert run.records_written == 2
    assert run.checkpoint.records_exported == 2
    follow_up = await export_pending(
        source=_Source(records),
        sink=sink,
        checkpoints=checkpoints,
        batch_size=2,
        max_batches=10,
        clock=lambda: _BASE,
    )
    assert follow_up.records_written == 3
    assert checkpoints.value.records_exported == 5


async def test_export_does_not_advance_when_the_sink_fails() -> None:
    records = [_record(index) for index in range(4)]
    sink = _Sink(fail_on=2)
    checkpoints = _Checkpoints()

    with pytest.raises(AuditExportError, match="unavailable"):
        await export_pending(
            source=_Source(records),
            sink=sink,
            checkpoints=checkpoints,
            batch_size=2,
            max_batches=10,
            clock=lambda: _BASE,
        )

    assert checkpoints.value.records_exported == 2
    assert checkpoints.value.batches_exported == 1


async def test_export_with_no_pending_records_is_a_no_op() -> None:
    run = await export_pending(
        source=_Source([]),
        sink=_Sink(),
        checkpoints=_Checkpoints(),
        batch_size=10,
        max_batches=10,
    )

    assert run.batches_written == 0
    assert run.records_written == 0


@pytest.mark.parametrize("batch_size", [0, -1, 1_001])
async def test_export_rejects_an_unbounded_batch_size(batch_size: int) -> None:
    with pytest.raises(AuditExportError, match="batch size"):
        await export_pending(
            source=_Source([]),
            sink=_Sink(),
            checkpoints=_Checkpoints(),
            batch_size=batch_size,
            max_batches=1,
        )


def test_leakage_scan_refuses_a_secret_in_metadata() -> None:
    batch = build_batch(
        [_record(0, metadata={"detail": "password=hunter2"})],
        previous_batch_hash=GENESIS_BATCH_HASH,
    )

    with pytest.raises(AuditExportLeakageError, match="redaction rule"):
        ensure_no_sensitive_data(batch)


async def test_file_sink_appends_and_never_truncates(tmp_path: Path) -> None:
    sink = JsonlAuditExportSink(tmp_path / "audit.jsonl")
    first = build_batch([_record(0)], previous_batch_hash=GENESIS_BATCH_HASH)
    second = build_batch(
        [_record(1)],
        previous_batch_hash=first.batch_hash,
    )

    await sink.write(first)
    await sink.write(second)

    lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["batch_hash"] == first.batch_hash
    assert json.loads(lines[1])["previous_batch_hash"] == first.batch_hash


async def test_checkpoint_store_round_trips(tmp_path: Path) -> None:
    store = JsonCheckpointStore(tmp_path / "checkpoint.json")
    batch = build_batch([_record(0)], previous_batch_hash=GENESIS_BATCH_HASH)
    checkpoint = advance_checkpoint(await store.load(), batch)

    await store.save(checkpoint)

    assert await store.load() == checkpoint


async def test_checkpoint_store_defaults_to_genesis(tmp_path: Path) -> None:
    checkpoint = await JsonCheckpointStore(tmp_path / "missing.json").load()

    assert checkpoint.last_event_id is None
    assert checkpoint.chain_hash == GENESIS_BATCH_HASH


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _Client:
    def __init__(self, status_code: int = 204) -> None:
        self.calls: list[dict[str, object]] = []
        self.status_code = status_code

    async def post(self, url: str, **kwargs: object) -> _Response:
        self.calls.append({"url": url, **kwargs})
        return _Response(self.status_code)


async def test_http_sink_signs_the_exact_body_and_is_idempotent() -> None:
    client = _Client()
    sink = HttpAuditExportSink(
        url="https://siem.example.test/audit",
        signing_key="s" * 32,
        client=client,
    )
    batch = build_batch([_record(0)], previous_batch_hash=GENESIS_BATCH_HASH)

    await sink.write(batch)

    call = client.calls[0]
    body = call["content"]
    assert isinstance(body, bytes)
    headers = call["headers"]
    assert isinstance(headers, dict)
    timestamp = int(headers["x-audit-timestamp"])
    expected = HttpAuditExportSink.sign("s" * 32, timestamp=timestamp, body=body)
    assert headers["x-audit-signature"] == expected
    assert headers["idempotency-key"] == str(batch.batch_id)


def test_http_sink_requires_https_outside_local() -> None:
    with pytest.raises(AuditExportError, match="https"):
        HttpAuditExportSink(
            url="http://siem.example.test/audit",
            signing_key="s" * 32,
            client=_Client(),
        )


async def test_http_sink_rejects_a_failed_delivery() -> None:
    sink = HttpAuditExportSink(
        url="https://siem.example.test/audit",
        signing_key="s" * 32,
        client=_Client(status_code=500),
    )
    batch = build_batch([_record(0)], previous_batch_hash=GENESIS_BATCH_HASH)

    with pytest.raises(AuditExportError, match="rejected"):
        await sink.write(batch)


def test_http_sink_rejects_url_credentials() -> None:
    with pytest.raises(AuditExportError, match="credentials"):
        HttpAuditExportSink(
            url="https://user:pass@siem.example.test/audit",
            signing_key="s" * 32,
            client=_Client(),
        )
