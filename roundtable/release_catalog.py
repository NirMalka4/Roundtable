"""Release descriptions from the authoritative packaged changelog, without installation."""

from __future__ import annotations

import re
from collections.abc import Sequence
from email.parser import Parser
from html import unescape
from importlib.metadata import Distribution, PackageNotFoundError
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from roundtable import updater

_DESCRIPTION_LIMIT = 160
_NOTES_LIMIT = 1024 * 1024
_METADATA_LIMIT = 64 * 1024
_UNAVAILABLE = "release notes unavailable"
_RELEASE_HEADING = re.compile(r"^## \[v?(\d+\.\d+\.\d+)\](?:\s.*)?$")
_BULLET = re.compile(r"^( {0,3})[-*+] (.*)$")
_DATA_PATH = ("share", "roundtable", "CHANGELOG.md")


def _plain_text(text: str) -> str:
    parts = re.split(r"(`+[^`]*`+)", text)
    for index, part in enumerate(parts):
        if index % 2:
            parts[index] = part.strip("`")
            continue
        part = re.sub(r"<!--.*?-->", "", part)
        part = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", part)
        part = re.sub(r"!?\[([^\]]*)\]\[[^\]]*\]", r"\1", part)
        part = re.sub(r"<(https?://[^>]+)>", r"\1", part)
        part = re.sub(r"<[^>]*>", "", part)
        part = re.sub(r"(\*{1,3}|~~)(.*?)\1", r"\2", part)
        part = re.sub(r"(?<!\w)(_{1,3})(.*?)\1(?!\w)", r"\2", part)
        part = re.sub(r"\\([\\`*_{}\[\]()#+.!>~-])", r"\1", part)
        parts[index] = unescape(part)
    text = re.sub(r"[\x00-\x1f\x7f]", " ", "".join(parts))
    return " ".join(text.split())


def _section_summary(lines: list[str]) -> str | None:
    entries: list[list[str]] = []
    active: list[str] | None = None
    indent: int | None = None
    fence: str | None = None
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            fence = None if fence == marker else marker if fence is None else fence
            active = None
            continue
        if fence is not None:
            continue
        bullet = _BULLET.match(line)
        if bullet is not None:
            depth = len(bullet[1])
            if indent is None:
                indent = depth
            if depth == indent:
                active = [bullet[2]]
                entries.append(active)
            else:
                active = None
        elif not stripped or stripped.startswith("#"):
            active = None
        elif active is not None:
            active.append(stripped)
        else:
            active = None
    descriptions = [text for entry in entries if (text := _plain_text(" ".join(entry)))]
    if not descriptions:
        return None
    suffix = f" (+{len(descriptions) - 1} more)" if len(descriptions) > 1 else ""
    first = descriptions[0]
    budget = _DESCRIPTION_LIMIT - len(suffix)
    if len(first) > budget:
        first = first[: budget - 1].rstrip() + "…"
    return first + suffix


def parse_release_notes(text: str) -> dict[str, str]:
    """Summarize versioned released sections; omit unreleased and empty sections.

    The first meaningful top-level bullet is followed by an additional-entry count.
    Wrapped lines and presentation Markdown collapse to one line of at most 160
    characters, including the ellipsis and count when truncation is necessary.
    """
    sections: dict[str, list[str]] = {}
    active: list[str] | None = None
    fence: str | None = None
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            marker = line.lstrip()[:3]
            fence = None if fence == marker else marker if fence is None else fence
        if fence is None and line.startswith("## "):
            match = _RELEASE_HEADING.fullmatch(line)
            active = sections.setdefault(match[1], []) if match is not None else None
        elif active is not None:
            active.append(line)
    return {
        version: summary
        for version, lines in sections.items()
        if (summary := _section_summary(lines)) is not None
    }


def version_rows(
    versions: Sequence[str], *, notes: str, current: str, pinned: str | None = None
) -> list[dict[str, str | bool]]:
    """Join notes to published stable versions, newest first, with explicit markers."""
    ordered = updater.sort_versions_desc(versions)
    descriptions = parse_release_notes(notes)
    return [
        {
            "version": version,
            "description": descriptions.get(version, _UNAVAILABLE),
            "installed": version == current,
            "latest": version == ordered[0],
            "pinned": version == pinned,
        }
        for version in ordered
    ]


def _read_member(wheel: ZipFile, name: str, limit: int) -> str:
    matches = [member for member in wheel.infolist() if member.filename == name]
    if len(matches) != 1 or matches[0].file_size > limit:
        raise ValueError("missing, duplicate, or oversized release metadata")
    with wheel.open(matches[0]) as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError("oversized release metadata")
    return content.decode("utf-8")


def _wheel_release_notes(path: Path, version: str) -> str:
    if not re.fullmatch(rf"roundtable-{re.escape(version)}-[^/\\]+\.whl", path.name):
        raise ValueError("unexpected release wheel")
    with ZipFile(path) as wheel:
        metadata = Parser().parsestr(
            _read_member(wheel, f"roundtable-{version}.dist-info/METADATA", _METADATA_LIMIT)
        )
        if metadata.get_all("Name") != ["roundtable"] or metadata.get_all("Version") != [version]:
            raise ValueError("unexpected release distribution")
        return _read_member(
            wheel, f"roundtable-{version}.data/data/{'/'.join(_DATA_PATH)}", _NOTES_LIMIT
        )


def _installed_release_notes() -> str | None:
    try:
        distribution = Distribution.from_name("roundtable")
        candidates = [path for path in distribution.files or () if path.parts[-3:] == _DATA_PATH]
        if len(candidates) != 1:
            return None
        with Path(str(distribution.locate_file(candidates[0]))).open("rb") as stream:
            content = stream.read(_NOTES_LIMIT + 1)
        if len(content) > _NOTES_LIMIT:
            return None
        return content.decode("utf-8")
    except (PackageNotFoundError, OSError, UnicodeError):
        return None


def load_release_notes(source: str, latest: str) -> tuple[str, str | None]:
    """Read the latest wheel's notes in a temporary directory, never installing it.

    Metadata failure is not feed-discovery failure: return installed packaged notes
    if available, together with an explicit partial-metadata warning. The downloader
    owns authenticated acquisition and its sanitized diagnostic evidence.
    """
    try:
        if updater.parse_version(latest) is None:
            raise ValueError("expected a stable release version")
        with TemporaryDirectory(prefix="roundtable-release-notes-") as directory:
            wheel = updater.download_wheel(source, latest, Path(directory), automatic=True)
            return _wheel_release_notes(wheel, latest), None
    except updater.UpdateError:
        reason = "could not download the latest release metadata"
    except (OSError, ValueError, BadZipFile, RuntimeError):
        reason = "the latest wheel's release metadata is unavailable or invalid"
    installed = _installed_release_notes()
    if installed is not None:
        return installed, (
            f"{reason}; using installed packaged CHANGELOG.md (notes may be incomplete)."
        )
    return "", f"{reason}; no installed packaged CHANGELOG.md is available."
