"""Unit tests for stable failure signatures."""

from __future__ import annotations

from test_resolution.domain.evidence import FailureObservation
from test_resolution.domain.failure_signature import (
    extract_error_type,
    extract_locator,
    extract_stack_frame,
    generate_failure_signature,
    normalize_error_message,
)


def observation(**overrides: object) -> FailureObservation:
    values: dict[str, object] = {
        "test_id": "tests/checkout.spec.ts::checkout succeeds",
        "file": "tests/checkout.spec.ts",
        "project": "chromium",
        "retry": 0,
        "error_type": "TimeoutError",
        "error_message": (
            "TimeoutError: locator.click: Timeout 30000ms exceeded "
            "while waiting for getByRole('button', { name: 'Pay' })"
        ),
        "stack": (
            "at CheckoutPage.submit (/repo/tests/pages/checkout.ts:42:13)\n"
            "at tests/checkout.spec.ts:18:5"
        ),
    }
    values.update(overrides)
    return FailureObservation(**values)  # type: ignore[arg-type]


def test_signature_is_deterministic() -> None:
    first = generate_failure_signature(observation())
    second = generate_failure_signature(observation())

    assert first.digest == second.digest
    assert len(first.digest) == 64


def test_dynamic_values_do_not_change_the_digest() -> None:
    first = generate_failure_signature(
        observation(
            error_message=(
                "TimeoutError: request 3f0f8f2a-2b1c-4f3d-9e4a-6b7c8d9e0f12 failed "
                "at 2026-01-01T12:00:00Z after 1234567ms"
            )
        )
    )
    second = generate_failure_signature(
        observation(
            error_message=(
                "TimeoutError: request 11111111-2222-3333-4444-555555555555 failed "
                "at 2026-02-02T13:30:00Z after 7654321ms"
            )
        )
    )

    assert first.digest == second.digest
    assert "<uuid>" in first.normalized_message
    assert "<timestamp>" in first.normalized_message
    assert "<number>" in first.normalized_message


def test_stable_attributes_change_the_digest() -> None:
    base = generate_failure_signature(observation())

    assert generate_failure_signature(observation(project="firefox")).digest != base.digest
    assert generate_failure_signature(observation(test_id="other::test")).digest != base.digest
    assert (
        generate_failure_signature(observation(error_type="AssertionError")).digest != base.digest
    )


def test_signature_keeps_safe_metadata_only() -> None:
    signature = generate_failure_signature(observation())

    assert signature.test_id.startswith("tests/checkout.spec.ts::")
    assert signature.error_type == "TimeoutError"
    assert signature.project == "chromium"
    assert signature.locator is not None
    assert "getByRole" in signature.locator
    assert signature.stack_frame == "at CheckoutPage.submit (checkout.ts)"


def test_long_messages_are_truncated() -> None:
    signature = generate_failure_signature(observation(error_message="x" * 5_000))

    assert len(signature.normalized_message) == 500


def test_empty_message_gets_a_placeholder() -> None:
    assert normalize_error_message("   ") == "unknown failure"


def test_locator_and_stack_extraction_handle_absent_values() -> None:
    assert extract_locator("plain failure") is None
    assert extract_stack_frame(None) is None
    assert extract_stack_frame("no frames here") is None


def test_error_type_extraction() -> None:
    assert extract_error_type("TimeoutError: waiting") == "TimeoutError"
    assert extract_error_type("AssertionError: nope") == "AssertionError"
    assert extract_error_type("something odd") == "Error"
