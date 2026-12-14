"""Deterministic redaction of secrets and sensitive values in evidence.

The pipeline runs before bytes are persisted and therefore before any future
model submission. Rules are intentionally conservative: a false positive costs
context, a false negative can leak regulated data. Replacements are stable and
contain no part of the original value.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from test_resolution.domain.enums import RedactionStatus

Replacement = str | Callable[[re.Match[str]], str]

_REDACTED = "[REDACTED:{rule}]"


@dataclass(frozen=True, slots=True)
class RedactionFinding:
    rule: str
    count: int


@dataclass(frozen=True, slots=True)
class RedactionResult:
    text: str
    findings: tuple[RedactionFinding, ...]
    status: RedactionStatus

    @property
    def changed(self) -> bool:
        return bool(self.findings)


def _is_valid_card_number(candidate: str) -> bool:
    digits = re.sub(r"\D", "", candidate)
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    parity = len(digits) % 2
    for index, character in enumerate(digits):
        value = int(character)
        if index % 2 == parity:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _redact_card(match: re.Match[str]) -> str:
    candidate = match.group(0)
    if _is_valid_card_number(candidate):
        return _REDACTED.format(rule="card_number")
    return candidate


def _redact_assignment(match: re.Match[str]) -> str:
    key, separator, quote = match.group(1), match.group(2), match.group(3)
    return f"{key}{separator}{quote}{_REDACTED.format(rule='secret')}{quote}"


_RULES: tuple[tuple[str, re.Pattern[str], Replacement], ...] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----"
            r".{0,20000}?"
            r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----",
            re.DOTALL,
        ),
        _REDACTED.format(rule="private_key"),
    ),
    (
        "authorization_header",
        re.compile(r"(?im)^(authorization|proxy-authorization)\s*:\s*.*$"),
        lambda match: f"{match.group(1)}: {_REDACTED.format(rule='authorization_header')}",
    ),
    (
        "cookie_header",
        re.compile(r"(?im)^(set-cookie|cookie)\s*:\s*.*$"),
        lambda match: f"{match.group(1)}: {_REDACTED.format(rule='cookie_header')}",
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
        f"Bearer {_REDACTED.format(rule='bearer_token')}",
    ),
    (
        "basic_auth",
        re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=]{8,}"),
        f"Basic {_REDACTED.format(rule='basic_auth')}",
    ),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        _REDACTED.format(rule="jwt"),
    ),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        _REDACTED.format(rule="github_token"),
    ),
    (
        "aws_access_key",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        _REDACTED.format(rule="aws_access_key"),
    ),
    (
        "stripe_key",
        re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9]{12,}\b"),
        _REDACTED.format(rule="stripe_key"),
    ),
    (
        "slack_token",
        re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),
        _REDACTED.format(rule="slack_token"),
    ),
    (
        "database_url",
        re.compile(
            r"(?i)\b(?:postgres(?:ql)?(?:\+asyncpg)?|mysql|mongodb(?:\+srv)?|redis)://"
            r"[^\s\"'<>]+"
        ),
        _REDACTED.format(rule="database_url"),
    ),
    (
        "url_credentials",
        re.compile(r"(?i)\bhttps?://[^/\s:@]+:[^/\s@]+@"),
        f"https://{_REDACTED.format(rule='url_credentials')}@",
    ),
    (
        "secret_assignment",
        re.compile(
            r"(?i)\b(api[_-]?key|secret|password|passwd|token|client[_-]?secret)"
            r"(\s*[:=]\s*)([\"']?)[^\"'\s,;]{6,}\3"
        ),
        _redact_assignment,
    ),
    (
        "account_number",
        re.compile(r"(?i)\b(?:account|acct)\s*(?:number|no\.?|#)?\s*[:=]\s*\d{6,}\b"),
        _REDACTED.format(rule="account_number"),
    ),
    (
        "card_number",
        re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)"),
        _redact_card,
    ),
    (
        "ssn",
        re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
        _REDACTED.format(rule="ssn"),
    ),
    (
        "email",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        _REDACTED.format(rule="email"),
    ),
)


class Redactor:
    """Apply the approved redaction rules to text or JSON values."""

    def __init__(self, *, enabled: bool = True) -> None:
        self._enabled = enabled

    @property
    def enabled(self) -> bool:
        return self._enabled

    def redact_text(self, text: str) -> RedactionResult:
        if not self._enabled:
            return RedactionResult(
                text=text,
                findings=(),
                status=RedactionStatus.NOT_REQUIRED,
            )

        findings: Counter[str] = Counter()
        redacted = text
        for rule, pattern, replacement in _RULES:

            def replace_match(
                match: re.Match[str],
                *,
                rule: str = rule,
                replacement: Replacement = replacement,
            ) -> str:
                original = match.group(0)
                value = replacement(match) if callable(replacement) else replacement
                if value != original:
                    findings[rule] += 1
                return value

            redacted = pattern.sub(replace_match, redacted)

        return RedactionResult(
            text=redacted,
            findings=tuple(
                RedactionFinding(rule=rule, count=count) for rule, count in sorted(findings.items())
            ),
            status=RedactionStatus.REDACTED,
        )

    def redact_json(self, value: Any) -> RedactionResult:
        """Redact every string value in a JSON-compatible structure.

        Serialization is canonical so the stored bytes and content hash are
        deterministic across workers and replays.
        """

        if not self._enabled:
            return RedactionResult(
                text=json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                findings=(),
                status=RedactionStatus.NOT_REQUIRED,
            )

        findings: Counter[str] = Counter()

        def walk(current: Any) -> Any:
            if isinstance(current, str):
                result = self.redact_text(current)
                for finding in result.findings:
                    findings[finding.rule] += finding.count
                return result.text
            if isinstance(current, list):
                return [walk(item) for item in current]
            if isinstance(current, dict):
                return {key: walk(item) for key, item in current.items()}
            return current

        redacted = walk(value)
        return RedactionResult(
            text=json.dumps(
                redacted,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            findings=tuple(
                RedactionFinding(rule=rule, count=count) for rule, count in sorted(findings.items())
            ),
            status=RedactionStatus.REDACTED,
        )
