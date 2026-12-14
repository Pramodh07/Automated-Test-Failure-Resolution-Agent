"""Unit tests for deterministic evidence redaction."""

from __future__ import annotations

import pytest

from test_resolution.domain.enums import RedactionStatus
from test_resolution.domain.redaction import Redactor


def test_bearer_and_basic_tokens_are_removed() -> None:
    redactor = Redactor()
    text = "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.signature\nProxy: Basic dXNlcjpwYXNz"

    result = redactor.redact_text(text)

    assert "eyJhbGci" not in result.text
    assert "dXNlcjpwYXNz" not in result.text
    assert result.status is RedactionStatus.REDACTED
    rules = {finding.rule for finding in result.findings}
    assert {"authorization_header", "basic_auth"} <= rules


def test_assignments_and_database_urls_are_redacted() -> None:
    redactor = Redactor()
    text = (
        "password=supersecret\n"
        "api_key: abcdef123456\n"
        "DATABASE_URL=postgresql+asyncpg://app:hunter2@db.internal:5432/payments\n"
    )

    result = redactor.redact_text(text)

    assert "supersecret" not in result.text
    assert "abcdef123456" not in result.text
    assert "hunter2" not in result.text
    assert "postgresql+asyncpg" not in result.text
    rules = {finding.rule for finding in result.findings}
    assert {"secret_assignment", "database_url"} <= rules


def test_private_keys_are_removed_entirely() -> None:
    redactor = Redactor()
    text = (
        "before\n"
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEA\n"
        "-----END RSA PRIVATE KEY-----\n"
        "after"
    )

    result = redactor.redact_text(text)

    assert "MIIEowIBAAKCAQEA" not in result.text
    assert "PRIVATE KEY" not in result.text
    assert result.text.startswith("before")
    assert result.text.endswith("after")


def test_customer_identifiers_are_redacted() -> None:
    redactor = Redactor()
    text = "customer jane.doe@example.com card 4111 1111 1111 1111 ssn 123-45-6789"

    result = redactor.redact_text(text)

    assert "jane.doe@example.com" not in result.text
    assert "4111" not in result.text
    assert "123-45-6789" not in result.text
    rules = {finding.rule for finding in result.findings}
    assert {"email", "card_number", "ssn"} <= rules


def test_invalid_card_like_number_is_not_redacted() -> None:
    redactor = Redactor()

    result = redactor.redact_text("order 4111 1111 1111 1112 shipped")

    assert "4111 1111 1111 1112" in result.text
    assert all(finding.rule != "card_number" for finding in result.findings)


def test_account_numbers_are_redacted() -> None:
    redactor = Redactor()

    result = redactor.redact_text("account number: 123456789012")

    assert "123456789012" not in result.text
    assert "account_number" in {finding.rule for finding in result.findings}


def test_github_and_cloud_tokens_are_redacted() -> None:
    redactor = Redactor()
    text = (
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789 "
        "AKIAIOSFODNN7EXAMPLE [REDACTED_STRIPE_KEY] "
        "xoxb-1234567890-abcdefghij"
    )

    result = redactor.redact_text(text)

    assert "ghp_" not in result.text
    assert "AKIAIOSFODNN7EXAMPLE" not in result.text
    assert "[REDACTED_STRIPE_KEY]" not in result.text
    assert "xoxb-" not in result.text


def test_redaction_is_idempotent() -> None:
    redactor = Redactor()
    first = redactor.redact_text("password=supersecret")
    second = redactor.redact_text(first.text)

    assert second.text == first.text
    assert second.findings == ()


def test_disabled_redactor_returns_not_required() -> None:
    redactor = Redactor(enabled=False)

    result = redactor.redact_text("password=supersecret")

    assert result.text == "password=supersecret"
    assert result.status is RedactionStatus.NOT_REQUIRED
    assert result.findings == ()
    assert result.changed is False


def test_json_redaction_walks_nested_values_and_is_canonical() -> None:
    redactor = Redactor()
    payload = {
        "b": ["token=abcdef123456", {"email": "user@example.com"}],
        "a": 1,
        "c": True,
    }

    result = redactor.redact_json(payload)

    assert result.text.startswith('{"a":1,"b":[')
    assert "abcdef123456" not in result.text
    assert "user@example.com" not in result.text
    assert result.findings
    assert result.status is RedactionStatus.REDACTED


def test_json_redaction_does_not_mutate_input() -> None:
    redactor = Redactor()
    payload = {"value": "password=supersecret"}

    redactor.redact_json(payload)

    assert payload == {"value": "password=supersecret"}


@pytest.mark.parametrize(
    "text",
    [
        "Playwright test failed waiting for selector",
        "Error: expect(received).toBeVisible()",
        "connect ECONNREFUSED 127.0.0.1:5432",
    ],
)
def test_ordinary_failure_messages_are_unchanged(text: str) -> None:
    result = Redactor().redact_text(text)

    assert result.text == text
    assert result.findings == ()
