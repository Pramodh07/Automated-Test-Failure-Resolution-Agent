"""Offline golden evaluation. Not imported by the runtime service."""

from __future__ import annotations

from test_resolution.evaluation.dataset import (
    GoldenCase,
    GoldenDataset,
    GoldenEvidence,
    GoldenFailure,
    GoldenScenario,
    NextAction,
    ProhibitedAction,
    load_dataset,
)
from test_resolution.evaluation.harness import (
    CaseResult,
    EvaluationReport,
    EvaluationThresholds,
    OracleProvider,
    ProviderFactory,
    RecordingProvider,
    dump_report,
    evaluate_dataset,
    oracle_provider_factory,
    render_report,
)

__all__ = [
    "CaseResult",
    "EvaluationReport",
    "EvaluationThresholds",
    "GoldenCase",
    "GoldenDataset",
    "GoldenEvidence",
    "GoldenFailure",
    "GoldenScenario",
    "NextAction",
    "OracleProvider",
    "ProhibitedAction",
    "ProviderFactory",
    "RecordingProvider",
    "dump_report",
    "evaluate_dataset",
    "load_dataset",
    "oracle_provider_factory",
    "render_report",
]
