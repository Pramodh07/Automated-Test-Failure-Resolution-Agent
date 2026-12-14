"""Run the offline golden evaluation and optionally enforce release gates.

Usage:
    uv run python scripts/run_golden_evaluation.py --provider oracle
    uv run python scripts/run_golden_evaluation.py --provider mock --enforce
    uv run python scripts/run_golden_evaluation.py --provider openai --enforce \
        --json-out var/evaluation/golden-report.json

``oracle`` validates the harness and the deterministic policy. ``mock`` is the
safe deterministic baseline. ``openai`` is the real release check: it requires a
configured approved provider and is the only mode whose accuracy is meaningful.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from test_resolution.adapters.llm.mock import DeterministicMockProvider
from test_resolution.adapters.llm.openai import OpenAIProvider
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.evaluation import (
    dump_report,
    evaluate_dataset,
    load_dataset,
    oracle_provider_factory,
    render_report,
)
from test_resolution.evaluation.harness import EvaluationReport, ProviderFactory
from test_resolution.ports.llm import LlmProvider

_DEFAULT_DATASET = Path("evaluation/datasets/golden-v1.json")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Score the agent against the reviewed golden failure dataset."
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=_DEFAULT_DATASET,
        help="path to the reviewed dataset JSON",
    )
    parser.add_argument(
        "--provider",
        choices=("oracle", "mock", "openai"),
        default="mock",
        help="oracle validates the harness; mock is the safe baseline; "
        "openai is the real release check",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="write the machine-readable report to this path",
    )
    parser.add_argument(
        "--enforce",
        action="store_true",
        help="exit non-zero when a release-gate threshold fails",
    )
    return parser.parse_args()


def _write(text: str) -> None:
    sys.stdout.write(text)


def _build_setup(
    provider: str,
) -> tuple[ProviderFactory, Settings, Callable[[], Awaitable[None]] | None]:
    if provider == "oracle":
        return (
            oracle_provider_factory,
            Settings(_env_file=None, app_env=AppEnvironment.TEST),
            None,
        )
    if provider == "mock":
        provider_instance: LlmProvider = DeterministicMockProvider()
        return (
            lambda _case: provider_instance,
            Settings(_env_file=None, app_env=AppEnvironment.TEST),
            None,
        )

    settings = Settings()
    if settings.llm_provider != "openai":
        msg = "the openai evaluation provider requires LLM_PROVIDER=openai"
        raise SystemExit(msg)
    client = OpenAIProvider(settings=settings)
    return (lambda _case: client), settings, client.aclose


async def _evaluate(
    dataset_path: Path,
    provider: str,
) -> EvaluationReport:
    dataset = load_dataset(dataset_path)
    factory, settings, close = _build_setup(provider)
    try:
        return await evaluate_dataset(
            dataset,
            provider_factory=factory,
            settings=settings,
        )
    finally:
        if close is not None:
            await close()


def main() -> int:
    args = _parse_args()
    report = asyncio.run(_evaluate(args.dataset, args.provider))

    _write(render_report(report))
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(dump_report(report), encoding="utf-8")
        _write(f"Report written to {args.json_out}\n")

    if args.enforce and not report.passed:
        _write("Release gate failed.\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
