"""Strict, bounded unified-diff parsing and application.

No shell command is involved: the diff is parsed into explicit hunks, every path
is normalized and every context line is checked against the sandbox copy before
anything is written. Non-text content, unsupported extended headers and
malformed counts are rejected.
"""

from __future__ import annotations

import re

from test_resolution.domain.errors import PatchValidationError
from test_resolution.domain.patches import (
    ChangeKind,
    DiffHunk,
    DiffLimits,
    DiffLine,
    FileDiff,
    ParsedDiff,
    normalize_repository_path,
)

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")
_EXTENDED_HEADER_PREFIXES = (
    "diff --git ",
    "index ",
    "new file mode ",
    "deleted file mode ",
    "old mode ",
    "new mode ",
    "similarity index ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "GIT binary patch",
    "Binary files ",
)


def _fail(reason: str) -> PatchValidationError:
    return PatchValidationError(f"invalid unified diff: {reason}")


def _header_path(raw: str, *, strip_prefix: str) -> str | None:
    candidate = raw.split("\t", 1)[0].strip()
    if candidate == "/dev/null":
        return None
    if candidate.startswith(f"{strip_prefix}/"):
        candidate = candidate[len(strip_prefix) + 1 :]
    try:
        return normalize_repository_path(candidate)
    except ValueError as exc:
        raise _fail("unsafe path") from exc


def _hunk_header(raw: str) -> tuple[int, int, int, int]:
    match = _HUNK_HEADER.fullmatch(raw)
    if match is None:
        raise _fail("malformed hunk header")
    old_start = int(match.group(1))
    old_count = int(match.group(2)) if match.group(2) is not None else 1
    new_start = int(match.group(3))
    new_count = int(match.group(4)) if match.group(4) is not None else 1
    if old_count < 0 or new_count < 0 or old_start < 0 or new_start < 0:
        raise _fail("negative hunk range")
    if old_count == 0 and new_count == 0:
        raise _fail("empty hunk")
    return old_start, old_count, new_start, new_count


def parse_unified_diff(data: bytes, *, limits: DiffLimits | None = None) -> ParsedDiff:
    """Parse and bound a unified diff supplied by an untrusted caller."""

    resolved_limits = limits or DiffLimits()
    if not data:
        raise _fail("diff is empty")
    if len(data) > resolved_limits.max_bytes:
        raise _fail("diff exceeds the configured byte limit")
    if b"\x00" in data:
        raise _fail("diff contains a NUL byte")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _fail("diff is not valid UTF-8") from exc

    normalized = text.replace("\r\n", "\n")
    if "\r" in normalized:
        raise _fail("diff contains a bare carriage return")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines.pop()

    files: list[FileDiff] = []
    total_lines = 0
    position = 0
    while position < len(lines):
        raw = lines[position]
        if raw == "":
            position += 1
            continue
        if raw.startswith(_EXTENDED_HEADER_PREFIXES):
            raise _fail("extended git headers are not supported")
        if not raw.startswith("--- "):
            raise _fail("expected a file header")
        old_path = _header_path(raw[4:], strip_prefix="a")
        position += 1
        if position >= len(lines) or not lines[position].startswith("+++ "):
            raise _fail("file header pair is incomplete")
        new_path = _header_path(lines[position][4:], strip_prefix="b")
        position += 1

        if old_path is None and new_path is None:
            raise _fail("both file paths are missing")
        if old_path is None:
            if new_path is None:  # pragma: no cover - checked above
                raise _fail("both file paths are missing")
            change_kind = ChangeKind.ADD
            path = new_path
        elif new_path is None:
            change_kind = ChangeKind.DELETE
            path = old_path
        else:
            if old_path != new_path:
                raise _fail("renames are not supported")
            change_kind = ChangeKind.MODIFY
            path = old_path

        hunks: list[DiffHunk] = []
        no_newline = False
        while position < len(lines) and lines[position].startswith("@@ "):
            old_start, old_count, new_start, new_count = _hunk_header(lines[position])
            if change_kind is ChangeKind.ADD and (old_start != 0 or old_count != 0):
                raise _fail("added file hunk must start at old line zero")
            if change_kind is ChangeKind.DELETE and (new_start != 0 or new_count != 0):
                raise _fail("deleted file hunk must start at new line zero")
            position += 1

            consumed_old = 0
            consumed_new = 0
            body: list[DiffLine] = []
            while consumed_old < old_count or consumed_new < new_count:
                if position >= len(lines):
                    raise _fail("hunk is truncated")
                candidate = lines[position]
                if candidate.startswith("\\"):
                    position += 1
                    continue
                if candidate == "":
                    kind = " "
                    content = ""
                elif candidate[0] in " +-":
                    kind = candidate[0]
                    content = candidate[1:]
                else:
                    raise _fail("hunk line has no valid prefix")
                if kind in " -":
                    consumed_old += 1
                if kind in " +":
                    consumed_new += 1
                if consumed_old > old_count or consumed_new > new_count:
                    raise _fail("hunk line counts do not match the header")
                body.append(DiffLine(kind=kind, text=content))
                position += 1

            if position < len(lines) and lines[position].startswith("\\"):
                no_newline = True
                position += 1

            hunks.append(
                DiffHunk(
                    old_start=old_start,
                    old_count=old_count,
                    new_start=new_start,
                    new_count=new_count,
                    lines=tuple(body),
                )
            )
            total_lines += sum(1 for line in body if line.kind in "+-")
            if total_lines > resolved_limits.max_lines:
                raise _fail("diff exceeds the configured changed-line limit")

        if not hunks:
            raise _fail("file has no hunks")
        if any(existing.path == path for existing in files):
            raise _fail("diff changes the same path more than once")
        files.append(
            FileDiff(
                path=path,
                change_kind=change_kind,
                hunks=tuple(hunks),
                no_newline=no_newline,
            )
        )
        if len(files) > resolved_limits.max_files:
            raise _fail("diff exceeds the configured changed-file limit")

    if not files:
        raise _fail("diff contains no file changes")
    return ParsedDiff(files=tuple(files))


def apply_file_diff(old_text: str | None, file_diff: FileDiff) -> str:
    """Apply one file's hunks to text, verifying every context/removal line.

    Raises:
        PatchValidationError: when the source does not match the diff context,
            the change is not whole-file, or the file type is unsupported.
    """

    if file_diff.change_kind is ChangeKind.ADD:
        if old_text is not None:
            raise _fail("added file already exists")
        old_lines: list[str] = []
        had_trailing_newline = True
    else:
        if old_text is None:
            raise _fail("changed file does not exist")
        if "\x00" in old_text:
            raise _fail("source file is binary")
        normalized = old_text.replace("\r\n", "\n").replace("\r", "\n")
        had_trailing_newline = normalized.endswith("\n")
        old_lines = normalized.split("\n")
        if had_trailing_newline:
            old_lines.pop()

    output: list[str] = []
    cursor = 0
    for hunk in file_diff.hunks:
        start = hunk.old_start if hunk.old_count == 0 else hunk.old_start - 1
        if start < cursor or start > len(old_lines):
            raise _fail("hunk start is outside the source file")
        output.extend(old_lines[cursor:start])
        cursor = start
        for line in hunk.lines:
            if line.kind == " ":
                if cursor >= len(old_lines) or old_lines[cursor] != line.text:
                    raise _fail("hunk context does not match the source file")
                output.append(line.text)
                cursor += 1
            elif line.kind == "-":
                if cursor >= len(old_lines) or old_lines[cursor] != line.text:
                    raise _fail("removed line does not match the source file")
                cursor += 1
            elif line.kind == "+":
                output.append(line.text)
            else:  # pragma: no cover - parser invariant
                raise _fail("unknown hunk line kind")
    output.extend(old_lines[cursor:])

    if file_diff.change_kind is ChangeKind.DELETE:
        if cursor != len(old_lines):
            raise _fail("deleted file hunk does not cover the whole file")
        return ""

    result = "\n".join(output)
    if (
        had_trailing_newline or file_diff.change_kind is ChangeKind.ADD
    ) and not file_diff.no_newline:
        result += "\n"
    return result
