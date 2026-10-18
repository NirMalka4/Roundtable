"""Verified source-tree RIGHT anchors from complete GitHub PR patches."""

from __future__ import annotations

import re
from dataclasses import dataclass

from roundtable.delivery import AnchorDecision, PublishableFinding

_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:.*)")


@dataclass(frozen=True)
class FilePatch:
    hunks: tuple[frozenset[int], ...] = ()
    unavailable: str | None = None


def _parse_patch(file: dict) -> FilePatch:
    if file.get("status") == "removed":
        return FilePatch(unavailable="deleted file; source-tree RIGHT anchors are unavailable")
    patch = file.get("patch")
    if not isinstance(patch, str) or not patch:
        return FilePatch(unavailable="patch unavailable (binary, too large, or omitted)")
    hunks: list[frozenset[int]] = []
    right: set[int] = set()
    old_left = new_left = new_line = 0
    additions = deletions = 0
    for line in patch.splitlines():
        match = _HUNK.fullmatch(line)
        if match:
            if old_left or new_left:
                return FilePatch(unavailable="truncated or inconsistent patch hunk")
            if right:
                hunks.append(frozenset(right))
            right = set()
            old_left = int(match[2]) if match[2] is not None else 1
            new_left = int(match[4]) if match[4] is not None else 1
            new_line = int(match[3])
        elif line.startswith("\\ No newline at end of file"):
            continue
        elif line.startswith((" ", "+", "-")):
            if line[0] != "+":
                old_left -= 1
            if line[0] != "-":
                right.add(new_line)
                new_line += 1
                new_left -= 1
            additions += int(line[0] == "+")
            deletions += int(line[0] == "-")
            if old_left < 0 or new_left < 0:
                return FilePatch(unavailable="inconsistent patch hunk")
        else:
            return FilePatch(unavailable="unrecognized or truncated patch")
    if (
        old_left
        or new_left
        or additions != file.get("additions")
        or deletions != file.get("deletions")
    ):
        return FilePatch(unavailable="truncated patch; file change counts do not match")
    if right:
        hunks.append(frozenset(right))
    return FilePatch(tuple(hunks), None if hunks else "no source-tree lines in patch")


def build_patch_index(files: list[dict], expected_count: int) -> dict[str, FilePatch]:
    names = [file.get("filename") for file in files]
    complete = (
        type(expected_count) is int
        and expected_count < 3000
        and len(files) == expected_count
        and all(isinstance(name, str) and name for name in names)
        and len(set(names)) == len(names)
    )
    reason = "incomplete PR file listing or GitHub 3000-file limit; anchors unavailable"
    return {
        file["filename"]: _parse_patch(file) if complete else FilePatch(unavailable=reason)
        for file in files
        if isinstance(file.get("filename"), str)
    }


def intersect_patch_index(
    files: list[dict], expected_count: int, comparison_files: list[dict]
) -> dict[str, FilePatch]:
    """Retain only complete, byte-identical source patches from both snapshots."""
    index = build_patch_index(files, expected_count)
    comparison = build_patch_index(comparison_files, len(comparison_files))
    originals = {file["filename"]: file for file in files if isinstance(file.get("filename"), str)}
    compared = {
        file["filename"]: file for file in comparison_files if isinstance(file.get("filename"), str)
    }
    keys = ("status", "sha", "previous_filename", "patch", "additions", "deletions")
    for name, patch in index.items():
        if patch.unavailable:
            continue
        other = comparison.get(name)
        if other is not None and other.unavailable:
            reason = "immutable comparison patch unavailable, truncated, or incomplete"
        elif other is None or any(
            originals[name].get(key) != compared[name].get(key) for key in keys
        ):
            reason = "immutable target/source comparison does not match the PR patch"
        else:
            continue
        index[name] = FilePatch(unavailable=reason)
    return index


def classify(finding: PublishableFinding, index: dict[str, FilePatch]) -> AnchorDecision:
    path, start, end = finding.file_path, finding.start_line, finding.end_line
    end = start if end is None else end
    reason = None
    if not path:
        reason = "finding has no source file location"
    elif path.startswith("/") or "\\" in path or any(p in {"", ".", ".."} for p in path.split("/")):
        reason = "invalid repository-relative source path"
    elif type(start) is not int or start < 1 or type(end) is not int or end < start:
        reason = "invalid source line range"
    elif path not in index:
        reason = "file is not in the verified PR file listing"
    elif index[path].unavailable:
        reason = index[path].unavailable
    elif not any(
        start in hunk
        and end in hunk
        and end - start + 1 <= len(hunk)
        and all(line in hunk for line in range(start, end + 1))
        for hunk in index[path].hunks
    ):
        reason = "source range is outside the RIGHT diff or crosses patch hunks"
    return AnchorDecision("general" if reason else "inline", path, start, end, reason)
