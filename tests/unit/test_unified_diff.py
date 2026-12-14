"""Strict unified-diff parsing and application tests."""

from __future__ import annotations

import pytest

from test_resolution.domain.errors import PatchValidationError
from test_resolution.domain.patches import ChangeKind, DiffLimits
from test_resolution.domain.unified_diff import apply_file_diff, parse_unified_diff

MODIFY_DIFF = """\
--- a/src/cart.py
+++ b/src/cart.py
@@ -1,2 +1,3 @@
 def total(x):
-    return x
+    return x + 1
+
"""

ADD_DIFF = """\
--- /dev/null
+++ b/src/new.py
@@ -0,0 +1,2 @@
+one
+two
"""

DELETE_DIFF = """\
--- a/src/old.py
+++ /dev/null
@@ -1,2 +0,0 @@
-one
-two
"""


def test_parse_modify_diff_and_apply_it() -> None:
    parsed = parse_unified_diff(MODIFY_DIFF.encode())

    assert parsed.paths == ("src/cart.py",)
    assert parsed.files[0].change_kind is ChangeKind.MODIFY
    assert parsed.lines_added == 2
    assert parsed.lines_removed == 1
    result = apply_file_diff("def total(x):\n    return x\n", parsed.files[0])
    assert result == "def total(x):\n    return x + 1\n\n"


def test_parse_add_and_delete_file_diffs() -> None:
    added = parse_unified_diff(ADD_DIFF.encode())
    assert added.files[0].change_kind is ChangeKind.ADD
    assert apply_file_diff(None, added.files[0]) == "one\ntwo\n"

    deleted = parse_unified_diff(DELETE_DIFF.encode())
    assert deleted.files[0].change_kind is ChangeKind.DELETE
    assert apply_file_diff("one\ntwo\n", deleted.files[0]) == ""


def test_apply_rejects_context_that_does_not_match() -> None:
    parsed = parse_unified_diff(MODIFY_DIFF.encode())

    with pytest.raises(PatchValidationError, match="does not match the source file"):
        apply_file_diff("def total(x):\n    return other\n", parsed.files[0])


def test_apply_rejects_hunk_outside_the_file() -> None:
    diff = """\
--- a/src/cart.py
+++ b/src/cart.py
@@ -10,1 +10,1 @@
-old
+new
"""
    parsed = parse_unified_diff(diff.encode())

    with pytest.raises(PatchValidationError, match="outside"):
        apply_file_diff("old\n", parsed.files[0])


@pytest.mark.parametrize(
    "diff",
    [
        "",
        "not a diff",
        "--- a/src/x.py\n+++ b/src/y.py\n@@ -1,1 +1,1 @@\n-a\n+b\n",
        "--- a/../x.py\n+++ b/../x.py\n@@ -1,1 +1,1 @@\n-a\n+b\n",
        "--- a/C:/x.py\n+++ b/C:/x.py\n@@ -1,1 +1,1 @@\n-a\n+b\n",
        "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,1 +1,1 @@\n-a\n+b\n",
        "--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n-a\n+b\n",
        "--- a/x\n+++ b/x\n@@ -0,0 +0,0 @@\n",
        "--- a/x\n+++ b/x\n@@ bad @@\n-a\n+b\n",
    ],
)
def test_malformed_or_unsafe_diffs_are_rejected(diff: str) -> None:
    with pytest.raises(PatchValidationError):
        parse_unified_diff(diff.encode())


def test_parser_rejects_nul_invalid_utf8_and_bounds() -> None:
    with pytest.raises(PatchValidationError):
        parse_unified_diff(MODIFY_DIFF.encode() + b"\x00")
    with pytest.raises(PatchValidationError):
        parse_unified_diff(b"\xff\xfe")
    with pytest.raises(PatchValidationError):
        parse_unified_diff(MODIFY_DIFF.encode(), limits=DiffLimits(max_bytes=10))
    with pytest.raises(PatchValidationError):
        parse_unified_diff(MODIFY_DIFF.encode(), limits=DiffLimits(max_lines=1))
    with pytest.raises(PatchValidationError):
        parse_unified_diff(MODIFY_DIFF.encode(), limits=DiffLimits(max_files=0))


def test_parser_rejects_duplicate_file_entries() -> None:
    diff = (
        "--- a/src/cart.py\n+++ b/src/cart.py\n@@ -1,1 +1,1 @@\n-a\n+b\n"
        "--- a/src/cart.py\n+++ b/src/cart.py\n@@ -1,1 +1,1 @@\n-b\n+c\n"
    )

    with pytest.raises(PatchValidationError, match="more than once"):
        parse_unified_diff(diff.encode())


def test_delete_must_cover_the_whole_file() -> None:
    diff = """\
--- a/src/old.py
+++ /dev/null
@@ -1,1 +0,0 @@
-one
"""
    parsed = parse_unified_diff(diff.encode())

    with pytest.raises(PatchValidationError, match="whole file"):
        apply_file_diff("one\ntwo\n", parsed.files[0])


def test_no_newline_marker_is_preserved_for_added_file() -> None:
    diff = """\
--- /dev/null
+++ b/src/new.py
@@ -0,0 +1,1 @@
+one
\\ No newline at end of file
"""
    parsed = parse_unified_diff(diff.encode())

    assert apply_file_diff(None, parsed.files[0]) == "one"
