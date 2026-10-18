from __future__ import annotations

import pytest

from roundtable.github.anchors import build_patch_index, classify

from .conftest import PATCH, finding


def file_patch(**changes):
    return {
        "filename": "src/calculator.py",
        "status": "modified",
        "patch": PATCH,
        "additions": 3,
        "deletions": 3,
        **changes,
    }


@pytest.mark.parametrize(("start", "end"), [(4, None), (9, 10), (2, 5), (8, 11)])
def test_single_and_multiline_RIGHT_ranges_are_verified(start, end):
    decision = classify(finding(start=start, end=end), build_patch_index([file_patch()], 1))
    assert (decision.kind, decision.file_path, decision.start_line, decision.end_line) == (
        "inline",
        "src/calculator.py",
        start,
        end if end is not None else start,
    )
    assert decision.downgrade_reason is None


@pytest.mark.parametrize(
    ("start", "end", "reason"),
    [
        (0, None, "invalid"),
        (True, None, "invalid"),
        (9, 8, "invalid"),
        (None, None, "invalid"),
        (1, None, "outside"),
        (4, 9, "crosses"),
        (1000, None, "outside"),
    ],
)
def test_invalid_outside_and_cross_hunk_ranges_never_invent_anchors(start, end, reason):
    decision = classify(finding(start=start, end=end), build_patch_index([file_patch()], 1))
    assert decision.kind == "general" and reason in decision.downgrade_reason


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"status": "removed"}, "deleted"),
        ({"patch": None}, "binary"),
        ({"patch": ""}, "unavailable"),
        ({"patch": "@@ -1,3 +1,3 @@\n one"}, "truncated"),
        ({"additions": 4}, "truncated"),
        ({"patch": PATCH + "\n+unexpected"}, "inconsistent"),
        ({"patch": PATCH + "\n..."}, "unrecognized"),
    ],
)
def test_missing_binary_deleted_truncated_patches_fall_back(changes, reason):
    decision = classify(finding(), build_patch_index([file_patch(**changes)], 1))
    assert decision.kind == "general" and reason in decision.downgrade_reason


@pytest.mark.parametrize("count", [0, 2, 3000, None, True])
def test_incomplete_file_listing_never_establishes_commentability(count):
    decision = classify(finding(), build_patch_index([file_patch()], count))
    assert decision.kind == "general"
    assert "incomplete PR file listing" in decision.downgrade_reason


def test_rename_uses_current_source_path_not_previous_path():
    index = build_patch_index([file_patch(status="renamed", previous_filename="old.py")], 1)
    assert classify(finding(), index).kind == "inline"
    decision = classify(finding(file_path="old.py"), index)
    assert decision.kind == "general" and "not in" in decision.downgrade_reason


def test_deleted_lines_are_not_misinterpreted_as_RIGHT_lines():
    patch = file_patch(patch="@@ -4,2 +3,0 @@\n-deleted\n-deleted", additions=0, deletions=2)
    decision = classify(finding(), build_patch_index([patch], 1))
    assert decision.kind == "general"
    assert "no source-tree lines" in decision.downgrade_reason


@pytest.mark.parametrize(
    "path",
    [
        None,
        "/src/calculator.py",
        "../src/calculator.py",
        "src\\calculator.py",
        "src//calculator.py",
    ],
)
def test_invalid_source_paths_are_labelled_not_normalized_into_another_file(path):
    decision = classify(finding(file_path=path), build_patch_index([file_patch()], 1))
    assert decision.kind == "general"
    assert decision.downgrade_reason
