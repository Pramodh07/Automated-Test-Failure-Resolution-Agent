"""Ports: interfaces the application depends on, implemented by adapters."""

from test_resolution.ports.queue import FailureOutcome, JobQueue, QueueJob
from test_resolution.ports.repository import (
    CreationResult,
    ExecutionRecord,
    WorkflowStore,
)

__all__ = [
    "CreationResult",
    "ExecutionRecord",
    "FailureOutcome",
    "JobQueue",
    "QueueJob",
    "WorkflowStore",
]
