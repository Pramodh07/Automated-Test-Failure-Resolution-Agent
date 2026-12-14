"""Deterministic secret scanning for added diff lines.

Findings are never persisted with the matched value. Only the rule name, path,
line number and a hash of the match are retained, so audit records can prove that
a scan happened without becoming a secret store.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from test_resolution.domain.hashing import sha256_hex
from test_resolution.domain.patches import ParsedDiff

_MAX_FINDINGS = 20

_SECRET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"),
    ),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|"
            r"client[_-]?secret)\b\s*[:=]\s*[\"'][^\"'\s]{8,}[\"']"
        ),
    ),
    ("connection_string_password", re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@")),
)


@dataclass(frozen=True, slots=True)
class SecretFinding:
    """A redacted indication that added content matched a secret rule."""

    rule: str
    path: str
    line_number: int
    match_hash: str


def scan_parsed_diff(parsed: ParsedDiff) -> tuple[SecretFinding, ...]:
    """Scan added lines only and return bounded, redacted findings."""

    findings: list[SecretFinding] = []
    for file_diff in parsed.files:
        for hunk in file_diff.hunks:
            new_line = hunk.new_start
            for line in hunk.lines:
                if line.kind == "-":
                    continue
                if line.kind == " ":
                    new_line += 1
                    continue
                for rule_name, pattern in _SECRET_RULES:
                    match = pattern.search(line.text)
                    if match is None:
                        continue
                    findings.append(
                        SecretFinding(
                            rule=rule_name,
                            path=file_diff.path,
                            line_number=new_line,
                            match_hash=sha256_hex(match.group(0)),
                        )
                    )
                    if len(findings) >= _MAX_FINDINGS:
                        return tuple(findings)
                new_line += 1
    return tuple(findings)
