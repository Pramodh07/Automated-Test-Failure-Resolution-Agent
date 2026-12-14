"""Configuration and rules for deterministic validation suites.

A validation suite is a trusted, operator-configured command. The model never
chooses a command, and no shell is involved: the local runner executes an argv
array directly. The suite set must explicitly cover the mandatory security,
regression and previously-failing-test gates, so a generic agent cannot decide
that a financial control test is optional.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from test_resolution.domain.enums import ValidationGate, ValidationStatus

_SUITE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

#: Gates that must be covered by a mandatory suite before validation is enabled.
REQUIRED_MANDATORY_GATES: frozenset[ValidationGate] = frozenset(
    {
        ValidationGate.UNIT_TESTS,
        ValidationGate.PREVIOUSLY_FAILING_TEST,
        ValidationGate.REGRESSION,
        ValidationGate.SECURITY,
    }
)

#: Validation statuses that block PR creation when the suite is mandatory.
BLOCKING_STATUSES: frozenset[ValidationStatus] = frozenset(
    {
        ValidationStatus.FAILED,
        ValidationStatus.INCONCLUSIVE,
        ValidationStatus.ERROR,
        ValidationStatus.PENDING,
        ValidationStatus.RUNNING,
    }
)


class ValidationSuite(BaseModel):
    """One trusted command that must run inside the disposable sandbox."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=64)
    argv: tuple[str, ...] = Field(min_length=1, max_length=32)
    gate: ValidationGate = ValidationGate.UNIT_TESTS
    mandatory: bool = True
    timeout_seconds: float = Field(default=300.0, ge=1.0, le=3_600.0)

    @field_validator("name")
    @classmethod
    def _name_is_safe(cls, value: str) -> str:
        if not _SUITE_NAME.fullmatch(value):
            msg = "validation suite names must match ^[a-z0-9][a-z0-9._-]{0,63}$"
            raise ValueError(msg)
        return value

    @field_validator("argv")
    @classmethod
    def _argv_is_safe(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item for item in value):
            msg = "validation suite arguments must not be empty"
            raise ValueError(msg)
        if any("\x00" in item or "\n" in item or "\r" in item for item in value):
            msg = "validation suite arguments must not contain NUL or newline characters"
            raise ValueError(msg)
        if value[0].startswith("-"):
            msg = "the first validation argument must name an executable"
            raise ValueError(msg)
        return value

    @property
    def display_command(self) -> str:
        """Render the argv for PR descriptions without shell interpolation."""

        rendered = " ".join(argument.replace("`", "'") for argument in self.argv)
        return rendered[:1_000]


class ValidationSuiteSet(BaseModel):
    """The complete, ordered, reviewed validation plan for this deployment."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    suites: tuple[ValidationSuite, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def _names_are_unique(self) -> ValidationSuiteSet:
        names = [suite.name for suite in self.suites]
        if len(names) != len(set(names)):
            msg = "validation suite names must be unique"
            raise ValueError(msg)
        return self

    @property
    def mandatory_gates(self) -> frozenset[ValidationGate]:
        return frozenset(suite.gate for suite in self.suites if suite.mandatory)

    @property
    def missing_mandatory_gates(self) -> frozenset[ValidationGate]:
        return REQUIRED_MANDATORY_GATES - self.mandatory_gates

    def sorted_for_execution(self) -> tuple[ValidationSuite, ...]:
        """Run gates in a stable, reviewable order regardless of config order."""

        order: tuple[ValidationGate, ...] = (
            ValidationGate.STATIC_ANALYSIS,
            ValidationGate.TYPE_CHECK,
            ValidationGate.UNIT_TESTS,
            ValidationGate.PREVIOUSLY_FAILING_TEST,
            ValidationGate.REGRESSION,
            ValidationGate.SECURITY,
            ValidationGate.PATCH_APPLICATION,
            ValidationGate.POLICY,
            ValidationGate.SECRET_SCAN,
        )
        ranking = {gate: index for index, gate in enumerate(order)}
        return tuple(sorted(self.suites, key=lambda suite: (ranking[suite.gate], suite.name)))


def overall_validation_status(statuses: Iterable[ValidationStatus]) -> ValidationStatus:
    """Collapse suite statuses into one deterministic report status.

    A single blocking status fails the report. Missing results are inconclusive,
    never passing, so an empty or partial run cannot be mistaken for success.
    """

    resolved = tuple(statuses)
    if not resolved:
        return ValidationStatus.INCONCLUSIVE
    if any(status in {ValidationStatus.FAILED, ValidationStatus.ERROR} for status in resolved):
        return ValidationStatus.FAILED
    if any(
        status
        in {ValidationStatus.INCONCLUSIVE, ValidationStatus.PENDING, ValidationStatus.RUNNING}
        for status in resolved
    ):
        return ValidationStatus.INCONCLUSIVE
    return ValidationStatus.PASSED


def parse_validation_suites(raw: str) -> ValidationSuiteSet:
    """Parse the JSON suite plan, failing closed on any ambiguity."""

    if not raw.strip():
        msg = "VALIDATION_SUITES must contain a non-empty JSON array"
        raise ValueError(msg)
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as exc:
        msg = "VALIDATION_SUITES must be valid JSON"
        raise ValueError(msg) from exc

    if isinstance(decoded, dict):
        decoded = decoded.get("suites")
    if not isinstance(decoded, list):
        msg = "VALIDATION_SUITES must be a JSON array of suite objects"
        raise ValueError(msg)
    return ValidationSuiteSet(
        suites=tuple(ValidationSuite.model_validate(item) for item in decoded)
    )


class ValidationDisposition(StrEnum):
    """Human-readable outcome of the deterministic validation phase."""

    PASSED = "passed"
    FAILED = "failed"
    ESCALATED = "escalated"
